from __future__ import annotations

from shapely.geometry import Polygon

import json

import pytest

from naturestone.application.bridge_delivery import build_bridge_layout, build_economic_layout, generate_bridge_delivery, validate_bridge_avoidance


class Part:
    def __init__(self, number: str):
        self.number = number
        self.geometry = Polygon([(0, 0), (600, 0), (600, 600), (0, 600)])


def test_five_by_three_bridge_grid_accounts_for_full_kerf_paths():
    board = Polygon([(0, 0), (3500, 0), (3500, 2000), (0, 2000)])
    layout = build_bridge_layout(board, [Part(f"Calacatta-{i:02d}") for i in range(1, 16)])
    assert len(layout["placements"]) == 15
    assert len(layout["vertical_paths"]) == 6
    assert len(layout["horizontal_paths"]) == 4
    assert all(abs(p["length_mm"] - 1820) < 1e-6 for p in layout["vertical_paths"])
    assert all(abs(p["length_mm"] - 3030) < 1e-6 for p in layout["horizontal_paths"])
    assert abs(layout["metrics"]["kerf_union_area_m2"] - 0.1146) < 1e-9
    assert layout["validation"]["passed"] is True
    # 原位最上排 01..05 放在大板上排，最下排 11..15 放在下排。
    by_code = {p["code"]: p for p in layout["placements"]}
    assert by_code["Calacatta-01"]["y_mm"] > by_code["Calacatta-11"]["y_mm"]
    assert by_code["Calacatta-05"]["x_mm"] > by_code["Calacatta-01"]["x_mm"]


def test_economic_layout_anchors_each_row_independently_and_keeps_kerf_inside():
    board = Polygon([(0, 0), (3500, 0), (3500, 2000), (0, 2000)])
    layout = build_economic_layout(board, [Part(f"Calacatta-{i:02d}") for i in range(1, 16)])
    anchors = layout["grid"]["row_anchors"]
    assert [a["envelope_y_mm"] for a in anchors] == [5.0, 610.0, 1215.0]
    assert layout["validation"]["passed"] is True
    assert layout["validation"]["vertical_paths"] == 18
    assert layout["validation"]["horizontal_paths"] == 4
    assert layout["validation"]["all_kerf_strips_inside_usable_region"] is True
    assert layout["metrics"]["remaining_tail_inside_usable_m2"] > 1.0


def test_bridge_layout_must_avoid_every_confirmed_manual_defect():
    board = Polygon([(0, 0), (3500, 0), (3500, 2000), (0, 2000)])
    layout = build_bridge_layout(board, [Part(f"Calacatta-{i:02d}") for i in range(1, 16)])
    first = layout["placements"][0]
    x, y = first["x_mm"], first["y_mm"]
    blocked = {"avoidance_zones": [{"outline_mm": [[x + 100, y + 100], [x + 160, y + 100], [x + 160, y + 150], [x + 100, y + 150]]}]}
    with pytest.raises(ValueError, match="人工瑕疵避让区冲突"):
        validate_bridge_avoidance(layout, blocked)
    assert validate_bridge_avoidance(layout, {"avoidance_zones": []})["confirmed_defect_zones"] == 0
    away = {"avoidance_zones": [{"outline_mm": [[3470, 1970], [3490, 1970], [3490, 1990], [3470, 1990]]}]}
    assert validate_bridge_avoidance(layout, away)["passed"] is True


def test_bridge_delivery_refuses_unconfirmed_cleanup(tmp_path):
    manifest = tmp_path / "cleanup_manifest.json"
    manifest.write_text(json.dumps({"record": {"status": "contour_ready", "lab_review": {"status": "candidate", "overlay_visible": True}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="排板前必须完成扫描资料清理"):
        generate_bridge_delivery(numbered_dxf=tmp_path / "missing.dxf", scan_image=tmp_path / "missing.jpg", cleanup_manifest=manifest, output_dir=tmp_path / "out")
