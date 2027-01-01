from __future__ import annotations

import csv
import hashlib
import io
import math

import ezdxf
import pymupdf as fitz
from ezdxf import colors

from ..domain.errors import Conflict
from ..domain.geometry import area_mm2, placed_outline, placed_polygon, polygon, to_mm
from ..domain.curve_ops import curved_geometry_polygon, transform_curved_geometry
from ..domain.models import (
    ApprovalStatus,
    Artifact,
    EffectRequirement,
    ExportBundle,
    LayoutPlan,
    PartRevision,
    Point,
    SlabRevision,
    utcnow,
)
from ..infrastructure.repository import ArtifactStore, Repository
from .planner import PlanningService
from .curved_dxf import write_curved_geometry_to_modelspace


class DeliveryService:
    def __init__(self, repo: Repository, artifacts: ArtifactStore, planner: PlanningService):
        self.repo = repo
        self.artifacts = artifacts
        self.planner = planner

    @staticmethod
    def _placed_curved(part: PartRevision, item) -> object:
        rotated = transform_curved_geometry(part.curved_geometry, rotation_mdeg=item.rotation_deg)
        min_x, min_y, _, _ = curved_geometry_polygon(rotated, chord_tolerance_um=10.0).bounds
        return transform_curved_geometry(part.curved_geometry, rotation_mdeg=item.rotation_deg, dx_um=item.dx_um - int(round(min_x)), dy_um=item.dy_um - int(round(min_y)))

    def finalize(self, plan_id: str, actor: str) -> tuple[LayoutPlan, ExportBundle]:
        plan = self.planner.get_plan(plan_id)
        if plan.status == "final":
            bundle = next(x for x in self.repo.list("export", ExportBundle, project_id=plan.project_id) if x.plan_id == plan.id and x.plan_version == plan.version)
            return plan, bundle
        issues, metrics, scores = self.planner.evaluate(plan)
        if issues:
            raise Conflict("方案未通过校验，不能定稿", details={"issues": issues})
        plan.metrics, plan.scores = metrics, scores
        parts = self.repo.list("part", PartRevision, project_id=plan.project_id)
        slabs = self.repo.list("slab", SlabRevision, project_id=plan.project_id)
        part_by = {p.id: p for p in parts}
        slab_by = {s.id: s for s in slabs}
        dxf_bytes = self._dxf(plan, part_by, slab_by)
        self._readback(dxf_bytes, plan, part_by)
        pdf_bytes = self._pdf(plan, part_by, slab_by)
        csv_bytes = self._csv(plan, part_by, slab_by)
        saved = [self._artifact(plan.project_id, "dxf", "排板图.dxf", dxf_bytes, "application/dxf"), self._artifact(plan.project_id, "pdf", "排板图.pdf", pdf_bytes, "application/pdf"), self._artifact(plan.project_id, "csv", "加工清单.csv", csv_bytes, "text/csv; charset=utf-8")]
        digest = hashlib.sha256("".join(a.sha256 for a in saved).encode()).hexdigest()
        bundle = ExportBundle(project_id=plan.project_id, plan_id=plan.id, plan_version=plan.version, pdf_artifact_id=saved[1].id, dxf_artifact_id=saved[0].id, csv_artifact_id=saved[2].id, bundle_digest=digest)
        for old in self.repo.list("plan", LayoutPlan, project_id=plan.project_id):
            if old.status == "final" and old.id != plan.id:
                old.status = "superseded"
                self.repo.put("plan", old)
        plan.status = "final"
        plan.finalized_by = actor
        plan.finalized_at = utcnow()
        plan.export_digest = digest
        self.repo.put("plan", plan)
        self.repo.put("export", bundle)
        return plan, bundle

    def _artifact(self, project_id: str, kind: str, suffix: str, data: bytes, media: str) -> Artifact:
        digest, size = self.artifacts.put_bytes(data)
        name = f"{kind}_{digest[:10]}_{suffix}"
        artifact = Artifact(project_id=project_id, kind=kind, filename=name, media_type=media, sha256=digest, size_bytes=size)
        self.repo.put("artifact", artifact)
        return artifact

    def _dxf(self, plan: LayoutPlan, parts: dict[str, PartRevision], slabs: dict[str, SlabRevision]) -> bytes:
        doc = ezdxf.new("R2010", setup=True)
        doc.units = ezdxf.units.MM
        doc.header["$INSUNITS"] = 4
        doc.header["$MEASUREMENT"] = 1
        for name, color in [("SLAB_BOUNDARY", 8), ("RESTRICTED", 1), ("PLACEMENTS", 3), ("LABELS", 7)]:
            doc.layers.add(name, color=color)
        msp = doc.modelspace()
        for slab_id in sorted({p.slab_id for p in plan.placements}):
            slab = slabs[slab_id]
            msp.add_lwpolyline([(to_mm(p.x), to_mm(p.y)) for p in slab.outline], close=True, dxfattribs={"layer": "SLAB_BOUNDARY"})
            for region in slab.restrictions:
                if region.status == ApprovalStatus.CONFIRMED:
                    msp.add_lwpolyline([(to_mm(p.x), to_mm(p.y)) for p in region.outline], close=True, dxfattribs={"layer": "RESTRICTED"})
        for item in plan.placements:
            part = parts[item.part_id]
            if part.curved_geometry:
                write_curved_geometry_to_modelspace(msp, self._placed_curved(part, item), outer_layer="PLACEMENTS", hole_prefix="PLACEMENTS_HOLE_")
                shape = self.planner._placed_shape(part, item); pt = shape.representative_point()
                label = msp.add_text(f"{part.code} | S:{slabs[item.slab_id].label} | R:{item.rotation_deg}", dxfattribs={"layer": "LABELS", "height": 35}); label.set_placement((pt.x / 1000, pt.y / 1000))
                continue
            outline = placed_outline(part.outline, item)
            coords = [(to_mm(p.x), to_mm(p.y)) for p in outline]
            msp.add_lwpolyline(coords, close=True, dxfattribs={"layer": "PLACEMENTS"})
            shape = polygon(outline)
            pt = shape.representative_point()
            label = msp.add_text(f"{part.code} | S:{slabs[item.slab_id].label} | R:{item.rotation_deg}", dxfattribs={"layer": "LABELS", "height": 35})
            label.set_placement((pt.x / 1000, pt.y / 1000))
        stream = io.StringIO()
        doc.write(stream)
        return stream.getvalue().encode("utf-8")

    def _readback(self, data: bytes, plan: LayoutPlan, parts: dict[str, PartRevision]) -> None:
        doc = ezdxf.read(io.StringIO(data.decode("utf-8")))
        if doc.header.get("$INSUNITS") != 4:
            raise Conflict("DXF 回读单位不是毫米")
        polys = [e for e in doc.modelspace().query("LWPOLYLINE") if e.dxf.layer == "PLACEMENTS"]
        actual = []
        for entity in polys:
            pts = [(x * 1000, y * 1000) for x, y in entity.get_points("xy")]
            poly = polygon([Point(x=int(round(x)), y=int(round(y))) for x, y in pts])
            actual.append(poly.area / 1_000_000)
        curved_expected = 0
        straight_wanted = []
        for placement in plan.placements:
            part = parts[placement.part_id]
            if part.curved_geometry:
                curved_expected += len(part.curved_geometry.outer.segments) + sum(len(hole.segments) for hole in part.curved_geometry.holes)
            else:
                straight_wanted.append(area_mm2(placed_outline(part.outline, placement)))
        native_curved = [entity for entity in doc.modelspace() if str(entity.dxf.layer).startswith("PLACEMENTS_HOLE_") or (entity.dxf.layer == "PLACEMENTS" and entity.dxftype() != "LWPOLYLINE")]
        if len(native_curved) != curved_expected:
            raise Conflict("DXF 回读曲线段数量与方案不一致")
        if len(actual) != len(straight_wanted) or any(abs(a - b) > 0.01 for a, b in zip(sorted(actual), sorted(straight_wanted))):
            raise Conflict("DXF 回读面积与方案不一致")

    def _pdf(self, plan: LayoutPlan, parts: dict[str, PartRevision], slabs: dict[str, SlabRevision]) -> bytes:
        doc = fitz.open()
        used = sorted({p.slab_id for p in plan.placements})
        for slab_id in used:
            slab = slabs[slab_id]
            page = doc.new_page(width=842, height=595)
            page.insert_text((36, 34), f"NatureStone 排板图 · {slab.label} · 方案 {plan.id} v{plan.version}", fontname="china-s", fontsize=13)
            boundary = polygon(slab.outline)
            minx, miny, maxx, maxy = boundary.bounds
            scale = min(760 / max(1, maxx - minx), 490 / max(1, maxy - miny))
            ox = 41 + (760 - (maxx - minx) * scale) / 2
            oy = 60 + (490 - (maxy - miny) * scale) / 2

            def tx(points):
                return [fitz.Point(ox + (p.x - minx) * scale, oy + (maxy - p.y) * scale) for p in points]

            page.draw_polyline(tx(slab.outline), color=(0.15, 0.15, 0.15), width=1, closePath=True)
            for region in slab.restrictions:
                if region.status == ApprovalStatus.CONFIRMED:
                    pts = tx(region.outline)
                    page.draw_polyline(pts, color=(0.8, 0.15, 0.1), fill=(1, 0.85, 0.82), width=0.8, closePath=True)
            for item in plan.placements:
                if item.slab_id != slab_id:
                    continue
                part = parts[item.part_id]
                shape = self.planner._placed_shape(part, item)
                def tx_coords(coords):
                    return [fitz.Point(ox + (x - minx) * scale, oy + (maxy - y) * scale) for x, y in coords]
                page.draw_polyline(tx_coords(list(shape.exterior.coords)), color=(0.08, 0.35, 0.27), fill=(0.84, 0.92, 0.88), width=1.2, closePath=True)
                for interior in shape.interiors:
                    page.draw_polyline(tx_coords(list(interior.coords)), color=(0.08, 0.35, 0.27), fill=(1, 1, 1), width=1.0, closePath=True)
                c = shape.centroid
                page.insert_text((ox + (c.x - minx) * scale - 18, oy + (maxy - c.y) * scale), part.code, fontname="china-s", fontsize=8)
            if plan.metrics:
                page.insert_text((36, 574), f"成品 {plan.metrics.part_area_mm2/1e6:.2f} m2 · 出材率 {plan.metrics.gross_yield*100:.1f}% · 可用区利用率 {plan.metrics.usable_yield*100:.1f}%", fontname="china-s", fontsize=9)
        return doc.tobytes(deflate=True)

    def _csv(self, plan: LayoutPlan, parts: dict[str, PartRevision], slabs: dict[str, SlabRevision]) -> bytes:
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["方案", "版本", "零件编号", "零件名称", "大板", "旋转角度", "宽mm", "高mm", "成品面积mm2", "锁定"])
        for item in sorted(plan.placements, key=lambda x: (x.slab_id, x.part_id)):
            part = parts[item.part_id]
            shape = self.planner._placed_shape(part, item)
            minx, miny, maxx, maxy = shape.bounds
            writer.writerow([plan.id, plan.version, part.code, part.name, slabs[item.slab_id].label, item.rotation_deg, f"{(maxx-minx)/1000:.3f}", f"{(maxy-miny)/1000:.3f}", f"{shape.area/1e6:.2f}", "是" if item.locked else "否"])
        return output.getvalue().encode("utf-8-sig")

