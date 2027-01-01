"""图纸画像驱动的审图规则。

本模块借鉴参考读图系统的画像、问题证据和复检思想独立实现；当前加工几何只接收直边外轮廓，
因此曲线、孔洞等能力以明确 Finding 阻塞，不自动近似，也不放宽人工确认门。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
from typing import Any, Iterable

from shapely.geometry import Point as ShapelyPoint, Polygon as ShapelyPolygon

from ..domain.geometry import mm, normalize, polygon
from ..domain.curve_ops import curved_geometry_polygon
from ..domain.models import ArcSegment, CurveLoop, CurvedPartGeometry, DrawingAuditReport, EllipseArcSegment, EvidenceRef, Finding, PartRevision, Point, SplineSegment


RULE_CURVE = "geometry.unsupported-curve"
RULE_OPEN = "geometry.open-contour"
RULE_AREA = "geometry.invalid-outline"
RULE_CLOSED_TOLERANCE = "geometry.closed-by-tolerance"
RULE_EXCLUDED_LINETYPE = "geometry.excluded-linetype"
RULE_SMALL_AREA = "geometry.small-area"
RULE_DUPLICATE = "geometry.duplicate-panel"
RULE_OVERLAP = "geometry.overlap"
RULE_HOLE = "geometry.unsupported-hole"
RULE_NESTED = "geometry.nested-outline"
RULE_EXPECTED_COUNT = "drawing.expected-count"
RULE_UNSUPPORTED_ENTITY = "entity.unsupported-type"
RULE_DUPLICATE_TEXT = "text.duplicate"
RULE_MISSING_LABEL = "numbering.missing-label"
RULE_UNASSIGNED_LABEL = "numbering.unassigned-label"
RULE_CONFLICT_LABEL = "numbering.conflict"
RULE_LINE_CHAIN_RECOVERED = "geometry.line-chain-recovered"
RULE_LINE_CHAIN_OPEN = "geometry.line-chain-open"
RULE_LINE_CHAIN_BRANCH = "geometry.line-chain-branch"
RULE_POLYLINE_VARIANT = "geometry.unsupported-polyline"
RULE_MATERIAL_UNPARSED = "material.unparsed-label"
RULE_MATERIAL_NOT_ALLOWED = "material.not-allowed"
RULE_MATERIAL_CONFLICT = "material.conflicting-number"
RULE_NATIVE_CURVE_READ = "geometry.native-curve-read"
RULE_NESTED_ISLAND = "geometry.nested-island-unsupported"

CURVE_TYPES = frozenset({"ARC", "CIRCLE", "ELLIPSE", "SPLINE"})


@dataclass(frozen=True)
class DrawingAuditProfile:
    """版本化审图画像；变更规则必须新增版本，不能静默改写旧报告。"""

    profile_id: str = "naturestone-straight-outline"
    version: str = "2026-12-27.1"
    allowed_layers: tuple[str, ...] = ("OUTER", "PARTS", "0")
    excluded_layers: tuple[str, ...] = ()
    excluded_linetypes: tuple[str, ...] = ("DASH", "DASHED", "HIDDEN", "PHANTOM")
    closed_tolerance_mm: float = 0.01
    line_chain_tolerance_mm: float = 0.01
    small_area_mm2: float = 100.0
    duplicate_iou: float = 0.98
    overlap_area_mm2: float = 1.0
    expected_part_count: int | None = None
    label_layers: tuple[str, ...] = ("TEXT", "NUMBER", "LABEL", "编号")
    label_pattern: str | None = None
    number_fallback_radius_mm: float = 0.0
    material_pattern: str | None = None
    material_aliases: tuple[tuple[str, str], ...] = ()
    allowed_material_groups: tuple[str, ...] = ()
    ignored_rules: tuple[str, ...] = ()


DEFAULT_PROFILE = DrawingAuditProfile()


def load_drawing_profile(path: str | Path) -> DrawingAuditProfile:
    """从 JSON 加载并校验画像；未知字段直接拒绝，避免规则拼写错误被静默忽略。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("审图画像必须是 JSON 对象")
    allowed = set(DrawingAuditProfile.__dataclass_fields__)
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"审图画像包含未知字段：{', '.join(sorted(unknown))}")
    tuple_fields = {"allowed_layers", "excluded_layers", "excluded_linetypes", "label_layers", "ignored_rules", "material_aliases", "allowed_material_groups"}
    values = {key: tuple(value) if key in tuple_fields else value for key, value in raw.items()}
    if "material_aliases" in values:
        values["material_aliases"] = tuple(tuple(pair) for pair in values["material_aliases"])
    profile = DrawingAuditProfile(**values)
    if not profile.profile_id.strip() or not profile.version.strip():
        raise ValueError("审图画像必须声明 profile_id 和 version")
    if profile.closed_tolerance_mm < 0 or profile.line_chain_tolerance_mm < 0 or profile.small_area_mm2 < 0 or profile.overlap_area_mm2 < 0 or not 0 < profile.duplicate_iou <= 1:
        raise ValueError("审图画像阈值超出有效范围")
    if profile.expected_part_count is not None and profile.expected_part_count < 0:
        raise ValueError("审图画像 expected_part_count 不能为负数")
    if profile.number_fallback_radius_mm < 0:
        raise ValueError("审图画像 number_fallback_radius_mm 不能为负数")
    if profile.label_pattern:
        try:
            re.compile(profile.label_pattern)
        except re.error as exc:
            raise ValueError(f"审图画像 label_pattern 无效：{exc}") from exc
    if profile.material_pattern:
        try:
            material_re = re.compile(profile.material_pattern)
        except re.error as exc:
            raise ValueError(f"审图画像 material_pattern 无效：{exc}") from exc
        if "material" not in material_re.groupindex:
            raise ValueError("审图画像 material_pattern 必须包含命名分组 material")
    if any(len(pair) != 2 or not pair[0].strip() or not pair[1].strip() for pair in profile.material_aliases):
        raise ValueError("审图画像 material_aliases 每项必须是 [别名, 标准材质组]")
    return profile


def _make_finding(profile: DrawingAuditProfile, rule_id: str, severity: str, title: str, detail: str, *, artifact_id: str, handle: str | None = None) -> Finding | None:
    if rule_id in profile.ignored_rules:
        return None
    return Finding(rule_id=rule_id, severity=severity, title=title, detail=detail, evidence=[{"kind": "entity", "artifact_id": artifact_id, "entity_ref": handle}] if handle else [])


def _text_value(entity: Any) -> str:
    kind = entity.dxftype()
    if kind == "TEXT":
        return str(getattr(entity.dxf, "text", "") or "").strip()
    if kind == "MTEXT":
        value = entity.plain_text() if hasattr(entity, "plain_text") else getattr(entity, "text", "")
        return re.sub(r"\s+", " ", str(value or "")).strip()
    return ""


def _native_curve_geometry(entity: Any) -> CurvedPartGeometry | None:
    """只把闭合且能无损写入 v1 契约的原生曲线实体读为 curved_geometry。"""
    kind = entity.dxftype()
    try:
        extrusion = getattr(entity.dxf, "extrusion", None)
        if extrusion is not None and (abs(float(extrusion.x)) > 1e-9 or abs(float(extrusion.y)) > 1e-9 or float(extrusion.z) <= 0):
            return None
        if kind == "CIRCLE":
            center = entity.dxf.center; radius = int(round(float(entity.dxf.radius) * 1000.0))
            segment = ArcSegment(center=Point(x=int(round(center.x * 1000)), y=int(round(center.y * 1000))), radius_um=radius, start_angle_mdeg=0, sweep_angle_mdeg=360_000)
            return CurvedPartGeometry(outer=CurveLoop(segments=[segment]))
        if kind == "ELLIPSE":
            start, end = float(entity.dxf.start_param), float(entity.dxf.end_param)
            sweep = end - start
            if sweep <= 0:
                sweep += 2 * math.pi
            if abs(sweep - 2 * math.pi) > 1e-7:
                return None
            center = entity.dxf.center; major = entity.dxf.major_axis; radius_x = int(round(math.hypot(float(major.x), float(major.y)) * 1000.0))
            radius_y = int(round(radius_x * float(entity.dxf.ratio)))
            rotation = int(round(math.degrees(math.atan2(float(major.y), float(major.x))) * 1000.0))
            segment = EllipseArcSegment(center=Point(x=int(round(center.x * 1000)), y=int(round(center.y * 1000))), radius_x_um=radius_x, radius_y_um=radius_y, rotation_mdeg=rotation, start_param_mdeg=0, sweep_param_mdeg=360_000)
            return CurvedPartGeometry(outer=CurveLoop(segments=[segment]))
        if kind == "SPLINE":
            control = [Point(x=int(round(float(point[0] if not hasattr(point, "x") else point.x) * 1000)), y=int(round(float(point[1] if not hasattr(point, "y") else point.y) * 1000))) for point in entity.control_points]
            knots = [float(value) for value in entity.knots]
            raw_weights = getattr(entity, "weights", None)
            weights = [float(value) for value in raw_weights] if raw_weights is not None and len(raw_weights) else []
            segment = SplineSegment(degree=int(entity.dxf.degree), control_points=control, knots=knots, weights=weights)
            return CurvedPartGeometry(outer=CurveLoop(segments=[segment]))
    except (ValueError, TypeError, AttributeError):
        return None
    return None


def audit_entities(entities: Iterable[Any], *, project_id: str, artifact_id: str, input_digest: str, profile: DrawingAuditProfile = DEFAULT_PROFILE) -> tuple[list[PartRevision], DrawingAuditReport]:
    """把已展开的 DXF 图元转成候选零件与结构化审图报告。"""
    items = list(entities)
    entity_counts = Counter(item.dxftype() for item in items)
    allowed_layers = {layer.upper() for layer in profile.allowed_layers}
    excluded_layers = {layer.upper() for layer in profile.excluded_layers}
    excluded_linetypes = {name.upper() for name in profile.excluded_linetypes}
    parts: list[PartRevision] = []
    geometry_parts: list[tuple[PartRevision, Any]] = []
    part_handles: dict[str, str] = {}
    global_issues: list[dict[str, Any]] = []
    ordinal = 0
    native_curves: list[dict[str, Any]] = []
    native_curve_handles: set[str] = set()
    for entity in items:
        if entity.dxftype() in CURVE_TYPES:
            native = _native_curve_geometry(entity)
            if native is not None:
                handle = str(getattr(entity.dxf, "handle", "") or "")
                native_curves.append({"handle": handle, "layer": str(entity.dxf.layer), "geometry": native, "polygon": curved_geometry_polygon(native, chord_tolerance_um=10.0)})
                native_curve_handles.add(handle)

    def add_issue(rule_id: str, severity: str, detail: str, **extra: Any) -> None:
        if rule_id in profile.ignored_rules:
            return
        global_issues.append({"rule_id": rule_id, "severity": severity, "detail": detail, "status": "proposed", "decided_by": None, "decided_at": None, **extra})

    for entity in items:
        kind = entity.dxftype()
        layer = str(entity.dxf.layer)
        layer_upper = layer.upper()
        handle = str(getattr(entity.dxf, "handle", "") or "")
        if layer_upper in excluded_layers:
            continue
        if kind in CURVE_TYPES:
            if handle in native_curve_handles:
                continue
            ordinal += 1
            curved_geometry = _native_curve_geometry(entity)
            detail = f"{kind} 位于图层 {layer}，需要人工处理，系统不会近似成直边。" if curved_geometry is None else f"{kind} 位于图层 {layer}，已按 curve-geometry-v1 保真读取；排板和锯缝尚未支持曲线，确认继续被阻塞。"
            finding = _make_finding(profile, RULE_CURVE, "error", "暂不支持曲线轮廓" if curved_geometry is None else "原生曲线已读取但加工尚未启用", detail, artifact_id=artifact_id, handle=handle)
            findings = [finding] if finding else []
            part = PartRevision(project_id=project_id, source_document_id=artifact_id, code=f"U-{ordinal:03d}", name=f"待处理 {kind}", outline=[], curved_geometry=curved_geometry, input_digest=input_digest, findings=findings)
            parts.append(part)
            part_handles[part.id] = handle
            continue
        if kind == "POLYLINE" and layer_upper in allowed_layers:
            if not bool(getattr(entity, "is_2d_polyline", False)) or bool(getattr(entity, "is_3d_polyline", False)) or bool(getattr(entity, "is_polygon_mesh", False)) or bool(getattr(entity, "is_poly_face_mesh", False)):
                ordinal += 1
                finding = _make_finding(profile, RULE_POLYLINE_VARIANT, "error", "暂不支持三维或网格多段线", f"图层 {layer} 的旧式 POLYLINE 不是单纯的二维多段线，需人工处理。", artifact_id=artifact_id, handle=handle)
                part = PartRevision(project_id=project_id, source_document_id=artifact_id, code=f"U-{ordinal:03d}", name="待处理三维/网格 POLYLINE", outline=[], input_digest=input_digest, findings=[finding] if finding else [])
                parts.append(part); part_handles[part.id] = handle
                continue
        if kind in {"HATCH", "3DFACE"} and layer_upper in allowed_layers:
            add_issue(RULE_UNSUPPORTED_ENTITY, "warning", f"图层 {layer} 上的 {kind} 尚未转为候选轮廓；可由人工补充或转换为闭合直边多段线。", entity_ref=handle, entity_type=kind, layer=layer)
            continue
        if kind not in {"LWPOLYLINE", "POLYLINE"} or layer_upper not in allowed_layers:
            continue
        ordinal += 1
        if kind == "LWPOLYLINE":
            raw = list(entity.get_points("xyb"))
        else:
            raw = [(float(vertex.dxf.location.x), float(vertex.dxf.location.y), float(getattr(vertex.dxf, "bulge", 0.0) or 0.0)) for vertex in entity.vertices]
        points_raw = [(float(item[0]), float(item[1]), float(item[2])) for item in raw]
        findings: list[Finding] = []
        def attach(rule_id: str, severity: str, title: str, detail: str) -> None:
            finding = _make_finding(profile, rule_id, severity, title, detail, artifact_id=artifact_id, handle=handle)
            if finding:
                findings.append(finding)
        if any(abs(item[2]) > 1e-8 for item in points_raw):
            attach(RULE_CURVE, "error", "多段线含圆弧段", "首版只处理直边轮廓，未对 bulge 做折线近似。")
        linetype = str(getattr(entity.dxf, "linetype", "") or "").upper()
        if linetype in excluded_linetypes:
            attach(RULE_EXCLUDED_LINETYPE, "error", "线型被审图画像排除", f"图层 {layer} 的轮廓使用了排除线型 {linetype}，不作为可确认加工零件。")
        closed = bool(entity.closed if kind == "LWPOLYLINE" else entity.is_closed)
        xy = [(x, y) for x, y, _ in points_raw]
        if not closed and len(xy) >= 3:
            gap_mm = math.dist(xy[0], xy[-1])
            if gap_mm <= profile.closed_tolerance_mm + 1e-9:
                closed = True
                # 容差闭合只去掉近似重合的尾点；报告记录原始缺口，不改写源 DXF。
                xy.pop()
                points_raw.pop()
                attach(RULE_CLOSED_TOLERANCE, "info", "按闭合容差识别轮廓", f"首尾缺口 {gap_mm:.4f} mm，在画像闭合容差 {profile.closed_tolerance_mm:g} mm 内；保留原始顶点，不改变图纸。")
        if not closed:
            attach(RULE_OPEN, "error", "轮廓未闭合", "未闭合多段线未形成加工零件。")
        outline: list[Point] = []
        geometry = None
        if not findings or all(item.severity != "error" for item in findings):
            try:
                outline = normalize([Point(x=mm(item[0]), y=mm(item[1])) for item in points_raw])
                polygon(outline)
                geometry = ShapelyPolygon([(float(item[0]), float(item[1])) for item in points_raw])
                if not geometry.is_valid or geometry.area <= 0:
                    raise ValueError("轮廓必须是无自交、无重叠边的简单多边形")
            except ValueError as exc:
                attach(RULE_AREA, "error", "轮廓几何无效", str(exc))
        width = max((p.x for p in outline), default=0)
        height = max((p.y for p in outline), default=0)
        part = PartRevision(project_id=project_id, source_document_id=artifact_id, code=f"P-{ordinal:03d}", name=f"零件 {ordinal:03d} · {width/1000:.0f}×{height/1000:.0f}", outline=outline, input_digest=input_digest, findings=findings)
        parts.append(part)
        part_handles[part.id] = handle
        if geometry is not None:
            geometry_parts.append((part, geometry))
            area_mm2 = float(geometry.area)
            if area_mm2 < profile.small_area_mm2:
                item = _make_finding(profile, RULE_SMALL_AREA, "warning", "轮廓面积偏小", f"识别面积 {area_mm2:.2f} mm²，小于画像阈值 {profile.small_area_mm2:g} mm²，请复核是否误识别文字框、填充或碎片。", artifact_id=artifact_id, handle=handle)
                if item:
                    part.findings.append(item)

    # 原生闭合曲线按包含关系组装：最外闭合环为外轮廓，其直接内环为孔；三层及以上岛中岛暂不自动处理。
    if native_curves:
        parents: list[list[int]] = []
        for index, record in enumerate(native_curves):
            containers = [other for other, candidate in enumerate(native_curves) if other != index and candidate["polygon"].area > record["polygon"].area * (1 + 1e-9) and candidate["polygon"].buffer(1e-3).covers(record["polygon"])]
            parents.append(containers)
        for index, record in enumerate(native_curves):
            if parents[index]:
                continue
            children = [child for child, containers in enumerate(parents) if containers and min(containers, key=lambda parent: native_curves[parent]["polygon"].area) == index]
            nested_island = any(candidate_child in containers for containers in parents for candidate_child in children)
            ordinal += 1
            assembled = CurvedPartGeometry(outer=record["geometry"].outer, holes=[native_curves[child]["geometry"].outer for child in children])
            findings: list[Finding] = [Finding(rule_id=RULE_NATIVE_CURVE_READ, severity="error" if nested_island else "info", title="原生闭合曲线已保真读取", detail=f"原生 {record['geometry'].outer.segments[0].kind} 外环，组装 {len(children)} 个闭合孔洞；保留参数曲线并已接入曲线排板与原生交付。", evidence=[{"kind": "entity", "artifact_id": artifact_id, "entity_ref": native_curves[item]["handle"]} for item in [index, *children]])]
            if nested_island:
                findings.append(Finding(rule_id=RULE_NESTED_ISLAND, severity="error", title="孔洞内再次嵌套闭合岛", detail="当前自动组装支持外环和一层孔洞；三层及以上岛中岛需人工处理。", evidence=[{"kind": "entity", "artifact_id": artifact_id, "entity_ref": native_curves[child]["handle"]} for child in children]))
            shape = curved_geometry_polygon(assembled, chord_tolerance_um=10.0)
            min_x, min_y, max_x, max_y = shape.bounds
            part = PartRevision(project_id=project_id, source_document_id=artifact_id, code=f"P-{ordinal:03d}", name=f"原生曲线 {ordinal:03d} · {(max_x-min_x)/1000:.0f}×{(max_y-min_y)/1000:.0f}", outline=[], curved_geometry=assembled, input_digest=input_digest, findings=findings)
            parts.append(part); part_handles[part.id] = record["handle"]
            if not nested_island:
                geometry_parts.append((part, shape))

    # LINE 线链恢复：端点按画像容差聚类；闭合且无分叉的直边链可成为候选，开放/分叉明确阻塞。
    lines_by_layer: dict[str, list[tuple[str, tuple[float, float], tuple[float, float]]]] = {}
    for entity in items:
        if entity.dxftype() != "LINE":
            continue
        layer = str(entity.dxf.layer); layer_upper = layer.upper()
        if layer_upper not in allowed_layers or layer_upper in excluded_layers:
            continue
        linetype = str(getattr(entity.dxf, "linetype", "") or "").upper()
        if linetype in excluded_linetypes:
            continue
        start = (float(entity.dxf.start.x), float(entity.dxf.start.y)); end = (float(entity.dxf.end.x), float(entity.dxf.end.y))
        if math.dist(start, end) <= 1e-12:
            add_issue("geometry.degenerate-line", "warning", f"图层 {layer} 存在零长度 LINE，已忽略。", entity_ref=str(getattr(entity.dxf, "handle", "") or ""))
            continue
        lines_by_layer.setdefault(layer_upper, []).append((str(getattr(entity.dxf, "handle", "") or ""), start, end))
    for layer, line_records in sorted(lines_by_layer.items()):
        node_points: list[tuple[float, float]] = []
        def node_for(point: tuple[float, float]) -> int:
            for node_index, existing in enumerate(node_points):
                if math.dist(point, existing) <= profile.line_chain_tolerance_mm + 1e-12:
                    return node_index
            node_points.append(point); return len(node_points) - 1
        edges: list[tuple[int, int, str]] = []
        adjacency: dict[int, set[int]] = {}
        for handle, start, end in line_records:
            left, right = node_for(start), node_for(end)
            if left == right:
                add_issue("geometry.degenerate-line", "warning", f"图层 {layer} 的 LINE 在容差内首尾重合，无法形成有效边。", entity_ref=handle)
                continue
            edges.append((left, right, handle)); adjacency.setdefault(left, set()).add(right); adjacency.setdefault(right, set()).add(left)
        unseen_nodes = set(adjacency)
        while unseen_nodes:
            seed = min(unseen_nodes); stack, component = [seed], set()
            while stack:
                current = stack.pop()
                if current in component:
                    continue
                component.add(current); stack.extend(adjacency[current] - component)
            unseen_nodes -= component
            degrees = {node: len(adjacency[node]) for node in component}
            closed_chain, raw_points, chain_error = False, [], None
            if all(degree == 2 for degree in degrees.values()):
                start_node = min(component); previous, current, order = None, start_node, []
                while True:
                    order.append(current); choices = sorted(neighbor for neighbor in adjacency[current] if neighbor != previous)
                    if not choices:
                        chain_error = "闭合线链追踪意外中断"; break
                    nxt = choices[0]; previous, current = current, nxt
                    if current == start_node:
                        closed_chain = True; break
                    if current in order:
                        chain_error = "线链出现重复节点或自交"; break
                if closed_chain:
                    raw_points = [node_points[node] for node in order]
            elif list(degrees.values()).count(1) == 2 and all(degree in {1, 2} for degree in degrees.values()):
                current = min((node for node, degree in degrees.items() if degree == 1)); previous, order = None, []
                while current is not None:
                    order.append(current); choices = [neighbor for neighbor in adjacency[current] if neighbor != previous]
                    previous, current = current, (choices[0] if choices else None)
                raw_points = [node_points[node] for node in order]; chain_error = "LINE 线链首尾未闭合"
            else:
                chain_error = "LINE 线链存在分叉、多个闭环或度异常节点"
            ordinal += 1
            findings: list[Finding] = []
            outline: list[Point] = []; geometry = None
            if closed_chain:
                findings.append(Finding(rule_id=RULE_LINE_CHAIN_RECOVERED, severity="info", title="由 LINE 线链恢复闭合轮廓", detail=f"图层 {layer} 的 {len(raw_points)} 条直边按 {profile.line_chain_tolerance_mm:g} mm 端点容差闭合；未改变源图。", evidence=[{"kind": "entity", "artifact_id": artifact_id, "entity_ref": edge[2]} for edge in edges if edge[0] in component]))
                try:
                    outline = normalize([Point(x=mm(x), y=mm(y)) for x, y in raw_points]); polygon(outline)
                    geometry = ShapelyPolygon(raw_points)
                    if not geometry.is_valid or geometry.area <= 0:
                        raise ValueError("线链闭合后不是有效简单多边形")
                except ValueError as exc:
                    error = _make_finding(profile, RULE_AREA, "error", "线链轮廓几何无效", str(exc), artifact_id=artifact_id)
                    if error:
                        findings.append(error)
                    geometry = None
            else:
                rule_id = RULE_LINE_CHAIN_OPEN if "未闭合" in (chain_error or "") else RULE_LINE_CHAIN_BRANCH
                error = _make_finding(profile, rule_id, "error", "LINE 线链不能形成闭合轮廓", chain_error or "线链拓扑不正确", artifact_id=artifact_id)
                if error:
                    error.evidence = [EvidenceRef(kind="entity", artifact_id=artifact_id, entity_ref=edge[2]) for edge in edges if edge[0] in component or edge[1] in component]
                    findings.append(error)
            width = max((p.x for p in outline), default=0); height = max((p.y for p in outline), default=0)
            part = PartRevision(project_id=project_id, source_document_id=artifact_id, code=f"P-{ordinal:03d}", name=f"线链 {ordinal:03d} · {width/1000:.0f}×{height/1000:.0f}", outline=outline, input_digest=input_digest, findings=findings)
            parts.append(part); part_handles[part.id] = next((edge[2] for edge in edges if edge[0] in component), "")
            if geometry is not None:
                geometry_parts.append((part, geometry))

    # 轮廓间关系审计：重叠只提示；完全重复或嵌套（当前不支持孔洞/嵌套加工）会阻塞确认。
    def attach_to(part: PartRevision, rule_id: str, severity: str, title: str, detail: str, handle: str) -> None:
        item = _make_finding(profile, rule_id, severity, title, detail, artifact_id=artifact_id, handle=handle)
        if item:
            part.findings.append(item)

    for left_index, (left_part, left_geometry) in enumerate(geometry_parts):
        for right_part, right_geometry in geometry_parts[left_index + 1:]:
            intersection = left_geometry.intersection(right_geometry)
            inter_area = float(intersection.area) if not intersection.is_empty else 0.0
            if inter_area <= 0:
                continue
            union_area = float(left_geometry.area) + float(right_geometry.area) - inter_area
            if union_area > 0 and inter_area / union_area >= profile.duplicate_iou:
                detail = f"{left_part.code} 与 {right_part.code} 轮廓重合度 {inter_area / union_area:.1%}，疑似重复规格件。"
                attach_to(left_part, RULE_DUPLICATE, "error", "发现重复轮廓", detail, part_handles[left_part.id])
                attach_to(right_part, RULE_DUPLICATE, "error", "发现重复轮廓", detail, part_handles[right_part.id])
                continue
            smaller = min(float(left_geometry.area), float(right_geometry.area))
            if smaller > 0 and inter_area >= smaller * (1 - 1e-6):
                detail = f"{left_part.code} 与 {right_part.code} 存在完全包含关系，可能是外轮廓与孔洞/内环；当前加工几何未启用孔洞层级，需人工处理。"
                attach_to(left_part, RULE_HOLE, "error", "存在嵌套轮廓或孔洞", detail, part_handles[left_part.id])
                attach_to(right_part, RULE_NESTED, "error", "存在嵌套轮廓或孔洞", detail, part_handles[right_part.id])
            elif inter_area >= profile.overlap_area_mm2:
                detail = f"{left_part.code} 与 {right_part.code} 内部重叠 {inter_area:.2f} mm²，请复核是否重复描边或图层误选。"
                attach_to(left_part, RULE_OVERLAP, "warning", "零件轮廓相互重叠", detail, part_handles[left_part.id])
                attach_to(right_part, RULE_OVERLAP, "warning", "零件轮廓相互重叠", detail, part_handles[right_part.id])

    label_layers = {layer.upper() for layer in profile.label_layers}
    pattern = re.compile(profile.label_pattern) if profile.label_pattern else None
    label_records: list[dict[str, Any]] = []
    for entity in items:
        if entity.dxftype() not in {"TEXT", "MTEXT"}:
            continue
        value = _text_value(entity)
        if not value or str(entity.dxf.layer).upper() not in label_layers:
            continue
        if pattern is not None and not pattern.fullmatch(value):
            continue
        insertion = getattr(entity.dxf, "insert", None)
        if insertion is None:
            continue
        label_records.append({"value": value[:80], "handle": str(getattr(entity.dxf, "handle", "") or ""), "point": (float(insertion.x), float(insertion.y))})
    value_counts = Counter(record["value"] for record in label_records)
    for value, count in value_counts.items():
        if count > 1:
            add_issue(RULE_DUPLICATE_TEXT, "warning", f"文字“{value}”出现 {count} 次，请确认是否重复编号或说明。", entity_refs=[record["handle"] for record in label_records if record["value"] == value])
    assigned: dict[str, list[dict[str, Any]]] = {}
    conflicted_parts: set[str] = set()
    for record in label_records:
        if value_counts[record["value"]] > 1:
            continue
        anchor = ShapelyPoint(record["point"])
        candidates = [(part, geometry) for part, geometry in geometry_parts if geometry.covers(anchor) or geometry.buffer(1e-9).covers(anchor)]
        if not candidates and profile.number_fallback_radius_mm > 0:
            nearest = min(geometry_parts, key=lambda item: item[1].distance(anchor), default=None)
            if nearest is not None and nearest[1].distance(anchor) <= profile.number_fallback_radius_mm:
                candidates = [nearest]
        if not candidates:
            add_issue(RULE_UNASSIGNED_LABEL, "warning", f"编号文字“{record['value']}”未落入任何可识别轮廓，请复核图层或闭合性。", entity_ref=record["handle"])
            continue
        candidates.sort(key=lambda item: float(item[1].area))
        target = candidates[0][0]
        if len(candidates) > 1:
            add_issue(RULE_CONFLICT_LABEL, "warning", f"编号文字“{record['value']}”同时落在 {len(candidates)} 个重叠轮廓内，已按最小轮廓暂归属 {target.code}，需人工复核。", entity_ref=record["handle"], candidate_codes=[part.code for part, _ in candidates])
        if assigned.get(target.id):
            add_issue(RULE_CONFLICT_LABEL, "error", f"轮廓 {target.code} 同时包含多个不同编号“{assigned[target.id][0]['value']}”与“{record['value']}”，不能自动归属。", entity_refs=[assigned[target.id][0]["handle"], record["handle"]], part_code=target.code)
            assigned.pop(target.id, None)
            conflicted_parts.add(target.id)
            continue
        assigned[target.id] = [record]
    material_re = re.compile(profile.material_pattern) if profile.material_pattern else None
    aliases = {alias: canonical for alias, canonical in profile.material_aliases}
    allowed_groups = set(profile.allowed_material_groups)
    number_materials: dict[str, set[str]] = {}
    for part, _ in geometry_parts:
        records = assigned.get(part.id, [])
        if part.id in conflicted_parts:
            add_issue(RULE_MISSING_LABEL, "warning", f"轮廓 {part.code} 的编号文字冲突，保留系统临时编号，请人工确认。", part_code=part.code)
        elif records:
            label_value = records[0]["value"]
            part.code = label_value[:50]
            if material_re is not None:
                matched = material_re.fullmatch(label_value)
                raw_material = (matched.groupdict().get("material") or "").strip() if matched else ""
                if not raw_material:
                    add_issue(RULE_MATERIAL_UNPARSED, "warning", f"编号“{label_value}”不符合画像材质规则，未写入材质组。", entity_ref=records[0]["handle"], part_code=part.code)
                else:
                    material_group = aliases.get(raw_material, raw_material)
                    part.material_group = material_group
                    if allowed_groups and material_group not in allowed_groups:
                        add_issue(RULE_MATERIAL_NOT_ALLOWED, "error", f"板号“{label_value}”提取材质“{material_group}”不在允许材质组内。", entity_ref=records[0]["handle"], part_code=part.code, material=material_group)
                    number = (matched.groupdict().get("number") or "").strip() if matched else ""
                    if number:
                        number_materials.setdefault(number, set()).add(material_group)
        else:
            add_issue(RULE_MISSING_LABEL, "warning", f"轮廓 {part.code} 未归属到编号文字，保留系统临时编号，请人工确认。", part_code=part.code)
    for number, groups in number_materials.items():
        if len(groups) > 1:
            add_issue(RULE_MATERIAL_CONFLICT, "error", f"编号 {number} 同时对应多个材质组：{'、'.join(sorted(groups))}，请核对编号与材质。", number=number, materials=sorted(groups))
    if profile.expected_part_count is not None and len(parts) != profile.expected_part_count:
        add_issue(RULE_EXPECTED_COUNT, "error", f"画像预期 {profile.expected_part_count} 个轮廓，本次识别 {len(parts)} 个候选。", expected=profile.expected_part_count, actual=len(parts))

    report = DrawingAuditReport(project_id=project_id, artifact_id=artifact_id, profile_id=profile.profile_id, profile_version=profile.version, entity_counts=dict(entity_counts), flattened_entity_count=len(items), candidate_count=len(parts), findings=dict(Counter(finding.rule_id for part in parts for finding in part.findings)), issues=global_issues)
    return parts, report
