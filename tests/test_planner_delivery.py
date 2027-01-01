from __future__ import annotations

import io

import ezdxf
import pytest

from naturestone.domain.errors import Conflict
from naturestone.domain.models import Artifact, Calibration, EdgeRef, EffectRequirement, EffectWeights, LayoutPlan, PairingConstraint, Placement, SurfaceFeatures
from naturestone.domain.scan_cleanup import ColorDifferenceJudgment, ScanCleanupRecord
from conftest import dxf_bytes


def mark_cleanup_confirmed(runtime, project, slab):
    """排板测试使用已确认清理档案的契约；扫描图像本身由 test_scan_cleanup 覆盖。"""
    current = runtime.slabs.get(slab.id)
    cleanup = ScanCleanupRecord(project_id=project.id, label=current.label, original_filename="fixture.png", original_sha256="fixture", original_media_type="image/png", width_px=64, height_px=64, status="confirmed", slab_revision_id=current.id, color_difference_judgment=ColorDifferenceJudgment(status="not_color_difference", reviewed_by="reviewer"))
    runtime.repo.put("scan_cleanup", cleanup, project_id=project.id)
    current.scan_cleanup_id = cleanup.id
    runtime.repo.put("slab", current, project_id=project.id)


def prepare(runtime, project):
    art = runtime.review.save_original(project.id, "ok.dxf", dxf_bytes(), "drawing")
    parts = runtime.review.intake_dxf(project.id, art)
    for part in parts:
        runtime.review.confirm_part(part.id, "reviewer")
    slab = runtime.slabs.create_draft(project.id, "A01", 1800, 900, calibration=Calibration(method="fiducial", pixels_per_mm_x=2, pixels_per_mm_y=2), surface=SurfaceFeatures(mean_lab=[62, 3, 5], vein_angle_deg=20, vein_strength=0.8, color_variation=0.1, source="measured"))
    runtime.slabs.confirm(slab.id, "engineer")
    mark_cleanup_confirmed(runtime, project, slab)
    return parts, slab


def test_plan_is_reproducible_valid_and_exports_roundtrip(runtime, project, tmp_path):
    prepare(runtime, project)
    plan = runtime.planner.generate(project.id, "balanced", actor="engineer")
    again = runtime.planner.generate(project.id, "balanced", actor="engineer")
    assert plan.id == again.id
    assert plan.metrics.used_slabs == 1
    assert plan.metrics.usable_yield > 0.25
    assert plan.scores is not None
    assert not plan.validation
    final, bundle = runtime.delivery.finalize(plan.id, "engineer")
    assert final.status == "final"
    assert final.finalized_at is not None
    dxf = runtime.artifacts.read(runtime.repo.get("artifact", Artifact, bundle.dxf_artifact_id).sha256)
    doc = ezdxf.read(io.StringIO(dxf.decode("utf-8")))
    assert doc.header["$INSUNITS"] == 4
    assert len(doc.modelspace().query("LWPOLYLINE[layer=='PLACEMENTS']")) == len(plan.placements)
    pdf = runtime.artifacts.read(runtime.repo.get("artifact", Artifact, bundle.pdf_artifact_id).sha256)
    assert pdf.startswith(b"%PDF-")
    csv = runtime.artifacts.read(runtime.repo.get("artifact", Artifact, bundle.csv_artifact_id).sha256)
    assert "成品面积mm2" in csv.decode("utf-8-sig")


def test_moving_into_defect_is_rejected_and_plan_becomes_invalid(runtime, project):
    art = runtime.review.save_original(project.id, "ok.dxf", dxf_bytes(), "drawing")
    for part in runtime.review.intake_dxf(project.id, art):
        runtime.review.confirm_part(part.id, "reviewer")
    slab = runtime.slabs.create_draft(project.id, "A01", 1800, 900, calibration=Calibration(method="fiducial", pixels_per_mm_x=2, pixels_per_mm_y=2), surface=SurfaceFeatures(mean_lab=[62, 3, 5], vein_angle_deg=20, vein_strength=0.8, color_variation=0.1, source="measured"))
    region = runtime.slabs.add_restriction(slab.id, "crack", [(0, 0), (200, 0), (200, 200), (0, 200)], "贯穿裂")
    runtime.slabs.confirm_restriction(slab.id, region.id, "reviewer")
    runtime.slabs.confirm(slab.id, "engineer")
    mark_cleanup_confirmed(runtime, project, slab)
    plan = runtime.planner.generate(project.id, "yield")
    slab_id = plan.placements[0].slab_id
    with pytest.raises(Conflict):
        runtime.planner.move(plan.id, plan.placements[0].part_id, dx_um=0, dy_um=0)
    assert runtime.planner.get_plan(plan.id).status == "invalid"


def test_collision_check_is_scoped_to_each_physical_slab(runtime, project):
    parts, slab1 = prepare(runtime, project)
    slab2 = runtime.slabs.create_draft(project.id, "A02", 1800, 900, calibration=Calibration(method="fiducial", pixels_per_mm_x=2, pixels_per_mm_y=2), surface=SurfaceFeatures(mean_lab=[62, 3, 5], vein_angle_deg=20, vein_strength=0.8, color_variation=0.1, source="measured"))
    runtime.slabs.confirm(slab2.id, "engineer")
    mark_cleanup_confirmed(runtime, project, slab2)
    effect = runtime.planner.create_default_effect(project.id, "engineer")
    placements = [Placement(part_id=parts[0].id, slab_id=slab1.id, dx_um=15000, dy_um=15000), Placement(part_id=parts[1].id, slab_id=slab2.id, dx_um=15000, dy_um=15000)]
    plan = LayoutPlan(project_id=project.id, input_digest="multi-slab-local-coordinates", strategy="yield", effect_requirement_id=effect.id, effect_requirement_revision=effect.revision, placements=placements)
    issues, metrics, _ = runtime.planner.evaluate(plan)
    assert issues == [] and metrics.used_slabs == 2
    # 同一张大板内局部坐标相同仍必须判为重叠加锯缝不足。
    plan.placements[1].slab_id = slab1.id
    issues, _, _ = runtime.planner.evaluate(plan)
    assert any("轮廓面积重叠" in issue for issue in issues)


def test_common_edge_placement_allows_zero_gap_and_counts_shared_cut_once(runtime, project):
    parts, slab = prepare(runtime, project)
    effect = runtime.planner.create_default_effect(project.id, "engineer")
    # dxf_bytes 的两个已确认零件宽分别约 600/500 mm；第二件贴着第一件放置，轮廓共边但不重叠。
    # 使用单位统一后的直接位置：第一件位于 15/15 mm，第二件左边界与第一件右边界重合。
    first_right_um = 15_000 + int(round(max(p.x for p in parts[0].outline) - min(p.x for p in parts[0].outline)))
    placements = [Placement(part_id=parts[0].id, slab_id=slab.id, dx_um=15_000, dy_um=15_000), Placement(part_id=parts[1].id, slab_id=slab.id, dx_um=first_right_um, dy_um=15_000)]
    plan = LayoutPlan(project_id=project.id, input_digest="common-edge", strategy="yield", effect_requirement_id=effect.id, effect_requirement_revision=effect.revision, placements=placements)
    issues, metrics, _ = runtime.planner.evaluate(plan)
    assert issues == [], issues
    separate = plan.model_copy(deep=True); separate.placements[1].dx_um += 50_000
    _, separate_metrics, _ = runtime.planner.evaluate(separate)
    # 共边后两件的公共边只计一次刀路，所以估算锯缝小于分开摆放。
    assert metrics.estimated_kerf_mm2 < separate_metrics.estimated_kerf_mm2


def test_uncalibrated_slab_cannot_be_confirmed(runtime, project):
    prepare(runtime, project)
    slab = runtime.slabs.create_draft(project.id, "B02", 1500, 800)
    with pytest.raises(Conflict):
        runtime.slabs.confirm(slab.id, "engineer")


def test_new_plan_requires_confirmed_scan_cleanup(runtime, project):
    art = runtime.review.save_original(project.id, "ok.dxf", dxf_bytes(), "drawing")
    for part in runtime.review.intake_dxf(project.id, art):
        runtime.review.confirm_part(part.id, "reviewer")
    slab = runtime.slabs.create_draft(project.id, "手工旧版", 1800, 900, calibration=Calibration(method="fiducial", pixels_per_mm_x=2, pixels_per_mm_y=2))
    runtime.slabs.confirm(slab.id, "engineer")
    with pytest.raises(Conflict, match="大板扫描图清理"):
        runtime.planner.generate(project.id, "balanced")


def test_color_difference_slab_is_kept_out_of_regular_layout_inventory(runtime, project):
    art = runtime.review.save_original(project.id, "ok.dxf", dxf_bytes(), "drawing")
    for part in runtime.review.intake_dxf(project.id, art):
        runtime.review.confirm_part(part.id, "reviewer")
    slab = runtime.slabs.create_draft(project.id, "待判定板", 1800, 900, calibration=Calibration(method="fiducial", pixels_per_mm_x=2, pixels_per_mm_y=2))
    runtime.slabs.confirm(slab.id, "engineer")
    mark_cleanup_confirmed(runtime, project, slab)
    current = runtime.slabs.get(slab.id)
    cleanup = runtime.repo.get("scan_cleanup", ScanCleanupRecord, current.scan_cleanup_id)
    cleanup.color_difference_judgment = ColorDifferenceJudgment(status="color_difference", reviewed_by="reviewer", note="人工判定板内底色不可接受")
    runtime.repo.put("scan_cleanup", cleanup, project_id=project.id)
    with pytest.raises(Conflict, match="色差板"):
        runtime.planner.generate(project.id, "balanced")


def test_hard_bookmatch_and_explicit_lock(runtime, project):
    parts, _ = prepare(runtime, project)
    effect = EffectRequirement(project_id=project.id, name="对纹", weights=EffectWeights(color=0.2, vein=0.35, continuity=0.35, yield_focus=0.1), pairings=[PairingConstraint(kind="bookmatch", left=EdgeRef(part_id=parts[0].id, edge_index=0), right=EdgeRef(part_id=parts[1].id, edge_index=1), hard=True, weight=2)])
    runtime.repo.put("effect", effect)
    runtime.planner.confirm_effect(effect.id, "reviewer")
    plan = runtime.planner.generate(project.id, "effect", effect.id, "engineer")
    pair = {p.part_id: p for p in plan.placements}
    left, right = pair[parts[0].id], pair[parts[1].id]
    assert left.slab_id == right.slab_id
    assert abs(left.rotation_deg - right.rotation_deg) == 180
    runtime.planner.move(plan.id, left.part_id, locked=True)
    with pytest.raises(Conflict, match="锁定"):
        runtime.planner.move(plan.id, left.part_id, dx_um=left.dx_um + 10000)

