"""curve-geometry-v1 的原生 DXF 写出与回读校验（独立于当前直边加工交付）。"""
from __future__ import annotations

import math
from pathlib import Path

import ezdxf

from ..domain.models import ArcSegment, CurvedPartGeometry, EllipseArcSegment, LineSegment, Point, SplineSegment


def _vec(point: Point) -> tuple[float, float]:
    return point.x / 1000.0, point.y / 1000.0


def _write_segment(msp, segment, layer: str) -> None:
    if isinstance(segment, LineSegment):
        msp.add_line(_vec(segment.start), _vec(segment.end), dxfattribs={"layer": layer})
    elif isinstance(segment, ArcSegment):
        center = _vec(segment.center); radius = segment.radius_um / 1000.0
        if abs(segment.sweep_angle_mdeg) == 360_000:
            msp.add_circle(center, radius, dxfattribs={"layer": layer})
        elif segment.sweep_angle_mdeg > 0:
            msp.add_arc(center, radius, segment.start_angle_mdeg / 1000.0, (segment.start_angle_mdeg + segment.sweep_angle_mdeg) / 1000.0, dxfattribs={"layer": layer})
        else:
            msp.add_arc(center, radius, (segment.start_angle_mdeg + segment.sweep_angle_mdeg) / 1000.0, segment.start_angle_mdeg / 1000.0, dxfattribs={"layer": layer})
    elif isinstance(segment, EllipseArcSegment):
        center = _vec(segment.center); rotation = math.radians(segment.rotation_mdeg / 1000.0)
        major = (segment.radius_x_um / 1000.0 * math.cos(rotation), segment.radius_x_um / 1000.0 * math.sin(rotation), 0.0)
        ratio = segment.radius_y_um / segment.radius_x_um
        if abs(segment.sweep_param_mdeg) == 360_000:
            start, end = 0.0, 2 * math.pi
        elif segment.sweep_param_mdeg > 0:
            start, end = math.radians(segment.start_param_mdeg / 1000.0), math.radians((segment.start_param_mdeg + segment.sweep_param_mdeg) / 1000.0)
        else:
            start, end = math.radians((segment.start_param_mdeg + segment.sweep_param_mdeg) / 1000.0), math.radians(segment.start_param_mdeg / 1000.0)
        if abs(end - start) > 2 * math.pi:
            start, end = 0.0, 2 * math.pi
        msp.add_ellipse(center, major_axis=major, ratio=ratio, start_param=start, end_param=end, dxfattribs={"layer": layer})
    else:
        control = [_vec(point) for point in segment.control_points]
        if segment.weights:
            msp.add_rational_spline(control, segment.weights, degree=segment.degree, knots=segment.knots, dxfattribs={"layer": layer})
        else:
            msp.add_open_spline(control, degree=segment.degree, knots=segment.knots, dxfattribs={"layer": layer})


def write_curved_geometry_to_modelspace(msp, geometry: CurvedPartGeometry, *, outer_layer: str = "OUTER", hole_prefix: str = "HOLE_") -> None:
    for segment in geometry.outer.segments:
        _write_segment(msp, segment, outer_layer)
    for index, hole in enumerate(geometry.holes, start=1):
        for segment in hole.segments:
            _write_segment(msp, segment, f"{hole_prefix}{index}")


def write_curved_geometry_dxf(geometry: CurvedPartGeometry, destination: str | Path) -> Path:
    doc = ezdxf.new("R2018"); doc.units = ezdxf.units.MM; msp = doc.modelspace()
    write_curved_geometry_to_modelspace(msp, geometry)
    path = Path(destination); path.parent.mkdir(parents=True, exist_ok=True); doc.saveas(path); return path


def _read_segment(entity) -> object:
    kind = entity.dxftype()
    if kind == "LINE":
        return LineSegment(start=Point(x=int(round(entity.dxf.start.x * 1000)), y=int(round(entity.dxf.start.y * 1000))), end=Point(x=int(round(entity.dxf.end.x * 1000)), y=int(round(entity.dxf.end.y * 1000))))
    if kind == "CIRCLE":
        return ArcSegment(center=Point(x=int(round(entity.dxf.center.x * 1000)), y=int(round(entity.dxf.center.y * 1000))), radius_um=int(round(entity.dxf.radius * 1000)), start_angle_mdeg=0, sweep_angle_mdeg=360_000)
    if kind == "ARC":
        start, end = float(entity.dxf.start_angle), float(entity.dxf.end_angle); sweep = (end - start) % 360.0
        return ArcSegment(center=Point(x=int(round(entity.dxf.center.x * 1000)), y=int(round(entity.dxf.center.y * 1000))), radius_um=int(round(entity.dxf.radius * 1000)), start_angle_mdeg=int(round(start * 1000)), sweep_angle_mdeg=int(round(sweep * 1000)))
    if kind == "ELLIPSE":
        center = entity.dxf.center; major = entity.dxf.major_axis; radius_x = int(round(math.hypot(major.x, major.y) * 1000)); radius_y = int(round(radius_x * float(entity.dxf.ratio)))
        rotation = int(round(math.degrees(math.atan2(major.y, major.x)) * 1000)); start, end = float(entity.dxf.start_param), float(entity.dxf.end_param); sweep = end - start
        if sweep <= 0: sweep += 2 * math.pi
        if abs(sweep - 2 * math.pi) < 1e-7:
            start_mdeg, sweep_mdeg = 0, 360_000
        else:
            start_mdeg, sweep_mdeg = int(round(math.degrees(start) * 1000)), int(round(math.degrees(sweep) * 1000))
        return EllipseArcSegment(center=Point(x=int(round(center.x * 1000)), y=int(round(center.y * 1000))), radius_x_um=radius_x, radius_y_um=radius_y, rotation_mdeg=rotation, start_param_mdeg=start_mdeg, sweep_param_mdeg=sweep_mdeg)
    if kind == "SPLINE":
        raw_weights = getattr(entity, "weights", None)
        weights = [float(value) for value in raw_weights] if raw_weights is not None and len(raw_weights) else []
        return SplineSegment(degree=int(entity.dxf.degree), control_points=[Point(x=int(round(float(point[0] if not hasattr(point, "x") else point.x) * 1000)), y=int(round(float(point[1] if not hasattr(point, "y") else point.y) * 1000))) for point in entity.control_points], knots=[float(value) for value in entity.knots], weights=weights)
    raise ValueError(f"不支持回读的曲线实体：{kind}")


def verify_curved_geometry_dxf(path: str | Path, expected: CurvedPartGeometry) -> dict:
    doc = ezdxf.readfile(Path(path)); actual: list[object] = []
    expected_layers = ["OUTER"] + [f"HOLE_{index}" for index in range(1, len(expected.holes) + 1)]
    by_layer: dict[str, list[object]] = {}
    for entity in doc.modelspace():
        by_layer.setdefault(str(entity.dxf.layer), []).append(_read_segment(entity))
    actual = [segment for layer in expected_layers for segment in by_layer.get(layer, [])]
    wanted = [segment for loop in [expected.outer, *expected.holes] for segment in loop.segments]
    if len(actual) != len(wanted):
        raise ValueError(f"曲线 DXF 回读段数不符：期望 {len(wanted)}，实际 {len(actual)}")
    for index, (want, got) in enumerate(zip(wanted, actual), start=1):
        if want.kind != got.kind:
            raise ValueError(f"曲线 DXF 第 {index} 段类型不符：期望 {want.kind}，实际 {got.kind}")
        if isinstance(want, LineSegment):
            if want.start != got.start or want.end != got.end:
                raise ValueError(f"曲线 DXF 第 {index} 段直线回读不符")
        elif isinstance(want, ArcSegment):
            expected_start = want.start_angle_mdeg if want.sweep_angle_mdeg > 0 else want.start_angle_mdeg + want.sweep_angle_mdeg
            expected_sweep = abs(want.sweep_angle_mdeg)
            angle_delta = abs((expected_start - got.start_angle_mdeg + 180_000) % 360_000 - 180_000)
            if math.dist((want.center.x, want.center.y), (got.center.x, got.center.y)) > 2 or want.radius_um != got.radius_um or abs(expected_sweep - got.sweep_angle_mdeg) > 2 or (expected_sweep != 360_000 and angle_delta > 2):
                raise ValueError(f"曲线 DXF 第 {index} 段圆弧回读不符")
        elif isinstance(want, EllipseArcSegment):
            if math.dist((want.center.x, want.center.y), (got.center.x, got.center.y)) > 2 or want.radius_x_um != got.radius_x_um or want.radius_y_um != got.radius_y_um or abs((want.rotation_mdeg - got.rotation_mdeg + 180_000) % 360_000 - 180_000) > 2:
                raise ValueError(f"曲线 DXF 第 {index} 段椭圆回读不符")
        elif isinstance(want, SplineSegment):
            if want.degree != got.degree or want.control_points != got.control_points or len(want.knots) != len(got.knots) or any(abs(a - b) > 1e-9 for a, b in zip(want.knots, got.knots)):
                raise ValueError(f"曲线 DXF 第 {index} 段样条回读不符")
    return {"segment_count": len(wanted), "kinds": [segment.kind for segment in actual], "verified": True}
