"""曲线/孔洞零件的排板几何适配层。

提供带孔碰撞多边形、净面积、锯缝面积和边界/限制区检查；本模块尚未替换正式排板器的直边选择器。
"""
from __future__ import annotations

import math

from shapely.geometry import Polygon
from shapely.affinity import translate

from .curve_ops import curved_geometry_polygon, transform_curved_geometry
from .models import CurvedPartGeometry


def placed_curved_polygon(geometry: CurvedPartGeometry, *, rotation_mdeg: int = 0, dx_um: int = 0, dy_um: int = 0, chord_tolerance_um: float = 10.0) -> Polygon:
    """返回旋转平移后的带孔碰撞多边形；弦高采样不反写源曲线。"""
    placed = transform_curved_geometry(geometry, rotation_mdeg=rotation_mdeg, dx_um=dx_um, dy_um=dy_um)
    return curved_geometry_polygon(placed, chord_tolerance_um=chord_tolerance_um)


def curved_net_area_mm2(polygon: Polygon) -> float:
    return float(polygon.area) / 1_000_000.0


def curved_cut_length_mm(polygon: Polygon) -> float:
    """外轮廓与全部孔边的总切割长度；Shapely Polygon.length 已包含内环。"""
    return float(polygon.length) / 1000.0


def curved_kerf_area_mm2(polygon: Polygon, *, kerf_um: int) -> float:
    if kerf_um < 0:
        raise ValueError("锯缝宽度不能为负数")
    return curved_cut_length_mm(polygon) * (kerf_um / 1000.0) / 2.0


def check_curved_placement(shape: Polygon, *, slab_boundary: Polygon, restrictions: list[Polygon], kerf_um: int, margin_um: int) -> dict:
    """按正式排板同样的半锯缝外扩和限制区缓冲检查曲线带孔零件。"""
    if kerf_um < 0 or margin_um < 0:
        raise ValueError("锯缝与避让边距不能为负数")
    expanded = shape.buffer(kerf_um / 2.0)
    violations: list[dict] = []
    if not slab_boundary.covers(expanded):
        violations.append({"code": "placement.out-of-bounds", "detail": "含锯缝外扩的曲线零件超出大板内缩边界"})
    for index, region in enumerate(restrictions):
        if expanded.intersects(region.buffer(margin_um)):
            violations.append({"code": "placement.restriction", "restriction_index": index, "detail": "含锯缝外扩的曲线零件碰到已确认限制区缓冲"})
    return {"valid": not violations, "violations": violations, "expanded_area_mm2": float(expanded.area) / 1_000_000.0, "cut_length_mm": curved_cut_length_mm(shape), "kerf_area_mm2": curved_kerf_area_mm2(shape, kerf_um=kerf_um)}


def _grid_candidates(low: float, high: float, step: int, preferred: list[float]) -> list[float]:
    values = set()
    position = math.ceil(low / step) * step
    while position <= high:
        values.add(int(position)); position += step
    for value in preferred:
        if low <= value <= high:
            values.add(int(math.ceil(value / step) * step))
    return sorted(values)


def find_curved_placement(geometry: CurvedPartGeometry, *, slab_boundary: Polygon, restrictions: list[Polygon] | None = None, occupied_expanded: list[Polygon] | None = None, rotations_mdeg: tuple[int, ...] = (0, 90_000, 180_000, 270_000), kerf_um: int = 5000, margin_um: int = 5000, chord_tolerance_um: float = 10.0, grid_step_um: int = 5000) -> dict | None:
    """确定性网格搜索首个合法落位；换向优先、同向按 y 再 x。只用于带孔曲线适配验证。"""
    if grid_step_um <= 0:
        raise ValueError("排板搜索网格必须为正数")
    restrictions = restrictions or []; occupied_expanded = occupied_expanded or []
    boundary_min_x, boundary_min_y, boundary_max_x, boundary_max_y = slab_boundary.bounds
    for rotation in rotations_mdeg:
        local = placed_curved_polygon(geometry, rotation_mdeg=rotation, chord_tolerance_um=chord_tolerance_um)
        min_x, min_y, max_x, max_y = local.bounds; width, height = max_x - min_x, max_y - min_y
        shape_dx_low = boundary_min_x + kerf_um / 2.0 + 1.0 - min_x
        shape_dx_high = boundary_max_x - kerf_um / 2.0 - 1.0 - max_x
        shape_dy_low = boundary_min_y + kerf_um / 2.0 + 1.0 - min_y
        shape_dy_high = boundary_max_y - kerf_um / 2.0 - 1.0 - max_y
        if shape_dx_low > shape_dx_high or shape_dy_low > shape_dy_high:
            continue
        x_floor, y_floor = boundary_min_x, boundary_min_y
        preferred_x = [shape_dx_low, shape_dx_high]
        preferred_y = [shape_dy_low, shape_dy_high]
        for block in occupied_expanded:
            block_min_x, block_min_y, block_max_x, block_max_y = block.bounds
            preferred_x.append(block_max_x + kerf_um / 2.0 + 1.0 - min_x)
            preferred_y.append(block_max_y + kerf_um / 2.0 + 1.0 - min_y)
        dx_values = _grid_candidates(shape_dx_low, shape_dx_high, grid_step_um, preferred_x)
        dy_values = _grid_candidates(shape_dy_low, shape_dy_high, grid_step_um, preferred_y)
        for dy in dy_values:
            for dx in dx_values:
                candidate = translate(local, xoff=dx, yoff=dy)
                expanded = candidate.buffer(kerf_um / 2.0)
                if any(expanded.intersects(block) for block in occupied_expanded):
                    continue
                check = check_curved_placement(candidate, slab_boundary=slab_boundary, restrictions=restrictions, kerf_um=kerf_um, margin_um=margin_um)
                if check["valid"]:
                    return {"rotation_mdeg": rotation, "dx_um": dx, "dy_um": dy, "shape": candidate, "expanded": expanded, **check}
    return None
