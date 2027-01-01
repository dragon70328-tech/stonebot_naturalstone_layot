from __future__ import annotations

import io

import ezdxf
import pytest

from naturestone.application.drawing_review import (
    DEFAULT_PROFILE,
    DrawingAuditProfile,
    RULE_CLOSED_TOLERANCE,
    RULE_DUPLICATE,
    RULE_DUPLICATE_TEXT,
    RULE_EXPECTED_COUNT,
    RULE_EXCLUDED_LINETYPE,
    RULE_HOLE,
    RULE_NESTED,
    RULE_LINE_CHAIN_BRANCH,
    RULE_LINE_CHAIN_OPEN,
    RULE_LINE_CHAIN_RECOVERED,
    RULE_POLYLINE_VARIANT,
    RULE_MATERIAL_CONFLICT,
    RULE_MATERIAL_NOT_ALLOWED,
    RULE_MATERIAL_UNPARSED,
    RULE_CONFLICT_LABEL,
    RULE_MISSING_LABEL,
    RULE_UNASSIGNED_LABEL,
    RULE_OVERLAP,
    RULE_SMALL_AREA,
    RULE_UNSUPPORTED_ENTITY,
    load_drawing_profile,
)
from naturestone.domain.errors import Conflict
from naturestone.domain.models import DrawingAuditReport


def dxf_bytes(doc) -> bytes:
    stream = io.StringIO()
    doc.write(stream)
    return stream.getvalue().encode("utf-8")


def upload(runtime, project, doc, name="review.dxf", profile=None):
    artifact = runtime.review.save_original(project.id, name, dxf_bytes(doc), "drawing")
    parts = runtime.review.intake_dxf(project.id, artifact, profile=profile)
    reports = runtime.repo.list("audit_report", DrawingAuditReport, project_id=project.id)
    report = next(item for item in reversed(reports) if item.artifact_id == artifact.id)
    return artifact, parts, report


def new_doc():
    doc = ezdxf.new("R2010")
    doc.units = ezdxf.units.MM
    return doc


def rect(msp, x0, y0, x1, y1, *, layer="OUTER", close=True):
    return msp.add_lwpolyline([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], close=close, dxfattribs={"layer": layer})


def test_audit_report_is_versioned_and_stored_with_candidate_evidence(runtime, project):
    doc = new_doc()
    rect(doc.modelspace(), 0, 0, 1200, 800)
    artifact, parts, report = upload(runtime, project, doc)
    assert len(parts) == 1 and parts[0].status == "candidate"
    assert report.artifact_id == artifact.id and report.profile_id == "naturestone-straight-outline"
    assert report.profile_version == "2026-12-27.1" and report.candidate_count == 1
    assert report.entity_counts == {"LWPOLYLINE": 1} and report.flattened_entity_count == 1


def test_versioned_profile_loads_from_json_and_rejects_unknown_fields(tmp_path):
    from pathlib import Path

    profile = load_drawing_profile(Path(__file__).resolve().parents[1] / "configs" / "review_profiles" / "naturestone_straight_outline_v1.json")
    assert profile == DEFAULT_PROFILE
    bad = tmp_path / "bad.json"
    bad.write_text('{"profile_id":"x","version":"1","typo_threshold":3}', encoding="utf-8")
    with pytest.raises(ValueError, match="未知字段"):
        load_drawing_profile(bad)


def test_tiny_gap_uses_profile_tolerance_and_records_info(runtime, project):
    doc = new_doc()
    doc.modelspace().add_lwpolyline([(0, 0), (300, 0), (300, 200), (0, 200), (0.005, 0)], close=False, dxfattribs={"layer": "OUTER"})
    _, parts, _ = upload(runtime, project, doc)
    assert len(parts) == 1 and parts[0].outline
    assert [finding.rule_id for finding in parts[0].findings] == [RULE_CLOSED_TOLERANCE]
    assert runtime.review.confirm_part(parts[0].id, "reviewer").status == "confirmed"


def test_duplicate_and_overlapping_panels_are_distinguished(runtime, project):
    doc = new_doc()
    msp = doc.modelspace()
    rect(msp, 0, 0, 600, 400)
    rect(msp, 0, 0, 600, 400)
    _, duplicate_parts, report = upload(runtime, project, doc, "duplicate.dxf")
    assert len(duplicate_parts) == 2 and report.findings[RULE_DUPLICATE] == 2
    assert all(any(f.rule_id == RULE_DUPLICATE and f.severity == "error" for f in part.findings) for part in duplicate_parts)
    with pytest.raises(Conflict):
        runtime.review.confirm_part(duplicate_parts[0].id, "reviewer")

    doc2 = new_doc()
    rect(doc2.modelspace(), 0, 0, 600, 400)
    rect(doc2.modelspace(), 300, 100, 900, 500)
    _, overlap_parts, report2 = upload(runtime, project, doc2, "overlap.dxf")
    assert all(any(f.rule_id == RULE_OVERLAP and f.severity == "warning" for f in part.findings) for part in overlap_parts)
    assert report2.findings[RULE_OVERLAP] == 2
    assert runtime.review.confirm_part(overlap_parts[0].id, "reviewer").status == "confirmed"


def test_nested_outline_is_blocked_as_unsupported_hole_hierarchy(runtime, project):
    doc = new_doc()
    rect(doc.modelspace(), 0, 0, 1200, 800)
    rect(doc.modelspace(), 200, 200, 400, 400)
    _, parts, _ = upload(runtime, project, doc)
    rules = {finding.rule_id for part in parts for finding in part.findings if finding.severity == "error"}
    assert rules == {RULE_HOLE, RULE_NESTED}
    for part in parts:
        with pytest.raises(Conflict):
            runtime.review.confirm_part(part.id, "reviewer")


def test_small_area_is_warning_and_profile_can_ignore_it(runtime, project):
    doc = new_doc()
    rect(doc.modelspace(), 0, 0, 5, 5)
    _, parts, report = upload(runtime, project, doc)
    assert report.findings == {RULE_SMALL_AREA: 1} and parts[0].findings[0].severity == "warning"
    assert runtime.review.confirm_part(parts[0].id, "reviewer").status == "confirmed"

    doc2 = new_doc()
    rect(doc2.modelspace(), 0, 0, 5, 5)
    profile = DrawingAuditProfile(ignored_rules=(RULE_SMALL_AREA,))
    _, ignored_parts, ignored_report = upload(runtime, project, doc2, "ignored.dxf", profile)
    assert ignored_parts[0].findings == [] and ignored_report.findings == {}


def test_excluded_linetype_blocks_candidate(runtime, project):
    doc = new_doc()
    entity = rect(doc.modelspace(), 0, 0, 800, 600)
    entity.dxf.linetype = "DASH"
    _, parts, _ = upload(runtime, project, doc)
    assert parts[0].findings[0].rule_id == RULE_EXCLUDED_LINETYPE and parts[0].findings[0].severity == "error"
    with pytest.raises(Conflict):
        runtime.review.confirm_part(parts[0].id, "reviewer")


def test_drawing_level_checks_report_expected_count_unsupported_entities_and_duplicate_text(runtime, project):
    doc = new_doc()
    msp = doc.modelspace()
    rect(msp, 0, 0, 800, 600)
    msp.add_3dface([(0, 800, 0), (800, 800, 0), (800, 900, 0), (0, 900, 0)], dxfattribs={"layer": "OUTER"})
    msp.add_text("A-01", dxfattribs={"layer": "TEXT"})
    msp.add_text("A-01", dxfattribs={"layer": "TEXT"})
    profile = DrawingAuditProfile(expected_part_count=3)
    _, parts, report = upload(runtime, project, doc, profile=profile)
    assert len(parts) == 1
    codes = {issue["rule_id"] for issue in report.issues}
    assert {RULE_EXPECTED_COUNT, RULE_UNSUPPORTED_ENTITY, RULE_DUPLICATE_TEXT}.issubset(codes)
    expected = next(issue for issue in report.issues if issue["rule_id"] == RULE_EXPECTED_COUNT)
    assert expected["expected"] == 3 and expected["actual"] == 1 and expected["severity"] == "error"
    with pytest.raises(Conflict, match="图纸级审图"):
        runtime.review.confirm_part(parts[0].id, "reviewer")
    issue_index = report.issues.index(expected)
    decided = runtime.review.decide_audit_issue(report.id, issue_index, "resolved", "reviewer")
    assert decided.issues[issue_index]["status"] == "resolved" and decided.issues[issue_index]["decided_by"] == "reviewer"
    assert runtime.review.confirm_part(parts[0].id, "reviewer").status == "confirmed"


def test_label_texts_are_assigned_by_containment_to_candidate_codes(runtime, project):
    doc = new_doc()
    msp = doc.modelspace()
    rect(msp, 0, 0, 600, 400)
    rect(msp, 1000, 0, 1500, 500)
    msp.add_text("K-02", dxfattribs={"layer": "NUMBER", "insert": (1200, 250)})
    msp.add_text("K-01", dxfattribs={"layer": "NUMBER", "insert": (300, 200)})
    _, parts, report = upload(runtime, project, doc)
    assert {part.code for part in parts} == {"K-01", "K-02"}
    assert not any(issue["rule_id"] == RULE_MISSING_LABEL for issue in report.issues)
    assert not any(issue["rule_id"] == RULE_UNASSIGNED_LABEL for issue in report.issues)


def test_unassigned_and_conflicting_labels_are_reported(runtime, project):
    doc = new_doc()
    msp = doc.modelspace()
    rect(msp, 0, 0, 800, 600)
    msp.add_text("B-01", dxfattribs={"layer": "NUMBER", "insert": (200, 200)})
    msp.add_text("B-02", dxfattribs={"layer": "NUMBER", "insert": (400, 300)})
    msp.add_text("OUTSIDE", dxfattribs={"layer": "NUMBER", "insert": (2000, 2000)})
    _, parts, report = upload(runtime, project, doc)
    codes = {issue["rule_id"]: issue for issue in report.issues}
    assert RULE_CONFLICT_LABEL in codes and codes[RULE_CONFLICT_LABEL]["severity"] == "error"
    assert RULE_UNASSIGNED_LABEL in codes and codes[RULE_UNASSIGNED_LABEL]["severity"] == "warning"
    # 一个轮廓内出现两个不同编号时不会任选其一作为正式编号，保留临时编码并阻塞图纸级确认。
    assert parts[0].code.startswith("P-")
    with pytest.raises(Conflict, match="图纸级审图"):
        runtime.review.confirm_part(parts[0].id, "reviewer")


def test_closed_line_chain_becomes_confirmable_straight_candidate(runtime, project):
    doc = new_doc(); msp = doc.modelspace()
    points = [(0, 0), (700, 0), (700, 450), (0, 450)]
    for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]):
        msp.add_line((x1, y1), (x2, y2), dxfattribs={"layer": "PARTS"})
    _, parts, report = upload(runtime, project, doc, "closed_lines.dxf")
    assert len(parts) == 1 and len(parts[0].outline) == 4
    assert [finding.rule_id for finding in parts[0].findings] == [RULE_LINE_CHAIN_RECOVERED]
    assert report.findings[RULE_LINE_CHAIN_RECOVERED] == 1
    assert runtime.review.confirm_part(parts[0].id, "reviewer").status == "confirmed"


def test_open_and_branched_line_chains_are_blocked(runtime, project):
    doc = new_doc(); msp = doc.modelspace()
    msp.add_line((0, 0), (200, 0), dxfattribs={"layer": "OUTER"})
    msp.add_line((200, 0), (400, 0), dxfattribs={"layer": "OUTER"})
    msp.add_line((400, 0), (600, 0), dxfattribs={"layer": "OUTER"})
    msp.add_line((1200, 0), (1500, 0), dxfattribs={"layer": "PARTS"})
    msp.add_line((1500, 0), (1800, 0), dxfattribs={"layer": "PARTS"})
    msp.add_line((1500, 0), (1500, 250), dxfattribs={"layer": "PARTS"})
    _, parts, _ = upload(runtime, project, doc)
    rules = {finding.rule_id for part in parts for finding in part.findings}
    assert rules == {RULE_LINE_CHAIN_OPEN, RULE_LINE_CHAIN_BRANCH}
    for part in parts:
        with pytest.raises(Conflict):
            runtime.review.confirm_part(part.id, "reviewer")


def test_line_chain_tolerance_joins_small_endpoint_gaps(runtime, project):
    doc = new_doc(); msp = doc.modelspace()
    segments = [((0, 0), (320, 0)), ((320.005, 0), (320, 240)), ((320, 240), (0, 240)), ((0, 240), (0, 0.004))]
    for start, end in segments:
        msp.add_line(start, end, dxfattribs={"layer": "OUTER"})
    profile = DrawingAuditProfile(line_chain_tolerance_mm=0.01)
    _, parts, _ = upload(runtime, project, doc, profile=profile)
    assert len(parts) == 1 and len(parts[0].outline) == 4
    assert parts[0].findings[0].rule_id == RULE_LINE_CHAIN_RECOVERED
    assert runtime.review.confirm_part(parts[0].id, "reviewer").status == "confirmed"


def test_classic_2d_polyline_straight_outline_is_supported(runtime, project):
    doc = new_doc()
    doc.modelspace().add_polyline2d([(0, 0), (900, 0), (900, 550), (0, 550)], close=True, dxfattribs={"layer": "OUTER"})
    _, parts, report = upload(runtime, project, doc, "classic_polyline.dxf")
    assert len(parts) == 1 and len(parts[0].outline) == 4 and not parts[0].findings
    assert report.entity_counts == {"POLYLINE": 1} and report.candidate_count == 1
    confirmed = runtime.review.confirm_part(parts[0].id, "reviewer")
    assert confirmed.status == "confirmed" and confirmed.code == "P-001"


def test_classic_polyline_bulge_open_and_3d_are_blocked(runtime, project):
    doc = new_doc(); msp = doc.modelspace()
    curved = msp.add_polyline2d([(0, 0), (400, 0), (400, 300), (0, 300)], close=True, dxfattribs={"layer": "OUTER"})
    curved.vertices[1].dxf.bulge = 0.4
    msp.add_polyline2d([(800, 0), (1200, 0), (1200, 300)], close=False, dxfattribs={"layer": "PARTS"})
    msp.add_polyline3d([(1600, 0, 0), (1900, 0, 10), (1900, 300, 10), (1600, 300, 0)], close=True, dxfattribs={"layer": "0"})
    _, parts, _ = upload(runtime, project, doc, "blocked_polylines.dxf")
    rules = {finding.rule_id for part in parts for finding in part.findings}
    assert rules == {"geometry.unsupported-curve", "geometry.open-contour", RULE_POLYLINE_VARIANT}
    for part in parts:
        with pytest.raises(Conflict):
            runtime.review.confirm_part(part.id, "reviewer")


def test_material_extraction_alias_normalization_and_conflicts(runtime, project):
    doc = new_doc(); msp = doc.modelspace()
    for x, label in [(0, "White-01"), (700, "Alias-02"), (1400, "Yashi-01")]:
        rect(msp, x, 0, x + 500, 400); msp.add_text(label, dxfattribs={"layer": "NUMBER", "insert": (x + 250, 200)})
    profile = DrawingAuditProfile(material_pattern=r"(?P<material>[A-Za-z]+)-(?P<number>\d+)", material_aliases=(("Alias", "White"),), allowed_material_groups=("White", "Yashi"))
    _, parts, report = upload(runtime, project, doc, "materials.dxf", profile)
    assert {part.code: part.material_group for part in parts} == {"White-01": "White", "Alias-02": "White", "Yashi-01": "Yashi"}
    conflict = next(issue for issue in report.issues if issue["rule_id"] == RULE_MATERIAL_CONFLICT)
    assert conflict["severity"] == "error" and set(conflict["materials"]) == {"White", "Yashi"}
    with pytest.raises(Conflict, match="图纸级审图"):
        runtime.review.confirm_part(parts[0].id, "reviewer")


def test_material_whitelist_and_unparsed_label_are_reported(runtime, project):
    doc = new_doc(); msp = doc.modelspace()
    rect(msp, 0, 0, 500, 400); msp.add_text("Yashi-01", dxfattribs={"layer": "NUMBER", "insert": (250, 200)})
    rect(msp, 700, 0, 1200, 400); msp.add_text("NOTE", dxfattribs={"layer": "NUMBER", "insert": (950, 200)})
    profile = DrawingAuditProfile(material_pattern=r"(?P<material>[A-Za-z]+)-(?P<number>\d+)", allowed_material_groups=("White",))
    _, parts, report = upload(runtime, project, doc, "material_errors.dxf", profile)
    rules = {issue["rule_id"]: issue["severity"] for issue in report.issues}
    assert rules[RULE_MATERIAL_NOT_ALLOWED] == "error" and rules[RULE_MATERIAL_UNPARSED] == "warning"
    assert parts[0].material_group == "Yashi" and parts[1].material_group == ""
    with pytest.raises(Conflict, match="图纸级审图"):
        runtime.review.confirm_part(parts[0].id, "reviewer")
