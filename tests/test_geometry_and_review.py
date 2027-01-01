from __future__ import annotations

import pytest

from naturestone.domain.errors import Conflict, InvalidGeometry
from naturestone.domain.geometry import mm, polygon
from naturestone.domain.models import Point
from conftest import dxf_bytes


def test_simple_polygon_and_invalid_self_intersection():
    square = [Point(x=0, y=0), Point(x=mm(10), y=0), Point(x=mm(10), y=mm(10)), Point(x=0, y=mm(10))]
    assert polygon(square).area == mm(10) ** 2
    with pytest.raises(ValueError):
        polygon([Point(x=0, y=0), Point(x=10, y=10), Point(x=10, y=0), Point(x=0, y=10)])


def test_dxf_is_untrusted_candidate_until_human_confirm(runtime, project):
    artifact = runtime.review.save_original(project.id, "bad.dxf", dxf_bytes(include_bad=True), "drawing")
    parts = runtime.review.intake_dxf(project.id, artifact)
    assert len(parts) == 4
    bad = [p for p in parts if any(f.severity == "error" for f in p.findings)]
    assert len(bad) == 2
    assert {f.rule_id for p in bad for f in p.findings if f.severity == "error"} == {"geometry.unsupported-curve", "geometry.open-contour"}
    # 两块有效板在原图上互相重叠，完整审图会同时给出不阻塞确认的警告。
    assert all(any(f.rule_id == "geometry.overlap" and f.severity == "warning" for f in p.findings) for p in parts if p not in bad)
    assert all(p.status == "candidate" for p in parts)
    assert all(p.confirmed_by is None for p in parts)
    with pytest.raises(Conflict):
        runtime.review.confirm_part(bad[0].id, "reviewer")


def test_valid_parts_can_be_confirmed(runtime, project):
    artifact = runtime.review.save_original(project.id, "ok.dxf", dxf_bytes(), "drawing")
    parts = runtime.review.intake_dxf(project.id, artifact)
    confirmed = runtime.review.confirm_part(parts[0].id, "alice")
    assert confirmed.status == "confirmed"
    assert confirmed.confirmed_by == "alice"


def test_unsupported_upload_is_rejected(runtime, project):
    with pytest.raises(InvalidGeometry):
        runtime.review.save_original(project.id, "scan.bmp", b"not an accepted image", "scan")

