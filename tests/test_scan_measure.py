from __future__ import annotations

import numpy as np

from naturestone.application.scan_measure import CONTOUR_INSET_MM, RulerAxis, ScanCalibration, _flood_scanline, _pixel_vertices_to_mm, inset_usable_region, simplify_closed_ring
from shapely.geometry import Polygon


def test_scan_axis_converts_pixels_to_physical_coordinates():
    calibration = ScanCalibration(RulerAxis(100.0, 10.0, 20.0, 10, 0.1, 0.2), RulerAxis(500.0, 10.0, 20.0, 10, 0.1, 0.2))
    points = _pixel_vertices_to_mm(np.array([[100.0, 500.0], [200.0, 400.0]]), calibration)
    assert np.allclose(points, [[0.0, 0.0], [200.0, 200.0]])


def test_simplification_keeps_closed_rectangle_and_removes_collinear_pixels():
    points = np.array([(0, 0), (1, 0), (2, 0), (2, 1), (2, 2), (1, 2), (0, 2), (0, 1)], dtype=float)
    simplified = simplify_closed_ring(points, 0.01)
    assert len(simplified) == 4
    assert {tuple(p) for p in simplified} == {(0.0, 0.0), (2.0, 0.0), (2.0, 2.0), (0.0, 2.0)}


def test_scanline_flood_keeps_every_protrusion_in_the_next_row():
    mask = np.array([
        [0, 1, 0, 1, 0, 1, 0],
        [0, 1, 1, 1, 1, 1, 0],
    ], dtype=bool)
    reached = _flood_scanline(mask, [(1, 2)])
    assert reached.tolist() == mask.tolist()


def test_mandatory_five_millimetre_contour_inset_is_in_physical_units():
    board = Polygon([(0, 0), (1000, 0), (1000, 500), (0, 500)])
    usable = inset_usable_region(board)
    assert CONTOUR_INSET_MM == 5.0
    assert abs(usable.area - 990 * 490) < 1e-6
    # 上、下各退 5 mm 占 1000×5×2；左、右剩余宽度 10 mm 占 10×490。
    assert board.area - usable.area == 14_900
