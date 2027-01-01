from __future__ import annotations

import io
import pytest
from pydantic import ValidationError

from naturestone.domain.errors import Conflict
from naturestone.domain.models import (
    ApprovalStatus,
    Artifact,
    ArcSegment,
    CurvedPartGeometry,
    CurveLoop,
    EllipseArcSegment,
    LineSegment,
    PartRevision,
    Point,
    SplineSegment,
    Calibration,
    SurfaceFeatures,
)
from naturestone.domain.scan_cleanup import ColorDifferenceJudgment, ScanCleanupRecord
from naturestone.domain.curve_ops import curved_area_mm2, curved_bounds_um, curved_geometry_polygon, flatten_loop, flatten_segment, transform_curved_geometry
from naturestone.application.curved_dxf import verify_curved_geometry_dxf, write_curved_geometry_dxf
from naturestone.domain.curved_planning import check_curved_placement, curved_cut_length_mm, curved_kerf_area_mm2, curved_net_area_mm2, find_curved_placement, placed_curved_polygon


def p(x: int, y: int) -> Point:
    return Point(x=x, y=y)


def test_closed_line_loop_roundtrips_as_curved_geometry_contract():
    loop = CurveLoop(segments=[LineSegment(start=p(0, 0), end=p(300_000, 0)), LineSegment(start=p(300_000, 0), end=p(300_000, 200_000)), LineSegment(start=p(300_000, 200_000), end=p(0, 200_000)), LineSegment(start=p(0, 200_000), end=p(0, 0))])
    geometry = CurvedPartGeometry(outer=loop, holes=[])
    restored = CurvedPartGeometry.model_validate_json(geometry.model_dump_json())
    assert restored == geometry and restored.schema_version == "curve-geometry-v1"
    assert [segment.kind for segment in restored.outer.segments] == ["line"] * 4


def test_arc_and_ellipse_endpoints_use_integer_micrometers_and_millidegrees():
    full_circle = CurveLoop(segments=[
        ArcSegment(center=p(500_000, 500_000), radius_um=100_000, start_angle_mdeg=0, sweep_angle_mdeg=180_000),
        ArcSegment(center=p(500_000, 500_000), radius_um=100_000, start_angle_mdeg=180_000, sweep_angle_mdeg=180_000),
    ])
    start, end = full_circle.segments[0].endpoints_mm()
    assert start == pytest.approx((600_000.0, 500_000.0), abs=1e-6)
    assert end == pytest.approx((400_000.0, 500_000.0), abs=1e-6)
    ellipse = CurveLoop(segments=[EllipseArcSegment(center=p(800_000, 400_000), radius_x_um=200_000, radius_y_um=100_000, rotation_mdeg=30_000, start_param_mdeg=0, sweep_param_mdeg=360_000)])
    start, end = ellipse.segments[0].endpoints_mm()
    assert start == pytest.approx(end, abs=1e-6)


def test_clamped_nurbs_spline_contract_validates_structure():
    control = [p(0, 0), p(50_000, 100_000), p(150_000, 100_000), p(200_000, 0), p(100_000, -50_000), p(0, 0)]
    spline = SplineSegment(degree=3, control_points=control, knots=[0, 0, 0, 0, 0.4, 0.6, 1, 1, 1, 1], weights=[1, 1.2, 1, 0.8, 1, 1])
    loop = CurveLoop(segments=[spline])
    assert loop.segments[0].endpoints_mm() == ((0.0, 0.0), (0.0, 0.0))
    with pytest.raises(ValidationError, match="夹持"):
        SplineSegment(degree=2, control_points=[p(0, 0), p(1, 1), p(2, 0)], knots=[0, 0, 0.5, 1, 1, 1])
    with pytest.raises(ValidationError, match="权重"):
        SplineSegment(degree=1, control_points=[p(0, 0), p(1, 0)], knots=[0, 0, 1, 1], weights=[1])


def test_invalid_curves_and_open_loop_are_rejected():
    with pytest.raises(ValidationError):
        ArcSegment(center=p(0, 0), radius_um=0, start_angle_mdeg=0, sweep_angle_mdeg=90_000)
    with pytest.raises(ValidationError, match="扫掠"):
        EllipseArcSegment(center=p(0, 0), radius_x_um=100, radius_y_um=50, start_param_mdeg=0, sweep_param_mdeg=0)
    with pytest.raises(ValidationError, match="不连续"):
        CurveLoop(segments=[LineSegment(start=p(0, 0), end=p(100, 0)), LineSegment(start=p(100, 5), end=p(0, 0))])


def test_curved_geometry_contract_does_not_bypass_straight_outline_confirmation_gate(runtime, project):
    loop = CurveLoop(segments=[LineSegment(start=p(0, 0), end=p(100_000, 0)), LineSegment(start=p(100_000, 0), end=p(0, 100_000)), LineSegment(start=p(0, 100_000), end=p(0, 0))])
    part = PartRevision(project_id=project.id, source_document_id="pending-native-reader", code="CURVE-01", name="原生曲线契约占位", outline=[], curved_geometry=CurvedPartGeometry(outer=loop, holes=[loop]))
    runtime.repo.put("part", part)
    assert runtime.repo.get("part", PartRevision, part.id).curved_geometry.holes[0].segments[0].kind == "line"
    with pytest.raises(Conflict):
        runtime.review.confirm_part(part.id, "reviewer")


def circle_loop(cx: int, cy: int, radius_um: int) -> CurveLoop:
    return CurveLoop(segments=[
        ArcSegment(center=p(cx, cy), radius_um=radius_um, start_angle_mdeg=0, sweep_angle_mdeg=180_000),
        ArcSegment(center=p(cx, cy), radius_um=radius_um, start_angle_mdeg=180_000, sweep_angle_mdeg=180_000),
    ])


def test_curved_area_bounds_and_holes_use_bounded_chord_sampling():
    circle = CurvedPartGeometry(outer=circle_loop(500_000, 500_000, 100_000))
    assert curved_area_mm2(circle, chord_tolerance_um=1.0) == pytest.approx(3.14159265 * 100.0 ** 2, abs=1.0)
    assert curved_bounds_um(circle, chord_tolerance_um=2.0) == pytest.approx((400_000.0, 400_000.0, 600_000.0, 600_000.0), abs=20.0)
    outer = CurveLoop(segments=[LineSegment(start=p(0, 0), end=p(300_000, 0)), LineSegment(start=p(300_000, 0), end=p(300_000, 200_000)), LineSegment(start=p(300_000, 200_000), end=p(0, 200_000)), LineSegment(start=p(0, 200_000), end=p(0, 0))])
    plate = CurvedPartGeometry(outer=outer, holes=[circle_loop(150_000, 100_000, 50_000)])
    assert curved_area_mm2(plate, chord_tolerance_um=0.5) == pytest.approx(60_000.0 - 3.14159265 * 50.0 ** 2, abs=0.2)
    polygon = curved_geometry_polygon(plate, chord_tolerance_um=0.5)
    assert len(polygon.interiors) == 1


def test_invalid_hole_outside_outer_is_rejected_at_geometry_computation():
    outer = CurveLoop(segments=[LineSegment(start=p(0, 0), end=p(100_000, 0)), LineSegment(start=p(100_000, 0), end=p(100_000, 100_000)), LineSegment(start=p(100_000, 100_000), end=p(0, 100_000)), LineSegment(start=p(0, 100_000), end=p(0, 0))])
    bad = CurvedPartGeometry(outer=outer, holes=[circle_loop(200_000, 50_000, 10_000)])
    with pytest.raises(ValueError, match="超出外轮廓"):
        curved_geometry_polygon(bad, chord_tolerance_um=2.0)


def test_quarter_turn_rotation_and_translation_preserve_area_and_move_bounds():
    outer = CurveLoop(segments=[LineSegment(start=p(0, 0), end=p(300_000, 0)), LineSegment(start=p(300_000, 0), end=p(300_000, 200_000)), LineSegment(start=p(300_000, 200_000), end=p(0, 200_000)), LineSegment(start=p(0, 200_000), end=p(0, 0))])
    plate = CurvedPartGeometry(outer=outer, holes=[circle_loop(150_000, 100_000, 30_000)])
    moved = transform_curved_geometry(plate, rotation_mdeg=90_000, dx_um=1_000, dy_um=2_000)
    assert curved_area_mm2(moved, chord_tolerance_um=1.0) == pytest.approx(curved_area_mm2(plate, chord_tolerance_um=1.0), abs=0.05)
    left, bottom, right, top = curved_bounds_um(moved, chord_tolerance_um=1.0)
    assert (left, bottom, right, top) == pytest.approx((-199_000.0, 2_000.0, 1_000.0, 302_000.0), abs=5.0)


def test_spline_evaluator_and_flattener_include_exact_endpoints():
    control = [p(0, 0), p(50_000, 100_000), p(150_000, 100_000), p(200_000, 0), p(100_000, -50_000), p(0, 0)]
    spline = SplineSegment(degree=3, control_points=control, knots=[0, 0, 0, 0, 0.4, 0.6, 1, 1, 1, 1])
    points = flatten_segment(spline, chord_tolerance_um=5.0)
    assert points[0] == (0.0, 0.0) and points[-1] == (0.0, 0.0) and len(points) > 10
    assert len(flatten_loop(CurveLoop(segments=[spline]), chord_tolerance_um=5.0)) == len(points) - 1


def test_native_dxf_circle_and_full_ellipse_are_read_into_curved_geometry_but_blocked(runtime, project):
    import ezdxf
    doc = ezdxf.new("R2018"); doc.units = ezdxf.units.MM; msp = doc.modelspace()
    msp.add_circle((100, 100), 50, dxfattribs={"layer": "OUTER"})
    msp.add_ellipse((400, 100), major_axis=(80, 0, 0), ratio=0.5, start_param=0, end_param=6.283185307179586, dxfattribs={"layer": "PARTS"})
    stream = __import__("io").StringIO(); doc.write(stream)
    artifact = runtime.review.save_original(project.id, "native_curves.dxf", stream.getvalue().encode(), "drawing")
    parts = runtime.review.intake_dxf(project.id, artifact)
    assert len(parts) == 2 and all(part.curved_geometry is not None for part in parts)
    assert [part.curved_geometry.outer.segments[0].kind for part in parts] == ["arc", "ellipse_arc"]
    assert parts[0].curved_geometry.outer.segments[0].radius_um == 50_000
    assert parts[1].curved_geometry.outer.segments[0].radius_y_um == 40_000
    for part in parts:
        assert part.outline == [] and any(finding.rule_id == "geometry.native-curve-read" and finding.severity == "info" for finding in part.findings)
        assert runtime.review.confirm_part(part.id, "reviewer").status == "confirmed"


def test_native_circle_outer_and_inner_curve_assemble_as_one_holed_part(runtime, project):
    import ezdxf
    doc = ezdxf.new("R2018"); doc.units = ezdxf.units.MM; msp = doc.modelspace()
    msp.add_circle((300, 200), 150, dxfattribs={"layer": "OUTER"})
    msp.add_circle((300, 200), 40, dxfattribs={"layer": "PARTS"})
    stream = __import__("io").StringIO(); doc.write(stream)
    artifact = runtime.review.save_original(project.id, "round_plate.dxf", stream.getvalue().encode(), "drawing")
    parts = runtime.review.intake_dxf(project.id, artifact)
    assert len(parts) == 1 and parts[0].curved_geometry is not None
    assert len(parts[0].curved_geometry.holes) == 1
    assert curved_area_mm2(parts[0].curved_geometry, chord_tolerance_um=1.0) == pytest.approx(3.14159265 * (150.0 ** 2 - 40.0 ** 2), abs=2.0)
    assert parts[0].findings[0].rule_id == "geometry.native-curve-read" and parts[0].findings[0].severity == "info"
    assert runtime.review.confirm_part(parts[0].id, "reviewer").status == "confirmed"


def test_curved_geometry_dxf_roundtrip_for_lines_arcs_ellipse_and_holes(tmp_path):
    outer = CurveLoop(segments=[LineSegment(start=p(0, 0), end=p(300_000, 0)), LineSegment(start=p(300_000, 0), end=p(300_000, 200_000)), LineSegment(start=p(300_000, 200_000), end=p(0, 200_000)), LineSegment(start=p(0, 200_000), end=p(0, 0))])
    geometry = CurvedPartGeometry(outer=outer, holes=[circle_loop(150_000, 100_000, 30_000)])
    path = write_curved_geometry_dxf(geometry, tmp_path / "plate_with_hole.dxf")
    report = verify_curved_geometry_dxf(path, geometry)
    assert report["verified"] is True and report["segment_count"] == 6 and report["kinds"].count("arc") == 2

    ellipse = CurvedPartGeometry(outer=CurveLoop(segments=[EllipseArcSegment(center=p(500_000, 400_000), radius_x_um=200_000, radius_y_um=100_000, rotation_mdeg=30_000, start_param_mdeg=0, sweep_param_mdeg=360_000)]))
    ellipse_path = write_curved_geometry_dxf(ellipse, tmp_path / "ellipse.dxf")
    assert verify_curved_geometry_dxf(ellipse_path, ellipse)["kinds"] == ["ellipse_arc"]


def test_native_clamped_spline_dxf_roundtrip_is_verified(tmp_path):
    import ezdxf
    control = [p(0, 0), p(50_000, 100_000), p(150_000, 100_000), p(200_000, 0), p(100_000, -50_000), p(0, 0)]
    spline = SplineSegment(degree=3, control_points=control, knots=[0, 0, 0, 0, 0.4, 0.6, 1, 1, 1, 1])
    geometry = CurvedPartGeometry(outer=CurveLoop(segments=[spline]))
    path = write_curved_geometry_dxf(geometry, tmp_path / "spline.dxf")
    assert verify_curved_geometry_dxf(path, geometry)["kinds"] == ["spline"]


def test_curved_hole_part_area_kerf_and_bounded_collision_checks():
    from shapely.geometry import Polygon
    outer = CurveLoop(segments=[LineSegment(start=p(0, 0), end=p(300_000, 0)), LineSegment(start=p(300_000, 0), end=p(300_000, 200_000)), LineSegment(start=p(300_000, 200_000), end=p(0, 200_000)), LineSegment(start=p(0, 200_000), end=p(0, 0))])
    plate = CurvedPartGeometry(outer=outer, holes=[circle_loop(150_000, 100_000, 30_000)])
    shape = placed_curved_polygon(plate, chord_tolerance_um=0.5)
    assert curved_net_area_mm2(shape) == pytest.approx(60_000.0 - 3.14159265 * 30.0 ** 2, abs=0.1)
    length = curved_cut_length_mm(shape)
    assert length == pytest.approx(1000.0 + 2 * 3.14159265 * 30.0, abs=0.1)
    assert curved_kerf_area_mm2(shape, kerf_um=5000) == pytest.approx(length * 5.0 / 2.0, abs=0.01)
    slab = Polygon([(0, 0), (1_000_000, 0), (1_000_000, 800_000), (0, 800_000)])
    rotated = placed_curved_polygon(plate, rotation_mdeg=90_000, dx_um=300_000, dy_um=50_000, chord_tolerance_um=1.0)
    ok = check_curved_placement(rotated, slab_boundary=slab, restrictions=[], kerf_um=5000, margin_um=5000)
    assert ok["valid"] is True and ok["violations"] == []
    outside = placed_curved_polygon(plate, dx_um=900_000, chord_tolerance_um=1.0)
    assert check_curved_placement(outside, slab_boundary=slab, restrictions=[], kerf_um=5000, margin_um=5000)["violations"][0]["code"] == "placement.out-of-bounds"
    region = Polygon([(345_000, 50_000), (370_000, 50_000), (370_000, 150_000), (345_000, 150_000)])
    inside = placed_curved_polygon(plate, dx_um=50_000, dy_um=50_000, chord_tolerance_um=1.0)
    blocked = check_curved_placement(inside, slab_boundary=slab, restrictions=[region], kerf_um=5000, margin_um=5000)
    assert blocked["valid"] is False and blocked["violations"][0]["code"] == "placement.restriction"


def test_deterministic_curved_placement_search_avoids_expanded_occupied_part():
    from shapely.geometry import Polygon
    outer = CurveLoop(segments=[LineSegment(start=p(0, 0), end=p(300_000, 0)), LineSegment(start=p(300_000, 0), end=p(300_000, 200_000)), LineSegment(start=p(300_000, 200_000), end=p(0, 200_000)), LineSegment(start=p(0, 200_000), end=p(0, 0))])
    plate = CurvedPartGeometry(outer=outer, holes=[circle_loop(150_000, 100_000, 30_000)])
    slab = Polygon([(0, 0), (1_000_000, 0), (1_000_000, 800_000), (0, 800_000)])
    first = find_curved_placement(plate, slab_boundary=slab, kerf_um=5000, margin_um=5000, chord_tolerance_um=1.0, grid_step_um=5000)
    assert first is not None and first["rotation_mdeg"] == 0 and first["dx_um"] == 5000 and first["dy_um"] == 5000
    second = find_curved_placement(plate, slab_boundary=slab, occupied_expanded=[first["expanded"]], kerf_um=5000, margin_um=5000, chord_tolerance_um=1.0, grid_step_um=5000)
    assert second is not None and not second["expanded"].intersects(first["expanded"])
    assert second["dx_um"] > first["dx_um"]
    # 大板过窄时所有旋转都无法落位，返回明确的 None，而不是忽略锯缝或边界。
    narrow = Polygon([(0, 0), (250_000, 0), (250_000, 250_000), (0, 250_000)])
    assert find_curved_placement(plate, slab_boundary=narrow, kerf_um=5000, margin_um=5000, chord_tolerance_um=1.0, grid_step_um=5000) is None


def test_formal_planner_places_validates_and_scores_confirmed_curved_hole_part(runtime, project):
    outer = CurveLoop(segments=[LineSegment(start=p(0, 0), end=p(300_000, 0)), LineSegment(start=p(300_000, 0), end=p(300_000, 200_000)), LineSegment(start=p(300_000, 200_000), end=p(0, 200_000)), LineSegment(start=p(0, 200_000), end=p(0, 0))])
    part = PartRevision(project_id=project.id, source_document_id="fixture-curve", code="CURVED-HOLE-01", name="带圆孔曲线板", outline=[], curved_geometry=CurvedPartGeometry(outer=outer, holes=[circle_loop(150_000, 100_000, 30_000)]), status=ApprovalStatus.CONFIRMED, confirmed_by="reviewer")
    runtime.repo.put("part", part)
    slab = runtime.slabs.create_draft(project.id, "A01", 1800, 900, calibration=Calibration(method="fiducial", pixels_per_mm_x=2, pixels_per_mm_y=2), surface=SurfaceFeatures(mean_lab=[62, 3, 5], vein_angle_deg=20, vein_strength=0.8, color_variation=0.1, source="measured"))
    runtime.slabs.confirm(slab.id, "engineer")
    cleanup = ScanCleanupRecord(project_id=project.id, label=slab.label, original_filename="fixture.png", original_sha256="fixture", original_media_type="image/png", width_px=64, height_px=64, status="confirmed", slab_revision_id=slab.id, color_difference_judgment=ColorDifferenceJudgment(status="not_color_difference", reviewed_by="reviewer"))
    runtime.repo.put("scan_cleanup", cleanup, project_id=project.id); current = runtime.slabs.get(slab.id); current.scan_cleanup_id = cleanup.id; runtime.repo.put("slab", current, project_id=project.id)
    plan = runtime.planner.generate(project.id, "balanced", actor="engineer")
    assert plan.validation == [] and len(plan.placements) == 1 and plan.status == "candidate"
    assert plan.metrics.used_slabs == 1
    # 碰撞/面积口径为 10 µm 弦高采样：矩形精确保留，圆孔面积略小，净面积误差约 1.1 mm²。
    assert plan.metrics.part_area_mm2 == pytest.approx(57_172.57, abs=2.0)
    assert plan.metrics.estimated_kerf_mm2 > 2_900.0
    assert plan.scores is not None and plan.scores.yield_score > 0
    finalized, bundle = runtime.delivery.finalize(plan.id, "engineer")
    assert finalized.status == "final"
    dxf_bytes = runtime.artifacts.read(runtime.repo.get("artifact", Artifact, bundle.dxf_artifact_id).sha256)
    verified_doc = __import__("ezdxf").read(io.StringIO(dxf_bytes.decode("utf-8")))
    entities = [(entity.dxftype(), str(entity.dxf.layer)) for entity in verified_doc.modelspace()]
    assert entities.count(("ARC", "PLACEMENTS_HOLE_1")) == 2 and entities.count(("LINE", "PLACEMENTS")) == 4
    assert runtime.artifacts.read(runtime.repo.get("artifact", Artifact, bundle.pdf_artifact_id).sha256).startswith(b"%PDF-")
    assert runtime.artifacts.read(runtime.repo.get("artifact", Artifact, bundle.csv_artifact_id).sha256).startswith(b"\xef\xbb\xbf")
    broken = plan.model_copy(deep=True); broken.placements[0].dx_um = 1_700_000
    issues, metrics, scores = runtime.planner.evaluate(broken)
    assert any("越界" in issue for issue in issues) and metrics is None and scores is None
