from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict

from shapely.geometry import Polygon
from shapely.affinity import translate
from shapely.ops import unary_union
from shapely.prepared import prep

from ..domain.errors import Conflict, InvalidGeometry, NotFound
from ..domain.geometry import (
    angle_difference,
    delta_e,
    normalize,
    placed_outline,
    placed_polygon,
    polygon,
    union_area_mm2,
)
from ..domain.models import (
    ApprovalStatus,
    EffectRequirement,
    EffectWeights,
    LayoutPlan,
    Metrics,
    PartRevision,
    Placement,
    ScoreBreakdown,
    SlabRevision,
)
from ..domain.scan_cleanup import ScanCleanupRecord
from ..domain.curved_planning import placed_curved_polygon
from ..infrastructure.repository import Repository

CONTOUR_INSET_MM = 5.0
MARGIN_UM = 5_000  # cut.contour-inset-5mm：可切割区的硬边界，不参与优化权衡
KERF_UM = 5_000
SEARCH_STEP_UM = 10_000
CURVE_CHORD_TOLERANCE_UM = 10.0


def _digest(value) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _shape_for(part: PartRevision, rotation: int, x: int, y: int) -> Polygon:
    return polygon(normalize(part.outline, rotation))


class PlanningService:
    def __init__(self, repo: Repository, *, margin_um: int = MARGIN_UM, kerf_um: int = KERF_UM):
        self.repo = repo
        self.margin_um = margin_um
        self.kerf_um = kerf_um

    @staticmethod
    def _eligible(part: PartRevision) -> bool:
        return part.status == ApprovalStatus.CONFIRMED and bool(part.outline or part.curved_geometry)

    def _local_shape(self, part: PartRevision, rotation: int) -> Polygon:
        if part.outline:
            return polygon(normalize(part.outline, rotation))
        if not part.curved_geometry:
            raise InvalidGeometry("零件缺少可排板几何")
        shape = placed_curved_polygon(part.curved_geometry, rotation_mdeg=rotation * 1000, chord_tolerance_um=CURVE_CHORD_TOLERANCE_UM)
        min_x, min_y, _, _ = shape.bounds
        return translate(shape, xoff=-min_x, yoff=-min_y)

    def _placed_shape(self, part: PartRevision, placement: Placement) -> Polygon:
        if part.outline:
            return placed_polygon(part.outline, placement)
        return translate(self._local_shape(part, placement.rotation_deg), xoff=placement.dx_um, yoff=placement.dy_um)

    def create_default_effect(self, project_id: str, actor: str) -> EffectRequirement:
        existing = [e for e in self.repo.list("effect", EffectRequirement, project_id=project_id) if e.status == ApprovalStatus.CONFIRMED]
        if existing:
            return existing[-1]
        effect = EffectRequirement(project_id=project_id, name="均衡默认要求", status=ApprovalStatus.CONFIRMED, confirmed_by=actor, notes=["颜色、纹理衔接、出材均衡考虑"])
        self.repo.put("effect", effect)
        return effect

    def get_effect(self, effect_id: str) -> EffectRequirement:
        effect = self.repo.get("effect", EffectRequirement, effect_id)
        if not effect:
            raise NotFound("未找到效果要求")
        return effect

    def confirm_effect(self, effect_id: str, actor: str) -> EffectRequirement:
        effect = self.get_effect(effect_id)
        self._validate_effect(effect)
        effect.status = ApprovalStatus.CONFIRMED
        effect.confirmed_by = actor
        self.repo.put("effect", effect)
        return effect

    def _validate_effect(self, effect: EffectRequirement) -> None:
        parts = {p.id: p for p in self.repo.list("part", PartRevision, project_id=effect.project_id)}
        for pair in effect.pairings:
            for edge in (pair.left, pair.right):
                part = parts.get(edge.part_id)
                if not part or part.status != ApprovalStatus.CONFIRMED:
                    raise Conflict("配套关系必须引用已确认零件")
                if edge.edge_index >= len(part.outline):
                    raise Conflict("配套边编号超出零件轮廓")

    def generate(self, project_id: str, strategy: str, effect_id: str | None = None, actor: str = "local") -> LayoutPlan:
        if strategy not in {"yield", "balanced", "effect"}:
            raise InvalidGeometry("未知排板策略")
        parts = [p for p in self.repo.list("part", PartRevision, project_id=project_id) if self._eligible(p)]
        # 排板硬门：只接受由已确认扫描清理资料生成的大板版本。手工演示大板
        # 仍可存档和查看，但不能成为新排板输入，也不能绕过瑕疵避让。
        confirmed_slabs = [s for s in self.repo.list("slab", SlabRevision, project_id=project_id) if s.status == ApprovalStatus.CONFIRMED]
        slabs: list[SlabRevision] = []
        for slab in confirmed_slabs:
            if not slab.scan_cleanup_id:
                continue
            cleanup = self.repo.get("scan_cleanup", ScanCleanupRecord, slab.scan_cleanup_id)
            if cleanup and cleanup.project_id == project_id and cleanup.status == "confirmed" and cleanup.slab_revision_id == slab.id and cleanup.color_difference_judgment.status == "not_color_difference":
                slabs.append(slab)
        if not parts:
            raise Conflict("没有已确认的可排零件")
        if not slabs:
            raise Conflict("没有完成大板扫描图清理、经人工判定为非色差板的大板；排板前必须先在“大板扫描图清理”中确认原图、真实轮廓、Lab 底色、人工瑕疵及单板是否算色差板，被判为色差板的大板不进入常规排板库存")
        effect = self.get_effect(effect_id) if effect_id else self.create_default_effect(project_id, actor)
        if effect.project_id != project_id or effect.status != ApprovalStatus.CONFIRMED:
            raise Conflict("排板只能使用本项目已确认的效果要求")
        self._validate_effect(effect)
        part_by_id = {p.id: p for p in parts}
        relevant = [part_by_id[p.id] for p in sorted(parts, key=lambda p: p.id)] + sorted(slabs, key=lambda s: s.id) + [effect]
        digest = _digest({"inputs": [x.model_dump(mode="json") for x in relevant], "strategy": strategy, "margin_um": self.margin_um, "rule": "cut.contour-inset-5mm", "joint_mode": "common-edge-zero-gap", "kerf_um": self.kerf_um, "curve_chord_tolerance_um": CURVE_CHORD_TOLERANCE_UM, "engine": "greedy-v3-common-edge"})
        cached = next((p for p in self.repo.list("plan", LayoutPlan, project_id=project_id) if p.input_digest == digest and p.status == "candidate"), None)
        if cached:
            return cached
        ordered = self._order_parts(parts, effect, strategy)
        placements: list[Placement] = []
        placed: dict[str, list[tuple[Polygon, Polygon]]] = defaultdict(list)
        locked = [p for p in self.repo.list("plan", LayoutPlan, project_id=project_id) if p.status in {"candidate", "final"}]
        # Locked edits are only inherited from a base plan supplied explicitly by ID in a later revision.
        pair_neighbors = defaultdict(list)
        for pair in effect.pairings:
            pair_neighbors[pair.left.part_id].append(pair.right.part_id)
            pair_neighbors[pair.right.part_id].append(pair.left.part_id)
        for part in ordered:
            slab_order = self._slab_order(part, slabs, effect, strategy, placements, placed, pair_neighbors, part_by_id)
            chosen: tuple[SlabRevision, Placement] | None = None
            rotations = [0] if effect.all_same_direction else self._rotations(part)
            # A mandatory bookmatch fixes both slab affinity and relative
            # rotation once its partner has been placed. Infeasibility blocks
            # the plan instead of silently dropping the hard relationship.
            for pair in effect.pairings:
                if pair.hard and pair.kind == "bookmatch":
                    other = pair.right.part_id if pair.left.part_id == part.id else pair.left.part_id if pair.right.part_id == part.id else None
                    partner = next((p for p in placements if p.part_id == other), None) if other else None
                    if partner:
                        slab_order = [s for s in slabs if s.id == partner.slab_id]
                        rotations = [(partner.rotation_deg + 180) % 360]
                        break
            for slab in slab_order:
                candidate = self._find_position(part, slab, rotations, placed.get(slab.id, []))
                if candidate is not None:
                    chosen = slab, candidate
                    break
            if chosen is None:
                raise Conflict(f"无法在不放宽约束的情况下放入零件 {part.code}；请补充大板或解除要求")
            slab, placement = chosen
            shape = self._placed_shape(part, placement)
            placed[slab.id].append((shape, shape))
            placements.append(placement)
        plan = LayoutPlan(project_id=project_id, input_digest=digest, strategy=strategy, placements=placements, effect_requirement_id=effect.id, effect_requirement_revision=effect.revision)
        issues, metrics, scores = self.evaluate(plan)
        plan.metrics, plan.scores, plan.validation = metrics, scores, issues
        if issues:
            plan.status = "invalid"
        self.repo.put("plan", plan)
        if issues:
            raise Conflict("生成的方案未通过独立校验", details={"issues": issues, "plan_id": plan.id})
        return plan

    def _rotations(self, part: PartRevision) -> list[int]:
        return {"fixed": [0], "half_turn": [0, 180], "quarter_turn": [0, 90, 180, 270]}[part.rotation_mode]

    def _order_parts(self, parts: list[PartRevision], effect: EffectRequirement, strategy: str) -> list[PartRevision]:
        by_id = {p.id: p for p in parts}
        area = {p.id: self._local_shape(p, 0).area for p in parts}
        if strategy != "effect":
            return sorted(parts, key=lambda p: (-area[p.id], p.id))
        linked = {x.part_id for pair in effect.pairings for x in (pair.left, pair.right)}
        output: list[PartRevision] = []
        seen: set[str] = set()

        def visit(pid: str) -> None:
            if pid in seen or pid not in by_id:
                return
            seen.add(pid)
            output.append(by_id[pid])
            neighbors = [p.right.part_id if p.left.part_id == pid else p.left.part_id for p in effect.pairings if pid in {p.left.part_id, p.right.part_id}]
            for nxt in sorted(neighbors, key=lambda x: (-area.get(x, 0), x)):
                visit(nxt)

        for pid in sorted(linked, key=lambda x: (-area.get(x, 0), x)):
            visit(pid)
        for part in sorted(parts, key=lambda p: (-area[p.id], p.id)):
            visit(part.id)
        return output

    def _slab_order(self, part, slabs, effect, strategy, placements, placed, neighbors, part_by_id) -> list[SlabRevision]:
        used = {p.slab_id for p in placements}
        partner_slabs = {p.slab_id for p in placements if p.part_id in neighbors.get(part.id, [])}
        def key(slab: SlabRevision):
            surface = slab.surface
            if strategy == "effect":
                return (0 if slab.id in partner_slabs else 1, surface.color_variation, -surface.vein_strength, slab.id)
            if strategy == "yield":
                return (0 if slab.id in used else 1, -self._usable(slab).area, slab.id)
            return (0 if slab.id in used else 1, slab.surface.color_variation, -self._usable(slab).area, slab.id)
        return sorted(slabs, key=key)

    def _usable(self, slab: SlabRevision) -> Polygon:
        base = polygon(slab.outline).buffer(-self.margin_um)
        restrictions = [polygon(r.outline).buffer(self.margin_um) for r in slab.restrictions if r.status == ApprovalStatus.CONFIRMED]
        for region in restrictions:
            base = base.difference(region)
        return base

    def _find_position(self, part: PartRevision, slab: SlabRevision, rotations: list[int], occupied: list[tuple[Polygon, Polygon]]) -> Placement | None:
        usable = self._usable(slab)
        if usable.is_empty:
            return None
        minx, miny, maxx, maxy = usable.bounds
        prepared_usable = prep(usable)
        forbidden = [polygon(region.outline).buffer(self.margin_um) for region in slab.restrictions if region.status == ApprovalStatus.CONFIRMED]
        best: Placement | None = None
        for rotation in rotations:
            local = self._local_shape(part, rotation)
            _, _, width, height = local.bounds
            if width > maxx - minx or height > maxy - miny:
                continue
            y = int(miny)
            while y + height <= maxy:
                x = int(minx)
                while x + width <= maxx:
                    trial = Placement(part_id=part.id, slab_id=slab.id, rotation_deg=rotation, dx_um=x, dy_um=y)
                    shape = self._placed_shape(part, trial)
                    # 默认无特殊要求：从可加工区左下角开始先向右、再逐层向上；成品轮廓允许零间距共边，
                    # 只禁止真实面积重叠。共边切割线由同一刀通切，不再人为预留半锯缝间隙。
                    if prepared_usable.contains(shape) and not any(shape.intersects(zone) for zone in forbidden) and not any(shape.intersection(other[0]).area > 1 for other in occupied):
                        if best is None or (y, x, rotation) < (best.dy_um, best.dx_um, best.rotation_deg):
                            best = trial
                        break
                    x += SEARCH_STEP_UM
                if best is not None:
                    break
                y += SEARCH_STEP_UM
        return best

    def move(self, plan_id: str, part_id: str, *, slab_id: str | None = None, dx_um: int | None = None, dy_um: int | None = None, rotation_deg: int | None = None, locked: bool | None = None) -> LayoutPlan:
        plan = self.get_plan(plan_id)
        if plan.status == "final":
            raise Conflict("已定稿方案不可修改，请从定稿复制候选方案")
        placement = next((p for p in plan.placements if p.part_id == part_id), None)
        if not placement:
            raise NotFound("方案中没有该零件")
        geometry_change = any(value is not None for value in (slab_id, dx_um, dy_um, rotation_deg))
        if placement.locked and geometry_change:
            raise Conflict("零件已锁定；请先解除锁定再调整位置")
        if slab_id is not None:
            placement.slab_id = slab_id
        if dx_um is not None:
            placement.dx_um = dx_um
        if dy_um is not None:
            placement.dy_um = dy_um
        if rotation_deg is not None:
            placement.rotation_deg = rotation_deg
        if locked is not None:
            placement.locked = locked
        issues, metrics, scores = self.evaluate(plan)
        plan.validation, plan.metrics, plan.scores = issues, metrics, scores
        plan.status = "invalid" if issues else "candidate"
        plan.version += 1
        self.repo.put("plan", plan)
        if issues:
            raise Conflict("调整后的摆放未通过校验", details={"issues": issues, "plan_id": plan.id})
        return plan

    def get_plan(self, plan_id: str) -> LayoutPlan:
        plan = self.repo.get("plan", LayoutPlan, plan_id)
        if not plan:
            raise NotFound("未找到排板方案")
        return plan

    def evaluate(self, plan: LayoutPlan) -> tuple[list[str], Metrics | None, ScoreBreakdown | None]:
        issues: list[str] = []
        all_parts = {p.id: p for p in self.repo.list("part", PartRevision, project_id=plan.project_id)}
        all_slabs = {s.id: s for s in self.repo.list("slab", SlabRevision, project_id=plan.project_id)}
        effect = self.get_effect(plan.effect_requirement_id) if plan.effect_requirement_id else self.create_default_effect(plan.project_id, "system")
        expected = [p.id for p in all_parts.values() if self._eligible(p)]
        counts = Counter(p.part_id for p in plan.placements)
        for pid in expected:
            if counts[pid] != 1:
                issues.append(f"零件 {pid} 必须且只能放置一次")
        placed_shapes: dict[str, Polygon] = {}
        by_slab: dict[str, list[str]] = defaultdict(list)
        used_slabs: set[str] = set()
        for item in plan.placements:
            part, slab = all_parts.get(item.part_id), all_slabs.get(item.slab_id)
            if not part or not self._eligible(part):
                issues.append(f"摆放引用未确认或不存在零件 {item.part_id}")
                continue
            if not slab or slab.status != ApprovalStatus.CONFIRMED or not slab.calibration.usable:
                issues.append(f"摆放引用未确认或未标定大板 {item.slab_id}")
                continue
            if item.rotation_deg not in self._rotations(part):
                issues.append(f"{part.code} 的旋转 {item.rotation_deg}° 不符合加工方向")
            try:
                shape = self._placed_shape(part, item)
            except ValueError as exc:
                issues.append(f"{part.code} 变换后轮廓无效：{exc}")
                continue
            placed_shapes[part.id] = shape
            by_slab[slab.id].append(part.id)
            used_slabs.add(slab.id)
            boundary = polygon(slab.outline).buffer(-self.margin_um)
            if not boundary.contains(shape):
                issues.append(f"{part.code} 越界或未留足边部余量")
            for region in slab.restrictions:
                if region.status == ApprovalStatus.CONFIRMED and shape.intersects(polygon(region.outline).buffer(self.margin_um)):
                    issues.append(f"{part.code} 进入已确认限制区 {region.kind}")
        # 碰撞只发生在同一张实物大板的坐标系内；不同大板的局部坐标即使巧合相同也互不相干。
        for ids_on_slab in by_slab.values():
            for i, left in enumerate(ids_on_slab):
                for right in ids_on_slab[i + 1:]:
                    if placed_shapes[left].intersection(placed_shapes[right]).area > 1:
                        issues.append(f"零件 {all_parts[left].code} 与 {all_parts[right].code} 轮廓面积重叠")
        placements_by_part = {p.part_id: p for p in plan.placements}
        if effect.all_same_direction:
            rotations = {p.rotation_deg for p in plan.placements}
            if len(rotations) > 1:
                issues.append("效果要求规定所有零件同向")
        for pair in effect.pairings:
            left, right = placements_by_part.get(pair.left.part_id), placements_by_part.get(pair.right.part_id)
            if not left or not right:
                issues.append(f"配套关系 {pair.id} 的零件尚未完整摆放")
                continue
            if pair.kind == "bookmatch" and (left.slab_id != right.slab_id or abs(left.rotation_deg - right.rotation_deg) != 180):
                issues.append(f"对纹关系 {pair.id} 需要同板且旋转相差 180°")
            if effect.max_color_delta_e is not None:
                try:
                    d = delta_e(all_slabs[left.slab_id].surface.mean_lab, all_slabs[right.slab_id].surface.mean_lab)
                    if d > effect.max_color_delta_e:
                        issues.append(f"配套关系 {pair.id} 的色差 {d:.1f} 超过上限")
                except KeyError:
                    pass
        if issues:
            return list(dict.fromkeys(issues)), None, None
        part_area = sum(shape.area for shape in placed_shapes.values()) / 1_000_000
        slab_area = sum(polygon(all_slabs[s].outline).area for s in used_slabs) / 1_000_000
        usable_area = sum(self._usable(all_slabs[s]).area for s in used_slabs) / 1_000_000
        # 同一实物大板上的共边只切一次：先对轮廓边界做线并集去重，再乘锯片宽度。不同大板分开统计。
        unique_cut_length_mm = sum(unary_union([placed_shapes[part_id].boundary for part_id in ids_on_slab]).length / 1000 for ids_on_slab in by_slab.values())
        kerf_mm2 = unique_cut_length_mm * (self.kerf_um / 1000)
        tail = max(0.0, usable_area - part_area - kerf_mm2)
        metrics = Metrics(part_area_mm2=round(part_area, 2), slab_area_mm2=round(slab_area, 2), usable_area_mm2=round(usable_area, 2), gross_yield=round(part_area / slab_area, 4) if slab_area else 0, usable_yield=round(part_area / usable_area, 4) if usable_area else 0, estimated_kerf_mm2=round(kerf_mm2, 2), tail_mm2=round(tail, 2), used_slabs=len(used_slabs))
        scores = self._score(effect, all_slabs, placements_by_part, metrics)
        return [], metrics, scores

    def _score(self, effect: EffectRequirement, slabs, placements, metrics: Metrics) -> ScoreBreakdown:
        pairs = effect.pairings
        color_values, vein_values, continuity_values = [], [], []
        for pair in pairs:
            a, b = placements.get(pair.left.part_id), placements.get(pair.right.part_id)
            if not a or not b or a.slab_id not in slabs or b.slab_id not in slabs:
                continue
            sa, sb = slabs[a.slab_id], slabs[b.slab_id]
            d = delta_e(sa.surface.mean_lab, sb.surface.mean_lab)
            color_values.append(math.exp(-d / 18.0) * pair.weight)
            aa = sa.surface.vein_angle_deg + a.rotation_deg
            ab = sb.surface.vein_angle_deg + b.rotation_deg
            vein_values.append(math.exp(-angle_difference(aa, ab) / 45.0) * (sa.surface.vein_strength + sb.surface.vein_strength) / 2 * pair.weight)
            continuity_values.append(((1.0 if a.slab_id == b.slab_id else 0.65) * (1 - sa.surface.color_variation / 2.5)) * pair.weight)
        color = sum(color_values) / sum(p.weight for p in pairs if any(x in placements for x in (p.left.part_id, p.right.part_id))) if color_values else 1.0
        vein = sum(vein_values) / sum(p.weight for p in pairs) if vein_values else (sum(s.surface.vein_strength for s in slabs.values()) / max(1, len(slabs)))
        continuity = sum(continuity_values) / sum(p.weight for p in pairs) if continuity_values else max(0.0, 1 - max((s.surface.color_variation for s in slabs.values()), default=0) / 2.5)
        color, vein, continuity = [max(0.0, min(1.0, x)) for x in (color, vein, continuity)]
        yield_score = max(0.0, min(1.0, metrics.usable_yield))
        w: EffectWeights = effect.weights
        overall = (w.color * color + w.vein * vein + w.continuity * continuity + w.yield_focus * yield_score) / (w.color + w.vein + w.continuity + w.yield_focus)
        return ScoreBreakdown(color=round(color, 4), vein=round(vein, 4), continuity=round(continuity, 4), yield_score=round(yield_score, 4), overall=round(overall, 4))

