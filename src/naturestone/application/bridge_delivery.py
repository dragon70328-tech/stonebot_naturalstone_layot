from __future__ import annotations

import csv
import hashlib
import json
import math
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

import ezdxf
from ezdxf import bbox
from ezdxf.enums import TextEntityAlignment
import numpy as np
from PIL import Image, ImageDraw, ImageFont
import shapely
from shapely.geometry import Polygon, box
from shapely.ops import unary_union

from .dxf_audit import NUMBER_TEXT_HEIGHT_MM, NUMBER_TEXT_WIDTH_FACTOR, assign_numbers, extract_parts
from .scan_measure import CONTOUR_INSET_MM, inset_usable_region


DARK = (20, 27, 24)
GREEN = (0, 224, 104)
AMBER = (255, 166, 35)
YELLOW = (255, 203, 87)
RED = (239, 83, 80)
CYAN = (80, 200, 210)
# 白色/灰色石板背景上的高对比配色：只给编号文字染色，不加任何底签、背景
# 或外框。效果图用深紫轮廓+深蓝编号，规划图用深青轮廓+深绿编号。
EFFECT_OUTLINE_RGB = (94, 42, 165)
EFFECT_TEXT_RGB = (0, 62, 145)
PLAN_OUTLINE_RGB = (0, 105, 92)
PLAN_TEXT_RGB = (0, 105, 62)
TITLE_RGB = (238, 242, 235)
SUBTITLE_RGB = (170, 190, 180)


def _largest_reusable_rectangle(residual: Any, cell_mm: float = 5.0) -> dict[str, Any]:
    """在余料中估算最大轴对齐可用矩形（5mm栅格保守近似）。"""
    if residual.is_empty:
        return {"area_m2": 0.0, "rectangle_mm": None}
    minx, miny, maxx, maxy = residual.bounds
    nx, ny = math.floor((maxx - minx) / cell_mm), math.floor((maxy - miny) / cell_mm)
    xs, ys = minx + (np.arange(nx) + 0.5) * cell_mm, miny + (np.arange(ny) + 0.5) * cell_mm
    gx, gy = np.meshgrid(xs, ys)
    # 保守内缩，保证估算出的矩形不会只因栅格采样而越过实际余料边界。
    allowed = shapely.contains_xy(residual.buffer(-cell_mm * 0.71), gx, gy)
    heights = [0] * nx
    best_cells, best_rect = 0, None
    for row in range(ny):
        for col in range(nx):
            heights[col] = heights[col] + 1 if allowed[row, col] else 0
        stack: list[int] = []
        for col in range(nx + 1):
            height = heights[col] if col < nx else 0
            while stack and heights[stack[-1]] > height:
                hh = heights[stack.pop()]
                start = stack[-1] + 1 if stack else 0
                cells = hh * (col - start)
                if cells > best_cells:
                    best_cells = cells
                    best_rect = (minx + start * cell_mm, miny + (row - hh + 1) * cell_mm, (col - start) * cell_mm, hh * cell_mm)
            stack.append(col)
    return {"area_m2": best_cells * cell_mm * cell_mm / 1e6, "rectangle_mm": [round(v, 2) for v in best_rect] if best_rect else None, "grid_mm": cell_mm, "method": "conservative inscribed axis-aligned rectangle"}


def _lum_bilinear(source: np.ndarray, px: np.ndarray, py: np.ndarray) -> np.ndarray:
    h, w = source.shape[:2]
    px = np.clip(px, 0, w - 1.000001)
    py = np.clip(py, 0, h - 1.000001)
    x0, y0 = np.floor(px).astype(int), np.floor(py).astype(int)
    fx, fy = (px - x0)[..., None], (py - y0)[..., None]
    return (source[y0, x0] * (1 - fx) * (1 - fy) + source[y0, x0 + 1] * fx * (1 - fy) + source[y0 + 1, x0] * (1 - fx) * fy + source[y0 + 1, x0 + 1] * fx * fy).clip(0, 255).astype(np.uint8)


def sample_texture_for_original(source: np.ndarray, calibration: dict[str, Any], *, x_mm: float, y_mm: float, width_mm: float, height_mm: float, rotation_deg: int, output_px: int = 600) -> tuple[Image.Image, dict[str, Any]]:
    """从扫描图采样零件实际占据的区域，并还原到零件原位方向。"""
    if rotation_deg not in {0, 90, 180, 270}:
        raise ValueError("桥切纹理采样只允许 0/90/180/270 度")
    sx = calibration["horizontal"].get("mm_per_px", calibration["horizontal"]["tick_interval_mm"] / calibration["horizontal"]["tick_period_px"])
    sy = calibration["vertical"].get("mm_per_px", calibration["vertical"]["tick_interval_mm"] / calibration["vertical"]["tick_period_px"])
    ox = calibration["horizontal"]["origin_px"]
    oy = calibration["vertical"]["origin_px"]
    u = (np.arange(output_px, dtype=float) + 0.5) / output_px * width_mm
    v = (1 - (np.arange(output_px, dtype=float) + 0.5) / output_px) * height_mm
    uu, vv = np.meshgrid(u, v)
    if rotation_deg == 0:
        local_x, local_y = uu, vv
    elif rotation_deg == 90:
        local_x, local_y = width_mm - vv, uu
    elif rotation_deg == 180:
        local_x, local_y = width_mm - uu, height_mm - vv
    else:
        local_x, local_y = vv, height_mm - uu
    absolute_x, absolute_y = x_mm + local_x, y_mm + local_y
    px, py = ox + absolute_x / sx, oy - absolute_y / sy
    rgb = _lum_bilinear(source, px, py)
    return Image.fromarray(rgb, "RGB"), {"x_min_px": float(px.min()), "y_min_px": float(py.min()), "x_max_px": float(px.max()), "y_max_px": float(py.max())}


def _find_grid(board: Polygon, *, cols: int, rows: int, pitch_mm: float) -> dict[str, Any]:
    usable = inset_usable_region(board)
    if usable.geom_type != "Polygon":
        raise ValueError("内退后的可切割区域不是单一连续区域")
    # 刀路中心线间距 pitch=零件尺寸+kerf。外轮廓刀路在外侧补偿半个刀宽，
    # 因此整组零件连同外刀缝的包络比中心线跨度各多一个 kerf。
    # 共有 cols+1 条竖向刀路中心线，从最左外侧到最右外侧跨越 cols 个节距；
    # 横向同理。两端再各加半个刀宽，得到材料包络范围。
    center_w, center_h = cols * pitch_mm, rows * pitch_mm
    half_kerf = (pitch_mm - 600.0) / 2
    envelope_w, envelope_h = center_w + (pitch_mm - 600.0), center_h + (pitch_mm - 600.0)
    minx, miny, maxx, maxy = usable.bounds
    candidates = []
    for cx in np.arange(math.ceil(minx), math.floor(maxx - envelope_w) + 0.001, 5.0):
        for cy in np.arange(math.ceil(miny), math.floor(maxy - envelope_h) + 0.001, 5.0):
            envelope = box(cx - half_kerf, cy - half_kerf, cx - half_kerf + envelope_w, cy - half_kerf + envelope_h)
            if usable.covers(envelope):
                clearance = envelope.boundary.distance(usable.boundary)
                candidates.append((float(clearance), -abs((cx + center_w / 2) - (minx + maxx) / 2), float(cx), float(cy)))
    if not candidates:
        raise ValueError("一张大板内无法在不放宽约束的情况下容纳全部零件")
    clearance, _, path_x0, path_y0 = max(candidates)
    return {"usable": usable, "path_x0": path_x0, "path_y0": path_y0, "cols": cols, "rows": rows, "pitch_mm": pitch_mm, "center_span": [center_w, center_h], "envelope_size": [envelope_w, envelope_h], "min_clearance_mm": clearance}


def build_bridge_layout(board: Polygon, original_parts: list[Any], *, kerf_mm: float = 5.0, cols: int = 5, rows: int = 3) -> dict[str, Any]:
    if len(original_parts) != cols * rows or any(abs(p.geometry.bounds[2] - p.geometry.bounds[0] - 600) > 1e-6 or abs(p.geometry.bounds[3] - p.geometry.bounds[1] - 600) > 1e-6 for p in original_parts):
        raise ValueError("当前桥切网格需要 15 块 600×600 mm 规格板")
    grid = _find_grid(board, cols=cols, rows=rows, pitch_mm=600 + kerf_mm)
    pitch = grid["pitch_mm"]
    placements = []
    # 保持原位阅读矩阵：最上排 01..05，对应大板上排；旋转全部为 0°，
    # 保持扫描纹理方向。允许集合是 0/90/180/270，桥切机可执行此方案。
    for row_from_bottom in range(rows):
        for col in range(cols):
            original_row = rows - 1 - row_from_bottom
            part = original_parts[original_row * cols + col]
            x = grid["path_x0"] + col * pitch + kerf_mm / 2
            y = grid["path_y0"] + row_from_bottom * pitch + kerf_mm / 2
            placements.append({"code": part.number, "x_mm": float(x), "y_mm": float(y), "width_mm": 600.0, "height_mm": 600.0, "rotation_deg": 0, "polygon": box(x, y, x + 600, y + 600)})
    placements.sort(key=lambda p: p["code"])
    vertical_paths = [{"id": f"V{i + 1:02d}", "axis": "vertical", "center_x_mm": grid["path_x0"] + i * pitch, "y_start_mm": grid["path_y0"] - kerf_mm / 2, "y_end_mm": grid["path_y0"] + rows * pitch + kerf_mm / 2} for i in range(cols + 1)]
    horizontal_paths = [{"id": f"H{i + 1:02d}", "axis": "horizontal", "center_y_mm": grid["path_y0"] + i * pitch, "x_start_mm": grid["path_x0"] - kerf_mm / 2, "x_end_mm": grid["path_x0"] + cols * pitch + kerf_mm / 2} for i in range(rows + 1)]
    strips = []
    for p in vertical_paths:
        strips.append(box(p["center_x_mm"] - kerf_mm / 2, p["y_start_mm"], p["center_x_mm"] + kerf_mm / 2, p["y_end_mm"]))
        p["length_mm"] = p["y_end_mm"] - p["y_start_mm"]
    for p in horizontal_paths:
        strips.append(box(p["x_start_mm"], p["center_y_mm"] - kerf_mm / 2, p["x_end_mm"], p["center_y_mm"] + kerf_mm / 2))
        p["length_mm"] = p["x_end_mm"] - p["x_start_mm"]
    kerf_area = unary_union(strips).area
    expanded = [p["polygon"].buffer(kerf_mm / 2) for p in placements]
    violations = []
    for placement, halo in zip(placements, expanded):
        if not grid["usable"].covers(halo):
            violations.append(placement["code"] + " 超出内退5mm可切割区")
    for i in range(len(expanded)):
        for j in range(i + 1, len(expanded)):
            if expanded[i].intersection(expanded[j]).area > 1e-6:
                violations.append(f"{placements[i]['code']} 与 {placements[j]['code']} 重叠或锯缝不足")
    if violations:
        raise ValueError("；".join(violations))
    parts_area = sum(p["polygon"].area for p in placements)
    slab_area, usable_area = board.area, grid["usable"].area
    used_with_kerf = unary_union([p["polygon"] for p in placements] + strips)
    residual = grid["usable"].difference(used_with_kerf)
    largest = _largest_reusable_rectangle(residual)
    metrics = {"part_area_m2": parts_area / 1e6, "slab_gross_area_m2": slab_area / 1e6, "usable_area_after_5mm_inset_m2": usable_area / 1e6, "kerf_union_area_m2": kerf_area / 1e6, "remaining_tail_inside_usable_m2": (usable_area - used_with_kerf.area) / 1e6, "edge_inset_area_m2": (slab_area - usable_area) / 1e6, "gross_yield": parts_area / slab_area, "usable_area_utilization": parts_area / usable_area, "board_utilization_with_kerf": used_with_kerf.area / slab_area, "largest_reusable_rectangle_approx_m2": largest["area_m2"], "largest_reusable_rectangle_mm": largest["rectangle_mm"], "reusable_rectangle_method": largest["method"]}
    return {"grid": grid, "placements": placements, "vertical_paths": vertical_paths, "horizontal_paths": horizontal_paths, "kerf_strips": strips, "kerf_mm": kerf_mm, "metrics": metrics, "validation": {"passed": True, "violations": [], "all_rotations_allowed": True, "all_expanded_parts_inside_usable_region": True, "pairwise_kerf_checked": True, "straight_through_cuts": len(vertical_paths) + len(horizontal_paths)}}


def build_economic_layout(board: Polygon, original_parts: list[Any], *, kerf_mm: float = 5.0, cols: int = 5, rows: int = 3) -> dict[str, Any]:
    """左下起排的节约版：每排独立寻找最低可行位置，允许排与排错位。"""
    if kerf_mm != 5.0 or len(original_parts) != cols * rows:
        raise ValueError("节约版当前参数为15块规格板、5mm刀路")
    usable = inset_usable_region(board)
    if usable.geom_type != "Polygon":
        raise ValueError("可切切割区域不连续")
    pitch = 600.0 + kerf_mm
    # 一排5件的材料包络：成品跨度3020，左右外刀缝各5，共3030；
    # 高度600+上下外刀缝10=610。adjacent rows env overlap5因为共用一条刀缝。
    env_w, env_h = cols * pitch + kerf_mm, 600.0 + 2 * kerf_mm
    min_bound_x, min_bound_y, max_bound_x, max_bound_y = usable.bounds

    def leftmost_at_y(y: float) -> float | None:
        x = math.floor(min_bound_x * 2) / 2
        upper = math.floor((max_bound_x - env_w) * 2) / 2
        while x <= upper + 1e-9:
            if usable.covers(box(x, y, x + env_w, y + env_h)):
                return x
            x += 0.5
        return None

    row_anchors: list[dict[str, float]] = []
    previous_y: float | None = None
    for row_index in range(rows):
        y = math.floor(min_bound_y * 2) / 2 if previous_y is None else previous_y + pitch
        y = max(y, math.floor(min_bound_y * 2) / 2)
        found = None
        while y + env_h <= max_bound_y + 1e-9:
            x = leftmost_at_y(y)
            if x is not None:
                found = {"row_from_bottom": row_index, "envelope_x_mm": x, "envelope_y_mm": y}
                break
            y += 0.5
        if found is None:
            raise ValueError(f"第 {row_index + 1} 排无法在保持5mm刀路时放入可切割区")
        row_anchors.append(found)
        previous_y = y

    placements = []
    for row in row_anchors:
        row_from_bottom = int(row["row_from_bottom"])
        original_row = rows - 1 - row_from_bottom
        # 材料包络左、下各含5mm外刀缝；成品从包络向内5mm开始。
        first_x = row["envelope_x_mm"] + kerf_mm
        first_y = row["envelope_y_mm"] + kerf_mm
        for col in range(cols):
            part = original_parts[original_row * cols + col]
            x, y = first_x + col * pitch, first_y
            placements.append({"code": part.number, "x_mm": float(x), "y_mm": float(y), "width_mm": 600.0, "height_mm": 600.0, "rotation_deg": 0, "row_from_bottom": row_from_bottom, "column": col, "polygon": box(x, y, x + 600.0, y + 600.0)})
    placements.sort(key=lambda p: p["code"])

    strips: list[Polygon] = []
    vertical_paths: list[dict[str, Any]] = []
    horizontal_paths: list[dict[str, Any]] = []
    row_prefix = ["B", "M", "T"]
    # 每排的竖向刀：五列零件需要六条边界刀，外侧刀缝在包络内。
    for row in row_anchors:
        r = int(row["row_from_bottom"])
        prefix = row_prefix[r] if r < len(row_prefix) else f"R{r}"
        for i in range(cols + 1):
            strip = box(row["envelope_x_mm"] + i * pitch, row["envelope_y_mm"], row["envelope_x_mm"] + i * pitch + kerf_mm, row["envelope_y_mm"] + env_h)
            strips.append(strip)
            vertical_paths.append({"id": f"V{prefix}{i + 1:02d}", "axis": "vertical", "row_from_bottom": r, "center_x_mm": row["envelope_x_mm"] + i * pitch + kerf_mm / 2, "y_start_mm": row["envelope_y_mm"], "y_end_mm": row["envelope_y_mm"] + env_h, "length_mm": env_h})
    # 横向四条通刀：底、两道排间共用刀缝、顶。排间刀缝取相邻两排包络并集，
    # 这样错位后仍能一刀切开两排，同时覆盖两排各自所需的整段边界。
    for boundary in range(rows + 1):
        if boundary == 0:
            y0, x0, x1 = row_anchors[0]["envelope_y_mm"], row_anchors[0]["envelope_x_mm"], row_anchors[0]["envelope_x_mm"] + env_w
        elif boundary == rows:
            last = row_anchors[-1]
            y0, x0, x1 = last["envelope_y_mm"] + env_h - kerf_mm, last["envelope_x_mm"], last["envelope_x_mm"] + env_w
        else:
            lower, upper = row_anchors[boundary - 1], row_anchors[boundary]
            y0 = upper["envelope_y_mm"]
            x0, x1 = min(lower["envelope_x_mm"], upper["envelope_x_mm"]), max(lower["envelope_x_mm"] + env_w, upper["envelope_x_mm"] + env_w)
        strip = box(x0, y0, x1, y0 + kerf_mm)
        strips.append(strip)
        horizontal_paths.append({"id": f"H{boundary + 1:02d}", "axis": "horizontal", "center_y_mm": y0 + kerf_mm / 2, "x_start_mm": x0, "x_end_mm": x1, "length_mm": x1 - x0})

    violations: list[str] = []
    expanded = [p["polygon"].buffer(kerf_mm / 2) for p in placements]
    for placement, halo in zip(placements, expanded):
        if not usable.covers(halo):
            violations.append(placement["code"] + " 超出内退5mm可切割区")
    for i in range(len(expanded)):
        for j in range(i + 1, len(expanded)):
            if expanded[i].intersection(expanded[j]).area > 1e-6:
                violations.append(f"{placements[i]['code']} 与 {placements[j]['code']} 重叠或锯缝不足")
    for strip in strips:
        if not usable.buffer(1e-6).covers(strip):
            violations.append("存在超出可切割区的刀缝")
            break
    if violations:
        raise ValueError("；".join(violations))
    parts_area = sum(p["polygon"].area for p in placements)
    kerf_geometry = unary_union(strips)
    used_with_kerf = unary_union([p["polygon"] for p in placements] + strips)
    slab_area, usable_area = board.area, usable.area
    residual = usable.difference(used_with_kerf)
    largest = _largest_reusable_rectangle(residual)
    metrics = {"part_area_m2": parts_area / 1e6, "slab_gross_area_m2": slab_area / 1e6, "usable_area_after_5mm_inset_m2": usable_area / 1e6, "kerf_union_area_m2": kerf_geometry.area / 1e6, "remaining_tail_inside_usable_m2": (usable_area - used_with_kerf.area) / 1e6, "edge_inset_area_m2": (slab_area - usable_area) / 1e6, "gross_yield": parts_area / slab_area, "usable_area_utilization": parts_area / usable_area, "board_utilization_with_kerf": used_with_kerf.area / slab_area, "largest_reusable_rectangle_approx_m2": largest["area_m2"], "largest_reusable_rectangle_mm": largest["rectangle_mm"], "reusable_rectangle_method": largest["method"]}
    return {"grid": {"cols": cols, "rows": rows, "pitch_mm": pitch, "row_anchors": row_anchors, "mode": "bottom_left_staggered"}, "placements": placements, "vertical_paths": vertical_paths, "horizontal_paths": horizontal_paths, "kerf_strips": strips, "kerf_mm": kerf_mm, "metrics": metrics, "residual_geometry": residual, "validation": {"passed": True, "violations": [], "all_rotations_allowed": True, "all_expanded_parts_inside_usable_region": True, "pairwise_kerf_checked": True, "all_kerf_strips_inside_usable_region": True, "straight_through_cuts": len(vertical_paths) + len(horizontal_paths), "vertical_paths": len(vertical_paths), "horizontal_paths": len(horizontal_paths)}}


def _centered_text(msp: Any, value: str, x: float, y: float, layer: str, *, color: int = 2, height: float = NUMBER_TEXT_HEIGHT_MM, width: float = NUMBER_TEXT_WIDTH_FACTOR, dashes: bool = True, rgb: tuple[int, int, int] | None = None) -> Any:
    text = msp.add_text(value, dxfattribs={"layer": layer, "color": color, "height": height, "width": width, "style": "Standard"})
    if rgb is not None:
        text.rgb = rgb
    text.set_placement((x, y), align=TextEntityAlignment.MIDDLE_CENTER)
    if dashes:
        extent = bbox.extents([text])
        text.translate(x - (extent.extmin.x + extent.extmax.x) / 2, y - (extent.extmin.y + extent.extmax.y) / 2, 0)
    return text


def _colored_code(msp: Any, value: str, x: float, y: float, layer: str, *, text_rgb: tuple[int, int, int]) -> Any:
    """仅给编号文字着色的 MTEXT；不写 SOLID、不设背景色或外框。"""
    mtext = msp.add_mtext(value, dxfattribs={"layer": layer, "style": "CN_TEXT", "char_height": NUMBER_TEXT_HEIGHT_MM})
    mtext.rgb = text_rgb
    mtext.set_location((x, y), attachment_point=ezdxf.enums.MTextEntityAlignment.MIDDLE_CENTER)
    return mtext


def _chinese_note(msp: Any, value: str, x: float, y: float, height: float, rgb: tuple[int, int, int], layer: str = "PANEL_TITLES") -> Any:
    mtext = msp.add_mtext(value, dxfattribs={"layer": layer, "style": "CN_TEXT", "char_height": height})
    mtext.rgb = rgb
    mtext.set_location((x, y), attachment_point=ezdxf.enums.MTextEntityAlignment.TOP_LEFT)
    return mtext


def _write_combined_dxf(destination: Path, *, original_parts: list[Any], layout: dict[str, Any], board: Polygon, usable: Polygon, calibration: dict[str, Any], texture_files: dict[str, str], slab_panel_file: str, mode: str = "centered") -> dict[str, Any]:
    offset_b, offset_c = 3500.0, 7000.0
    doc = ezdxf.new("R2018", setup=True)
    doc.units = ezdxf.units.MM
    doc.header["$INSUNITS"] = 4
    doc.header["$MEASUREMENT"] = 1
    if "CN_TEXT" not in doc.styles:
        doc.styles.add("CN_TEXT", font="simhei.ttf")
    for name, color in [("OUTER", 3), ("NUMBERS", 2), ("SLAB_OUTLINE", 3), ("SLAB_USABLE_INSET_5MM", 30), ("PLACEMENTS", 4), ("SAW_KERF_WIDTH_5MM", 1), ("SAW_PATH_CENTERLINE", 1), ("SAW_PATH_LABELS", 1), ("PATTERN_IMAGES", 7), ("PATTERN_OUTLINE", 4), ("PANEL_TITLES", 7)]:
        if name not in doc.layers:
            doc.layers.add(name, color=color)
    if "DASHED" not in doc.linetypes:
        doc.linetypes.add("DASHED", pattern=[12.0, 6.0, -6.0], description="Bridge saw path centerline")
    msp = doc.modelspace()

    # A：原位轮廓 + 编号，保持原始坐标。
    for part in original_parts:
        msp.add_lwpolyline(part.points, format="xy", close=True, dxfattribs={"layer": "OUTER", "color": 3})
        cx, cy = part.centroid
        _centered_text(msp, part.number, cx, cy, "NUMBERS", rgb=(255, 215, 88))

    # B：原位图右侧。把每块零件在大板上实际占用的纹理采样回原位方向，
    # 以原编号位置排列；每个 IMAGE 对应一张相对路径纹理。
    for part in original_parts:
        minx, miny, maxx, maxy = part.geometry.bounds
        reference = str((destination.parent / texture_files[part.number]).resolve())
        image_def = doc.add_image_def(filename=reference, size_in_pixel=(600, 600))
        try:
            msp.add_image(image_def, insert=(offset_b + minx, miny), size_in_units=(maxx - minx, maxy - miny), dxfattribs={"layer": "PATTERN_IMAGES"})
        except Exception as exc:
            raise RuntimeError(f"添加纹理图像失败 {part.number}: {exc}") from exc
        outline = msp.add_lwpolyline([(offset_b + x, y) for x, y in part.points], format="xy", close=True, dxfattribs={"layer": "PATTERN_OUTLINE", "color": 6})
        outline.rgb = EFFECT_OUTLINE_RGB
        cx, cy = part.centroid
        _colored_code(msp, part.number, offset_b + cx, cy, "NUMBERS", text_rgb=EFFECT_TEXT_RGB)

    # C：同一 DXF 的右侧显示真实大板扫描背景、内退5mm边界、15块零件和刀路。
    sx = calibration["horizontal"].get("mm_per_px", calibration["horizontal"]["tick_interval_mm"] / calibration["horizontal"]["tick_period_px"])
    sy = calibration["vertical"].get("mm_per_px", calibration["vertical"]["tick_interval_mm"] / calibration["vertical"]["tick_period_px"])
    ox, oy = calibration["horizontal"]["origin_px"], calibration["vertical"]["origin_px"]
    slab_reference = str((destination.parent / slab_panel_file).resolve())
    slab_image_def = doc.add_image_def(filename=slab_reference, size_in_pixel=(1919, 1280))
    image_x = (0 - ox) * sx
    image_y = (oy - 1280) * sy
    msp.add_image(slab_image_def, insert=(offset_c + image_x, image_y), size_in_units=(1919 * sx, 1280 * sy), dxfattribs={"layer": "PATTERN_IMAGES"})
    msp.add_lwpolyline([(offset_c + x, y) for x, y in board.exterior.coords[:-1]], close=True, dxfattribs={"layer": "SLAB_OUTLINE", "color": 3, "lineweight": 35})
    for ring in ([usable.exterior] if usable.geom_type == "Polygon" else [g.exterior for g in usable.geoms if g.geom_type == "Polygon"]):
        msp.add_lwpolyline([(offset_c + x, y) for x, y in list(ring.coords)[:-1]], close=True, dxfattribs={"layer": "SLAB_USABLE_INSET_5MM", "color": 30, "lineweight": 25})

    # 5mm 刀缝用红色填充带显示，中心线用红色虚线；十刀均为贯穿直线。
    for strip in layout["kerf_strips"]:
        points = [(offset_c + x, y) for x, y in list(strip.exterior.coords)[:-1]]
        hatch = msp.add_hatch(color=1, dxfattribs={"layer": "SAW_KERF_WIDTH_5MM", "color": 1})
        hatch.set_solid_fill(color=1)
        hatch.paths.add_polyline_path(points, is_closed=True)
    for path in layout["vertical_paths"]:
        x = offset_c + path["center_x_mm"]
        msp.add_lwpolyline([(x, path["y_start_mm"]), (x, path["y_end_mm"])], dxfattribs={"layer": "SAW_PATH_CENTERLINE", "color": 1, "linetype": "DASHED", "lineweight": 35})
        _centered_text(msp, path["id"], x, path["y_end_mm"] + 35, "SAW_PATH_LABELS", color=1, height=32, width=0.85, rgb=(255, 105, 92))
    for path in layout["horizontal_paths"]:
        y = path["center_y_mm"]
        msp.add_lwpolyline([(offset_c + path["x_start_mm"], y), (offset_c + path["x_end_mm"], y)], dxfattribs={"layer": "SAW_PATH_CENTERLINE", "color": 1, "linetype": "DASHED", "lineweight": 35})
        _centered_text(msp, path["id"], offset_c + path["x_end_mm"] + 45, y, "SAW_PATH_LABELS", color=1, height=32, width=0.85, rgb=(255, 105, 92))

    for placement in layout["placements"]:
        x, y, w, h = placement["x_mm"], placement["y_mm"], placement["width_mm"], placement["height_mm"]
        outline = msp.add_lwpolyline([(offset_c + x, y), (offset_c + x + w, y), (offset_c + x + w, y + h), (offset_c + x, y + h)], close=True, dxfattribs={"layer": "PLACEMENTS", "color": 4, "lineweight": 35})
        outline.rgb = PLAN_OUTLINE_RGB
        _colored_code(msp, placement["code"], offset_c + x + w / 2, y + h / 2, "NUMBERS", text_rgb=PLAN_TEXT_RGB)

    if mode == "economic":
        c_title, c_subtitle = "C  节约版大板排板与桥切规划图", "从可切割区左下角起排，各排按真实边缘独立错位。绿线：大板轮廓；橙线：内退5mm边界；红线：5mm刀路与刀缝；编号为深绿色"
    else:
        c_title, c_subtitle = "C  大板排板与桥切规划图", "绿线：大板轮廓；橙线：轮廓内退5mm可切割边界；红线：5mm刀路及刀缝；深青框为成品位置，深绿色文字为零件编号"
    for x, title, subtitle in [(0, "A  原位编号图", "保持原始坐标与尺寸，单位：毫米。绿色为石材轮廓，黄色为中心编号"), (offset_b, "B  大板取纹效果图（按原位排列）", "每个编号格均取自该零件在大板上实际规划的位置。深紫线为效果边界，深蓝色文字为效果图编号"), (offset_c, c_title, c_subtitle)]:
        _chinese_note(msp, title, x, 2605, 70, TITLE_RGB)
        _chinese_note(msp, subtitle, x, 2440, 36, SUBTITLE_RGB)
    doc.saveas(destination)
    return {"offset_original": [0, 0], "offset_textured_original": [offset_b, 0], "offset_slab_layout": [offset_c, 0]}


def _write_preview(destination: Path, *, original_parts: list[Any], layout: dict[str, Any], board: Polygon, usable: Polygon, textures: dict[str, Image.Image], slab_panel: Image.Image, offsets: dict[str, Any], mode: str = "centered") -> None:
    canvas_w, canvas_h = 3000, 850
    scale = 0.245
    base_y = 650
    ox = 55
    image = Image.new("RGB", (canvas_w, canvas_h), DARK)
    draw = ImageDraw.Draw(image)
    font_path = Path(r"C:\Windows\Fonts\msyh.ttc")
    title_font = ImageFont.truetype(str(font_path), 28) if font_path.exists() else ImageFont.load_default()
    small = ImageFont.truetype(str(font_path), 18) if font_path.exists() else ImageFont.load_default()
    label_font = ImageFont.truetype(str(font_path), 16) if font_path.exists() else ImageFont.load_default()

    def pt(xmm: float, ymm: float, offset_x_mm: float = 0.0) -> tuple[float, float]:
        return ox + (offset_x_mm + xmm) * scale, base_y - ymm * scale

    offset_b, offset_c = offsets["offset_textured_original"][0], offsets["offset_slab_layout"][0]
    draw.text(pt(0, 2660), "A  原位 DXF · 编号", font=title_font, fill=(235, 238, 230))
    draw.text(pt(offset_b, 2660), "B  大板取纹 · 按原位排列", font=title_font, fill=(235, 238, 230))
    draw.text(pt(offset_c - 70, 2660), "C  节约版排板 · 左下起排/逐排错位 · 刀路 5 mm" if mode == "economic" else "C  大板排板 · 桥切刀路 5 mm", font=title_font, fill=(235, 238, 230))
    for part in original_parts:
        pts = [pt(x, y) for x, y in part.points]
        draw.line(pts + [pts[0]], fill=GREEN, width=2)
        cx, cy = part.centroid
        label = part.number
        bb = draw.textbbox((0, 0), label, font=label_font)
        draw.text((pt(cx, cy)[0] - (bb[2] - bb[0]) / 2, pt(cx, cy)[1] - (bb[3] - bb[1]) / 2 - 2), label, font=label_font, fill=YELLOW)
        minx, miny, maxx, maxy = part.geometry.bounds
        x0, y1 = pt(offset_b + minx, miny)
        thumb = textures[part.number].resize((round(600 * scale), round(600 * scale)), Image.Resampling.LANCZOS)
        image.paste(thumb.convert("RGB"), (round(x0), round(y1 - thumb.height)))
        p2 = [pt(offset_b + x, y) for x, y in part.points]
        draw.line(p2 + [p2[0]], fill=EFFECT_OUTLINE_RGB, width=3)
        c2 = pt(offset_b + cx, cy)
        draw.text((c2[0] - (bb[2] - bb[0]) / 2, c2[1] - (bb[3] - bb[1]) / 2 - 2), label, font=label_font, fill=EFFECT_TEXT_RGB)

    # C 面板底图：与原标尺坐标一致的整张扫描图，但背景/标尺已清理。
    left, top = pt(offset_c + offsets["slab_image_left_mm"], offsets["slab_image_top_mm"])
    # 扫描底图是像素密度约 0.526 px/mm，不能把源像素数直接当毫米。预览需
    # 按已标定的物理尺寸缩放，才能与轮廓、零件和刀路落在同一坐标比例。
    slab_thumb = slab_panel.resize((round(offsets["slab_image_width_mm"] * scale), round(offsets["slab_image_height_mm"] * scale)), Image.Resampling.LANCZOS).convert("RGB")
    image.paste(slab_thumb, (round(left), round(top)))
    draw = ImageDraw.Draw(image)
    for geom, color in [(board, GREEN), (usable, AMBER)]:
        rings = [geom.exterior] if geom.geom_type == "Polygon" else [g.exterior for g in geom.geoms if g.geom_type == "Polygon"]
        for ring in rings:
            ps = [pt(offset_c + x, y) for x, y in list(ring.coords)[:-1]]
            draw.line(ps + [ps[0]], fill=color, width=2)
    for strip in layout["kerf_strips"]:
        ps = [pt(offset_c + x, y) for x, y in list(strip.exterior.coords)[:-1]]
        draw.polygon(ps, fill=RED)
    # 预览缩小后 5 mm 只有约 1.2 像素，额外描出红色中心线便于肉眼核对；
    # DXF 中仍使用真实 5 mm 宽填充带和 1:1 毫米坐标。
    for path in layout["vertical_paths"]:
        draw.line([pt(offset_c + path["center_x_mm"], path["y_start_mm"]), pt(offset_c + path["center_x_mm"], path["y_end_mm"])], fill=RED, width=4)
    for path in layout["horizontal_paths"]:
        draw.line([pt(offset_c + path["x_start_mm"], path["center_y_mm"]), pt(offset_c + path["x_end_mm"], path["center_y_mm"])], fill=RED, width=4)
    for p in layout["placements"]:
        x, y, w, h = p["x_mm"], p["y_mm"], p["width_mm"], p["height_mm"]
        ps = [pt(offset_c + x, y), pt(offset_c + x + w, y), pt(offset_c + x + w, y + h), pt(offset_c + x, y + h)]
        draw.line(ps + [ps[0]], fill=PLAN_OUTLINE_RGB, width=3)
        c = pt(offset_c + x + w / 2, y + h / 2)
        bb = draw.textbbox((0, 0), p["code"], font=label_font)
        draw.text((c[0] - (bb[2] - bb[0]) / 2, c[1] - (bb[3] - bb[1]) / 2 - 2), p["code"], font=label_font, fill=PLAN_TEXT_RGB)
    image.save(destination, optimize=True)


def validate_bridge_avoidance(layout: dict[str, Any], cleanup_manifest: dict[str, Any], *, clearance_mm: float = 5.0) -> dict[str, Any]:
    """桥切前独立核对：零件及 5 mm 刀缝不得碰到已确认人工瑕疵的避让缓冲区。"""
    zones = [Polygon(zone["outline_mm"]) for zone in cleanup_manifest.get("avoidance_zones", [])]
    if any(not zone.is_valid or zone.is_empty for zone in zones):
        raise ValueError("扫描清理清单包含无效的瑕疵避让多边形")
    blocked = [zone.buffer(clearance_mm) for zone in zones]
    kerf_mm = float(layout["kerf_mm"])
    conflicts: list[str] = []
    for placement in layout["placements"]:
        x, y, width, height = (float(placement[key]) for key in ("x_mm", "y_mm", "width_mm", "height_mm"))
        cut_halo = box(x, y, x + width, y + height).buffer(kerf_mm / 2.0)
        for zone, area in zip(zones, blocked):
            if cut_halo.intersects(area) and cut_halo.intersection(area).area > 1e-6:
                conflicts.append(placement["code"])
                break
    if conflicts:
        raise ValueError("排板与已确认的人工瑕疵避让区冲突：" + "、".join(conflicts) + f"；需保持 {clearance_mm:g} mm 避让间距，不放宽限制")
    return {"passed": True, "confirmed_defect_zones": len(zones), "clearance_mm": clearance_mm, "checked_parts": len(layout["placements"])}


def generate_bridge_delivery(*, numbered_dxf: str | Path, scan_image: str | Path, cleanup_manifest: str | Path, output_dir: str | Path, mode: str = "centered", measurement_json: str | Path | None = None) -> dict[str, Any]:
    if mode not in {"centered", "economic"}:
        raise ValueError("mode 只能是 centered 或 economic")
    numbered_dxf, scan_image, output_dir, cleanup_path = Path(numbered_dxf), Path(scan_image), Path(output_dir), Path(cleanup_manifest)
    output_dir.mkdir(parents=True, exist_ok=True)
    texture_root = output_dir / "textures"
    texture_root.mkdir(exist_ok=True)
    cleanup = json.loads(cleanup_path.read_text(encoding="utf-8"))
    record = cleanup.get("record", {})
    if record.get("status") != "confirmed" or record.get("lab_review", {}).get("status") != "confirmed" or record.get("lab_review", {}).get("overlay_visible") is not False:
        raise ValueError("排板前必须完成扫描资料清理，并由人工确认 Lab 底色与整板资料")
    if record.get("color_difference_judgment", {}).get("status") != "not_color_difference":
        raise ValueError("排板前必须由人工判定单板不算色差板；被判为色差板或尚未判定的大板不进入常规桥切排板")
    if hashlib.sha256(scan_image.read_bytes()).hexdigest() != record.get("original_sha256"):
        raise ValueError("待排板扫描图不是清理档案中经人工确认的原始扫描，拒绝排板")
    calibration = record["calibration"]
    board = Polygon(record["outline_mm"])
    usable = inset_usable_region(board)
    if usable.geom_type != "Polygon":
        raise ValueError("可切割区域不是单一连续多边形")
    original_doc = ezdxf.readfile(numbered_dxf)
    parts, _ = extract_parts(original_doc)
    original_parts = assign_numbers(parts, "Calacatta-01")
    layout = build_economic_layout(board, original_parts, kerf_mm=5.0, cols=5, rows=3) if mode == "economic" else build_bridge_layout(board, original_parts, kerf_mm=5.0, cols=5, rows=3)
    avoidance_result = validate_bridge_avoidance(layout, cleanup, clearance_mm=CONTOUR_INSET_MM)
    # DXF 的 IMAGE 是外部参照。CAD 会按路径缓存位图，因此不能让不同方案、
    # 不同纹理内容复用 Calacatta-01.png 这样的固定名称。方案指纹绑定本次
    # 扫描摘要、标定、模式以及每块零件的大板位置；路径变化也会迫使 CAD 重读。
    plan_fingerprint = hashlib.sha256(json.dumps({"scan_sha256": hashlib.sha256(scan_image.read_bytes()).hexdigest(), "cleanup_id": record.get("id"), "avoidance_zones": cleanup.get("avoidance_zones", []), "mode": mode, "calibration": calibration, "placements": [{k: p[k] for k in ("code", "x_mm", "y_mm", "width_mm", "height_mm", "rotation_deg")} for p in layout["placements"]]}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:12]
    texture_bundle = f"textures/plan-{plan_fingerprint}"
    texture_dir = output_dir / texture_bundle
    texture_dir.mkdir(parents=True, exist_ok=True)
    comparison_summary: dict[str, Any] | None = None
    if mode == "economic":
        centered_baseline = build_bridge_layout(board, original_parts, kerf_mm=5.0, cols=5, rows=3)
        centered_area = centered_baseline["metrics"]["largest_reusable_rectangle_approx_m2"]
        economic_area = layout["metrics"]["largest_reusable_rectangle_approx_m2"]
        comparison_summary = {"centered": {"largest_reusable_rectangle_approx_m2": centered_area, "rectangle_mm": centered_baseline["metrics"]["largest_reusable_rectangle_mm"], "cut_count": centered_baseline["validation"]["straight_through_cuts"]}, "economic": {"largest_reusable_rectangle_approx_m2": economic_area, "rectangle_mm": layout["metrics"]["largest_reusable_rectangle_mm"], "cut_count": layout["validation"]["straight_through_cuts"]}, "largest_rectangle_improvement_percent": round((economic_area / centered_area - 1) * 100, 2) if centered_area else None}

    scan_rgb = np.asarray(Image.open(scan_image).convert("RGB"))
    textures: dict[str, Image.Image] = {}
    texture_files: dict[str, str] = {}
    sample_regions: dict[str, Any] = {}
    for placement in layout["placements"]:
        texture, region = sample_texture_for_original(scan_rgb, calibration, x_mm=placement["x_mm"], y_mm=placement["y_mm"], width_mm=placement["width_mm"], height_mm=placement["height_mm"], rotation_deg=placement["rotation_deg"])
        code = placement["code"]
        textures[code] = texture
        texture.save(texture_dir / f"{code}.png", optimize=True)
        texture_files[code] = f"{texture_bundle}/{code}.png"
        sample_regions[code] = region

    # 只用已确认清理档案中的无叠色 RGBA 底图；Lab 和人工色笔留在独立图层。
    cleaned_path = cleanup_path.parent / record["layers"]["final_effect_base"]
    cleaned = Image.open(cleaned_path).convert("RGBA")
    slab_panel = Image.new("RGB", cleaned.size, DARK)
    slab_panel.paste(cleaned, mask=cleaned.getchannel("A"))
    slab_panel_file = f"{texture_bundle}/slab_189_cleaned.png"
    slab_panel.save(output_dir / slab_panel_file, optimize=True)

    stem = "鱼肚白_189_桥切排板_节约版" if mode == "economic" else "鱼肚白_189_桥切排板"
    dxf_path = output_dir / f"{stem}_原位与排板.dxf"
    preview_path = output_dir / f"{stem}_总览.png"
    offsets = _write_combined_dxf(dxf_path, original_parts=original_parts, layout=layout, board=board, usable=usable, calibration=calibration, texture_files=texture_files, slab_panel_file=slab_panel_file, mode=mode)
    sx = calibration["horizontal"].get("mm_per_px", calibration["horizontal"]["tick_interval_mm"] / calibration["horizontal"]["tick_period_px"])
    sy = calibration["vertical"].get("mm_per_px", calibration["vertical"]["tick_interval_mm"] / calibration["vertical"]["tick_period_px"])
    ox, oy = calibration["horizontal"]["origin_px"], calibration["vertical"]["origin_px"]
    preview_offsets = {**offsets, "slab_image_left_mm": -ox * sx, "slab_image_top_mm": oy * sy, "slab_image_width_mm": 1919 * sx, "slab_image_height_mm": 1280 * sy}
    _write_preview(preview_path, original_parts=original_parts, layout=layout, board=board, usable=usable, textures=textures, slab_panel=slab_panel, offsets=preview_offsets, mode=mode)

    placement_by_code = {p["code"]: p for p in layout["placements"]}
    mapping_path = output_dir / f"{stem}_排板映射.csv"
    with mapping_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["编号", "大板", "左下X_mm", "左下Y_mm", "宽_mm", "高_mm", "旋转_deg", "纹理采样xmin_px", "纹理采样ymin_px", "纹理采样xmax_px", "纹理采样ymax_px", "纹理文件"])
        for code in sorted(texture_files):
            p, region = placement_by_code[code], sample_regions[code]
            writer.writerow([code, "189 · 鱼肚白", p["x_mm"], p["y_mm"], p["width_mm"], p["height_mm"], p["rotation_deg"], f"{region['x_min_px']:.3f}", f"{region['y_min_px']:.3f}", f"{region['x_max_px']:.3f}", f"{region['y_max_px']:.3f}", texture_files[code]])

    cuts_path = output_dir / f"{stem}_桥切刀路.csv"
    all_paths = layout["vertical_paths"] + layout["horizontal_paths"]
    with cuts_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["顺序", "刀路号", "方向", "中心坐标_mm", "起点_mm", "终点_mm", "刀宽_mm", "路径长度_mm"])
        for index, path in enumerate(all_paths, start=1):
            if path["axis"] == "vertical":
                writer.writerow([index, path["id"], "竖向 X", path["center_x_mm"], path["y_start_mm"], path["y_end_mm"], layout["kerf_mm"], path["length_mm"]])
            else:
                writer.writerow([index, path["id"], "横向 Y", path["center_y_mm"], path["x_start_mm"], path["x_end_mm"], layout["kerf_mm"], path["length_mm"]])

    # 回读检查 DXF 中实际实体、图像、文字、轮廓及刀路数量。
    check_doc = ezdxf.readfile(dxf_path)
    check_msp = check_doc.modelspace()
    counts = {kind: len(check_msp.query(kind)) for kind in ["LWPOLYLINE", "TEXT", "MTEXT", "IMAGE", "HATCH", "SOLID"]}
    if counts["IMAGE"] != len(original_parts) + 1 or len(check_msp.query("LWPOLYLINE[layer=='PLACEMENTS']")) != len(original_parts) or len(check_msp.query("LWPOLYLINE[layer=='SAW_PATH_CENTERLINE']")) != len(all_paths):
        raise ValueError(f"组合 DXF 回读数量不一致：{counts}")

    if mode == "economic":
        grid_summary = {"cols": layout["grid"]["cols"], "rows": layout["grid"]["rows"], "pitch_mm": layout["grid"]["pitch_mm"], "mode": layout["grid"]["mode"], "row_anchors": layout["grid"]["row_anchors"]}
    else:
        grid_summary = {"cols": layout["grid"]["cols"], "rows": layout["grid"]["rows"], "pitch_mm": layout["grid"]["pitch_mm"], "min_clearance_to_usable_boundary_mm": layout["grid"]["min_clearance_mm"]}
    manifest = {
        "source": {"numbered_dxf": str(numbered_dxf), "scan": str(scan_image), "scan_cleanup_manifest": str(cleanup_path), "scan_cleanup_id": record.get("id"), **(({"measurement": str(measurement_json)}) if measurement_json is not None else {})},
        "rule": {"contour_inset_mm": CONTOUR_INSET_MM, "kerf_mm": layout["kerf_mm"], "allowed_rotations_deg": [0, 90, 180, 270], "machine": "bridge saw", "straight_through_cuts_only": True, "layout_mode": mode, "scan_cleanup_required": True, "lab_overlay_baked": False, "confirmed_defects_must_be_avoided": True},
        "scan_cleanup": {"id": record.get("id"), "confirmed_by": record.get("confirmed_by"), "confirmed_at": record.get("confirmed_at"), "lab_reviewed_by": record.get("lab_review", {}).get("reviewed_by"), "lab_reviewed_at": record.get("lab_review", {}).get("reviewed_at"), "base_shade": record.get("base_shade"), "color_difference_judgment": record.get("color_difference_judgment"), "original_resolution_px": [record.get("width_px"), record.get("height_px")], "final_display_layer": record["layers"]["final_effect_base"], "avoidance": avoidance_result},
        "layout": {"slab": "189 · 鱼肚白", "grid": grid_summary, "placements": [{k: v for k, v in p.items() if k != "polygon"} for p in layout["placements"]], "vertical_paths": layout["vertical_paths"], "horizontal_paths": layout["horizontal_paths"], "metrics": layout["metrics"], "validation": layout["validation"]},
        "dxf": {"path": str(dxf_path), "sha256": hashlib.sha256(dxf_path.read_bytes()).hexdigest(), "entity_counts": counts, "panels": {"A_original": offsets["offset_original"], "B_textured_original": offsets["offset_textured_original"], "C_slab_layout": offsets["offset_slab_layout"]}, "plan_fingerprint": plan_fingerprint, "texture_bundle": texture_bundle, "image_paths_mode": "absolute_workspace_paths", "absolute_images": [str((output_dir / path).resolve()) for path in [slab_panel_file, *texture_files.values()]], "texture_sha256": {code: hashlib.sha256((output_dir / relative).read_bytes()).hexdigest() for code, relative in texture_files.items()}, "note": "DXF 的 IMAGE 使用方案哈希目录内 PNG 的绝对路径，确保当前工作区直接打开即可显示照片；请保留成果目录。ZIP 同时保存这些图片。"},
        "outputs": {"dxf": str(dxf_path), "preview": str(preview_path), "mapping_csv": str(mapping_path), "cutting_csv": str(cuts_path), "manifest": str(output_dir / f"{stem}_成果说明.json")},
    }
    if comparison_summary is not None:
        manifest["comparison_to_centered"] = comparison_summary
    manifest_path = output_dir / f"{stem}_成果说明.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    archive_path = output_dir / f"{stem}_完整成果.zip"
    with ZipFile(archive_path, "w", ZIP_DEFLATED) as archive:
        for file in sorted(output_dir.rglob("*")):
            if file.is_file() and file.resolve() != archive_path.resolve():
                archive.write(file, file.relative_to(output_dir))
    return manifest


