"""曲线/孔洞几何契约 v1 的确定性求值与几何运算。

源几何始终保留参数化曲线；弦高采样只生成带明确误差上限的计算/碰撞多边形，不反写源契约。
"""
from __future__ import annotations

import math

from shapely.geometry import Polygon

from .models import ArcSegment, CurvedPartGeometry, CurveLoop, EllipseArcSegment, LineSegment, Point, SplineSegment


def _basis(index: int, degree: int, value: float, knots: list[float]) -> float:
    if degree == 0:
        if value == knots[-1]:
            return 1.0 if index == len(knots) - 2 else 0.0
        return 1.0 if knots[index] <= value < knots[index + 1] else 0.0
    left_den = knots[index + degree] - knots[index]
    right_den = knots[index + degree + 1] - knots[index + 1]
    left = ((value - knots[index]) / left_den * _basis(index, degree - 1, value, knots)) if left_den > 0 else 0.0
    right = ((knots[index + degree + 1] - value) / right_den * _basis(index + 1, degree - 1, value, knots)) if right_den > 0 else 0.0
    return left + right


def evaluate_spline(segment: SplineSegment, value: float) -> tuple[float, float]:
    low, high = segment.knots[segment.degree], segment.knots[-segment.degree - 1]
    value = min(max(value, low), high)
    if value == low:
        return float(segment.control_points[0].x), float(segment.control_points[0].y)
    if value == high:
        return float(segment.control_points[-1].x), float(segment.control_points[-1].y)
    count = len(segment.control_points); weights = segment.weights or [1.0] * count
    basis = [_basis(index, segment.degree, value, segment.knots) for index in range(count)]
    weighted = [basis[index] * weights[index] for index in range(count)]; denominator = sum(weighted)
    if denominator <= 0:
        raise ValueError("样条参数处权重和为零，无法求值")
    return sum(weighted[index] * segment.control_points[index].x for index in range(count)) / denominator, sum(weighted[index] * segment.control_points[index].y for index in range(count)) / denominator


def _adaptive(function, start: float, end: float, tolerance_um: float, depth: int = 0) -> list[tuple[float, float]]:
    a, b = function(start), function(end); midpoint = (start + end) / 2.0; m = function(midpoint)
    chord_x, chord_y = b[0] - a[0], b[1] - a[1]; length = math.hypot(chord_x, chord_y)
    if length == 0:
        sagitta = math.dist(m, a)
    else:
        sagitta = abs(chord_x * (a[1] - m[1]) - (a[0] - m[0]) * chord_y) / length
    if depth >= 16 or sagitta <= tolerance_um:
        return [a, b]
    left = _adaptive(function, start, midpoint, tolerance_um, depth + 1)
    right = _adaptive(function, midpoint, end, tolerance_um, depth + 1)
    return left[:-1] + right


def flatten_segment(segment: LineSegment | ArcSegment | EllipseArcSegment | SplineSegment, *, chord_tolerance_um: float = 10.0) -> list[tuple[float, float]]:
    if chord_tolerance_um <= 0:
        raise ValueError("弦高容差必须为正数")
    if isinstance(segment, LineSegment):
        return [(float(segment.start.x), float(segment.start.y)), (float(segment.end.x), float(segment.end.y))]
    if isinstance(segment, ArcSegment):
        def arc_at(unit: float) -> tuple[float, float]:
            angle = math.radians((segment.start_angle_mdeg + unit * segment.sweep_angle_mdeg) / 1000.0)
            return segment.center.x + segment.radius_um * math.cos(angle), segment.center.y + segment.radius_um * math.sin(angle)
        return _adaptive(arc_at, 0.0, 1.0, chord_tolerance_um)
    if isinstance(segment, EllipseArcSegment):
        rotation = math.radians(segment.rotation_mdeg / 1000.0); cos_r, sin_r = math.cos(rotation), math.sin(rotation)
        def ellipse_at(unit: float) -> tuple[float, float]:
            parameter = math.radians((segment.start_param_mdeg + unit * segment.sweep_param_mdeg) / 1000.0)
            local_x, local_y = segment.radius_x_um * math.cos(parameter), segment.radius_y_um * math.sin(parameter)
            return segment.center.x + local_x * cos_r - local_y * sin_r, segment.center.y + local_x * sin_r + local_y * cos_r
        return _adaptive(ellipse_at, 0.0, 1.0, chord_tolerance_um)
    low, high = segment.knots[segment.degree], segment.knots[-segment.degree - 1]
    return _adaptive(lambda unit: evaluate_spline(segment, low + unit * (high - low)), 0.0, 1.0, chord_tolerance_um)


def flatten_loop(loop: CurveLoop, *, chord_tolerance_um: float = 10.0) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    for segment in loop.segments:
        sampled = flatten_segment(segment, chord_tolerance_um=chord_tolerance_um)
        if points and math.dist(points[-1], sampled[0]) <= 1e-7:
            sampled = sampled[1:]
        points.extend(sampled)
    if len(points) > 1 and math.dist(points[0], points[-1]) <= 1e-7:
        points.pop()
    if len(points) < 3:
        raise ValueError("曲线环采样后不足三个不同顶点")
    return points


def curved_geometry_polygon(geometry: CurvedPartGeometry, *, chord_tolerance_um: float = 10.0) -> Polygon:
    outer_points = flatten_loop(geometry.outer, chord_tolerance_um=chord_tolerance_um)
    outer = Polygon(outer_points)
    if not outer.is_valid or outer.area <= 0:
        raise ValueError("曲线外环采样后不是有效简单多边形")
    holes = []
    for index, loop in enumerate(geometry.holes, start=1):
        hole = Polygon(flatten_loop(loop, chord_tolerance_um=chord_tolerance_um))
        if not hole.is_valid or hole.area <= 0:
            raise ValueError(f"曲线第 {index} 个孔洞采样后无效")
        if not outer.buffer(1e-6).covers(hole):
            raise ValueError(f"曲线第 {index} 个孔洞超出外轮廓")
        if any(hole.intersection(existing).area > 1e-6 for existing in holes):
            raise ValueError(f"曲线第 {index} 个孔洞与其他孔洞重叠")
        holes.append(hole)
    result = Polygon(outer_points, holes=[list(hole.exterior.coords)[:-1] for hole in holes])
    if not result.is_valid or result.area <= 0:
        raise ValueError("曲线与孔洞组合后不是有效几何")
    return result


def curved_area_mm2(geometry: CurvedPartGeometry, *, chord_tolerance_um: float = 10.0) -> float:
    return float(curved_geometry_polygon(geometry, chord_tolerance_um=chord_tolerance_um).area) / 1_000_000.0


def curved_bounds_um(geometry: CurvedPartGeometry, *, chord_tolerance_um: float = 10.0) -> tuple[float, float, float, float]:
    return tuple(float(value) for value in curved_geometry_polygon(geometry, chord_tolerance_um=chord_tolerance_um).bounds)


def transform_curved_geometry(geometry: CurvedPartGeometry, *, rotation_mdeg: int = 0, dx_um: int = 0, dy_um: int = 0) -> CurvedPartGeometry:
    angle = math.radians(rotation_mdeg / 1000.0); cosine, sine = math.cos(angle), math.sin(angle)
    def point(value: Point) -> Point:
        return Point(x=int(round(value.x * cosine - value.y * sine + dx_um)), y=int(round(value.x * sine + value.y * cosine + dy_um)))
    def segment(item):
        if isinstance(item, LineSegment):
            return LineSegment(start=point(item.start), end=point(item.end))
        if isinstance(item, ArcSegment):
            return ArcSegment(center=point(item.center), radius_um=item.radius_um, start_angle_mdeg=item.start_angle_mdeg + rotation_mdeg, sweep_angle_mdeg=item.sweep_angle_mdeg)
        if isinstance(item, EllipseArcSegment):
            return EllipseArcSegment(center=point(item.center), radius_x_um=item.radius_x_um, radius_y_um=item.radius_y_um, rotation_mdeg=item.rotation_mdeg + rotation_mdeg, start_param_mdeg=item.start_param_mdeg, sweep_param_mdeg=item.sweep_param_mdeg)
        return SplineSegment(degree=item.degree, control_points=[point(value) for value in item.control_points], knots=list(item.knots), weights=list(item.weights))
    return CurvedPartGeometry(outer=CurveLoop(segments=[segment(item) for item in geometry.outer.segments]), holes=[CurveLoop(segments=[segment(item) for item in loop.segments]) for loop in geometry.holes])
