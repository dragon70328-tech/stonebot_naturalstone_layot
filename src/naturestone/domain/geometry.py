from __future__ import annotations

import math
from typing import Iterable, Sequence

from shapely.geometry import Polygon
from shapely.ops import unary_union

from .models import Placement, Point, RotationMode


def mm(value_mm: float) -> int:
    return int(round(value_mm * 1000))


def to_mm(value_um: int) -> float:
    return value_um / 1000.0


def coords(points: Sequence[Point]) -> list[tuple[float, float]]:
    return [(p.x, p.y) for p in points]


def polygon(points: Sequence[Point]) -> Polygon:
    if len(points) < 3:
        raise ValueError("轮廓至少需要三个顶点")
    shape = Polygon(coords(points))
    if not shape.is_valid or shape.area <= 0:
        raise ValueError("轮廓必须是无自交、无重叠边的简单多边形")
    return shape


def contains_hole(points: Sequence[Point]) -> bool:
    # A single exterior ring cannot encode an interior ring. This explicit helper
    # documents the product boundary where future hole contracts plug in.
    return polygon(points).interiors.__len__() > 0


def normalize(points: Sequence[Point], rotation_deg: int = 0) -> list[Point]:
    angle = math.radians(rotation_deg)
    c, s = round(math.cos(angle)), round(math.sin(angle))
    rotated = [(p.x * c - p.y * s, p.x * s + p.y * c) for p in points]
    min_x = min(x for x, _ in rotated)
    min_y = min(y for _, y in rotated)
    return [Point(x=int(round(x - min_x)), y=int(round(y - min_y))) for x, y in rotated]


def allowed_rotations(mode: str) -> list[int]:
    if mode == RotationMode.FIXED:
        return [0]
    if mode == RotationMode.HALF_TURN:
        return [0, 180]
    return [0, 90, 180, 270]


def placed_outline(outline: Sequence[Point], placement: Placement) -> list[Point]:
    points = normalize(outline, placement.rotation_deg)
    return [Point(x=p.x + placement.dx_um, y=p.y + placement.dy_um) for p in points]


def placed_polygon(outline: Sequence[Point], placement: Placement) -> Polygon:
    return polygon(placed_outline(outline, placement))


def area_mm2(points: Sequence[Point]) -> float:
    return polygon(points).area / 1_000_000.0


def union_area_mm2(shapes: Iterable[Polygon]) -> float:
    items = [s for s in shapes if not s.is_empty]
    return unary_union(items).area / 1_000_000.0 if items else 0.0


def delta_e(lab_a: Sequence[float], lab_b: Sequence[float]) -> float:
    return math.sqrt(sum((a - b) ** 2 for a, b in zip(lab_a, lab_b)))


def angle_difference(a: float, b: float) -> float:
    d = abs((a - b + 180.0) % 360.0 - 180.0)
    return d


def polygon_edges(part_outline: Sequence[Point], placement: Placement) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    pts = placed_outline(part_outline, placement)
    return [((pts[i].x, pts[i].y), (pts[(i + 1) % len(pts)].x, pts[(i + 1) % len(pts)].y)) for i in range(len(pts))]

