"""大板扫描图的标尺标定、轮廓提取与面积测量。

本模块针对带 L 形实物标尺的俯视扫描：底部为水平厘米标尺，左侧竖向厘米
标尺以底部扫描零点向上递增；两条标尺每 20 mm 一个刻度线。轮廓来自黑色
背景上经阈值分割后的最大板面区域，并用栅格边界追踪和折线简化恢复板边。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from shapely.geometry import Polygon
from shapely.geometry.base import BaseGeometry


CONTOUR_INSET_MM = 5.0
RULE_CONTOUR_INSET = "cut.contour-inset-5mm"


def inset_usable_region(board_mm: Polygon, inset_mm: float = CONTOUR_INSET_MM) -> BaseGeometry:
    """返回轮廓向内偏移后的可切割区域；偏移在毫米坐标中计算。

    直边使用斜接角，避免圆角把本应保留的直角区域额外削掉。若极窄的边部
    凹口在退让后断开，返回的 GeometryCollection/MultiPolygon 各有效部分都
    保留，面积以它们的并集计算。
    """
    if inset_mm <= 0:
        return board_mm
    return board_mm.buffer(-float(inset_mm), join_style=2, mitre_limit=5.0)


def _polygon_parts(geometry: BaseGeometry) -> list[Polygon]:
    if geometry.is_empty:
        return []
    if geometry.geom_type == "Polygon":
        return [geometry]
    if geometry.geom_type in {"MultiPolygon", "GeometryCollection"}:
        parts: list[Polygon] = []
        for item in geometry.geoms:
            parts.extend(_polygon_parts(item))
        return parts
    return []


@dataclass(frozen=True)
class RulerAxis:
    origin_px: float
    tick_period_px: float
    tick_interval_mm: float
    ticks_used: int
    rms_px: float
    max_residual_px: float

    @property
    def mm_per_px(self) -> float:
        return self.tick_interval_mm / self.tick_period_px


@dataclass(frozen=True)
class ScanCalibration:
    horizontal: RulerAxis
    vertical: RulerAxis
    mode: str = "fitted"


def _axis(intercept: float, period: float, residuals: np.ndarray, *, count: int) -> RulerAxis:
    return RulerAxis(origin_px=float(intercept), tick_period_px=float(period), tick_interval_mm=20.0, ticks_used=count, rms_px=float(np.sqrt(np.mean(residuals ** 2))), max_residual_px=float(np.max(np.abs(residuals))))


def calibrate_rulers(gray: np.ndarray) -> ScanCalibration:
    """从两条实物标尺的刻度线拟合像素—毫米映射。

    使用刻度暗线在裁切区域内多行/列的稳健统计，而不是读标签数字。拟合后
    剔除被污渍或文字明显干扰的刻度，再报告剩余刻度的 RMS 与最大残差。
    """
    h, w = gray.shape
    if (w, h) != (1919, 1280):
        raise ValueError("当前标尺适配器针对 1919×1280 的 L 形厘米/英寸标尺扫描")

    # 底部 CM 刻度：取紧邻基线的 5 行。这里没有数字覆盖，各刻度均可读。
    darkness_rows = 255.0 - gray[1255:1260, :].astype(float)
    d = darkness_rows.mean(axis=0)
    horizontal: list[tuple[int, float]] = []
    for k in range(179):
        predicted = 36.5 + 10.518 * k
        c = int(round(predicted))
        xm = c - 2 + int(np.argmax(d[c - 2:c + 3]))
        peak = float(d[xm])
        if peak < 45:
            continue
        background = min(float(d[xm - 2]), float(d[xm + 2]))
        cols = [x for x in range(xm - 1, xm + 2) if d[x] >= 0.40 * peak]
        weights = np.asarray([max(float(d[x]) - background, 0.0) for x in cols])
        if weights.sum() > 0:
            horizontal.append((k, float((np.asarray(cols) * weights).sum() / weights.sum())))

    def fit(values: list[tuple[int, float]], threshold: float) -> tuple[np.ndarray, np.ndarray]:
        k = np.asarray([v[0] for v in values], dtype=float)
        y = np.asarray([v[1] for v in values], dtype=float)
        design = np.column_stack([np.ones(len(k)), k])
        coef = np.linalg.lstsq(design, y, rcond=None)[0]
        residual = y - design @ coef
        keep = np.abs(residual - np.median(residual)) <= threshold
        coef = np.linalg.lstsq(design[keep], y[keep], rcond=None)[0]
        return coef, y[keep] - design[keep] @ coef

    if len(horizontal) < 3:
        raise ValueError("图中没有检测到足够的底部实物刻度，不能自动拟合标尺")
    hcoef, hres = fit(horizontal, 0.75)

    # 左侧 CM 刻度位于纵向主脊右侧。中位数可抑制纸张污渍；数字覆盖形成的
    # 宽暗块通过“连续暗行不超过 3 行”剔除。竖向零点为 k=117 的底部刻度。
    m = np.median(255.0 - gray[:, 20:30].astype(float), axis=1)
    vertical: list[tuple[int, float]] = []
    for k in range(117):
        predicted = 10.7 + 10.524 * k
        c = int(round(predicted))
        ym = c - 2 + int(np.argmax(m[c - 2:c + 3]))
        peak = float(m[ym])
        if peak < 35:
            continue
        left = ym
        right = ym
        while left > 0 and m[left - 1] >= 0.35 * peak:
            left -= 1
        while right + 1 < len(m) and m[right + 1] >= 0.35 * peak:
            right += 1
        if right - left + 1 > 3:
            continue
        background = min(float(m[max(0, left - 1)]), float(m[min(len(m) - 1, right + 1)]))
        rows = np.arange(left, right + 1)
        weights = np.maximum(m[left:right + 1] - background, 0.0)
        if weights.sum() > 0:
            vertical.append((k, float((rows * weights).sum() / weights.sum())))

    if len(vertical) < 3:
        raise ValueError("图中没有检测到足够的左侧实物刻度，不能自动拟合标尺")
    vcoef, vres = fit(vertical, 0.65)
    horizontal_axis = _axis(hcoef[0], hcoef[1], hres, count=len(hres))
    # 拟合索引 k 自上而下递增；k=117 是 y 轴 0 mm。
    zero_y = float(vcoef[0] + 117 * vcoef[1])
    vertical_axis = _axis(zero_y, vcoef[1], vres, count=len(vres))
    return ScanCalibration(horizontal_axis, vertical_axis)


def manual_calibration(*, pixels_per_tick: float = 10.5144, origin_x_px: float = 36.69881994, origin_y_px: float = 1241.6519432, tick_interval_mm: float = 20.0, mode: str = "fixed_user_scale") -> ScanCalibration:
    """使用人工指定的像素/刻度规则，保留为独立、可审计的模式。

    72 dpi 是 Photoshop 对没有物理密度元数据的图片采用的默认值。本函数只
    接受图中刻度的人工换算，不把 72 dpi 当作扫描标定；调用方必须明确选择
    `pixels_per_tick` 与两个像素零点。
    """
    if pixels_per_tick <= 0:
        raise ValueError("pixels_per_tick 必须大于零")
    axis = lambda origin: RulerAxis(origin_px=float(origin), tick_period_px=float(pixels_per_tick), tick_interval_mm=float(tick_interval_mm), ticks_used=0, rms_px=0.0, max_residual_px=0.0)
    return ScanCalibration(axis(origin_x_px), axis(origin_y_px), mode=mode)


def _flood_scanline(mask: np.ndarray, seeds: list[tuple[int, int]]) -> np.ndarray:
    h, w = mask.shape
    seen = np.zeros((h, w), dtype=np.uint8)
    stack = list(seeds)
    while stack:
        y, x = stack.pop()
        if y < 0 or y >= h or x < 0 or x >= w or seen[y, x] or not mask[y, x]:
            continue
        left = x
        while left > 0 and mask[y, left - 1] and not seen[y, left - 1]:
            left -= 1
        right = x
        while right + 1 < w and mask[y, right + 1] and not seen[y, right + 1]:
            right += 1
        seen[y, left:right + 1] = 1
        for yy in (y - 1, y + 1):
            if yy < 0 or yy >= h:
                continue
            xx = left
            while xx <= right:
                if not mask[yy, xx] or seen[yy, xx]:
                    xx += 1
                    continue
                run_start = xx
                # 登记邻行中与父行重叠范围内的每一个连续亮段。只登记第一段
                # 会漏掉同一行里的其他凸峰，顶部波浪边正是由多个亮段组成。
                while xx <= right and mask[yy, xx] and not seen[yy, xx]:
                    xx += 1
                stack.append((yy, run_start))
    return seen.astype(bool)


def _board_mask(gray: np.ndarray, threshold: float, roi: tuple[int, int, int, int], seed: tuple[int, int] | None = None) -> np.ndarray:
    x0, y0, x1, y1 = roi
    bright = gray[y0:y1, x0:x1] > threshold
    h, w = bright.shape
    # 只保留与石材内部种子连通的亮区，排除 JPEG 杂点；随后填平板内纹线
    # 形成的暗孔，但保留与外部黑背景连通的真实凹边。
    if seed is None:
        # 通用俯视扫描：在黑底中寻找板面内部的亮点。默认取靠近画面中心、
        # 灰度较高的采样点，适用于大板居中、四周为黑色背景的输入。
        candidates: list[tuple[float, int, int]] = []
        for fy in (0.35, 0.5, 0.65):
            for fx in (0.35, 0.5, 0.65):
                sx, sy = int(w * fx), int(h * fy)
                if bright[sy, sx]:
                    candidates.append((float(bright[max(0, sy - 2):sy + 3, max(0, sx - 2):sx + 3].mean()), sx, sy))
        if not candidates:
            raise ValueError("灰度阈值过高或大板不在画面中部，未找到可用的板面种子点")
        _, sx, sy = max(candidates)
        seed_xy = (sy, sx)
    else:
        seed_xy = (int(seed[1]) - y0, int(seed[0]) - x0)
    if not (0 <= seed_xy[0] < h and 0 <= seed_xy[1] < w):
        raise ValueError("板面种子点超出扫描图范围")
    component = _flood_scanline(bright, [seed_xy])
    inverse = ~component
    seeds = [(0, x) for x in range(w)] + [(h - 1, x) for x in range(w)] + [(y, 0) for y in range(h)] + [(y, w - 1) for y in range(h)]
    exterior = _flood_scanline(inverse, seeds)
    return ~exterior


def _boundary_ring(mask: np.ndarray) -> np.ndarray:
    """沿前景像素方块外边界追踪闭合环，返回像素中心坐标系。"""
    h, w = mask.shape
    edges: dict[tuple[int, int], list[tuple[int, int]]] = {}

    def add(a: tuple[int, int], b: tuple[int, int]) -> None:
        edges.setdefault(a, []).append(b)

    above = np.vstack([np.zeros((1, w), dtype=bool), mask[:-1]])
    below = np.vstack([mask[1:], np.zeros((1, w), dtype=bool)])
    left = np.hstack([np.zeros((h, 1), dtype=bool), mask[:, :-1]])
    right = np.hstack([mask[:, 1:], np.zeros((h, 1), dtype=bool)])
    for y, x in np.argwhere(mask & ~above):
        add((int(x), int(y)), (int(x) + 1, int(y)))
    for y, x in np.argwhere(mask & ~right):
        add((int(x) + 1, int(y)), (int(x) + 1, int(y) + 1))
    for y, x in np.argwhere(mask & ~below):
        add((int(x) + 1, int(y) + 1), (int(x), int(y) + 1))
    for y, x in np.argwhere(mask & ~left):
        add((int(x), int(y) + 1), (int(x), int(y)))
    rings: list[list[tuple[int, int]]] = []
    remaining = {k: list(v) for k, v in edges.items()}
    preferences = {(1, 0): [(0, 1), (1, 0), (0, -1), (-1, 0)], (0, 1): [(-1, 0), (0, 1), (1, 0), (0, -1)], (-1, 0): [(0, -1), (-1, 0), (0, 1), (1, 0)], (0, -1): [(1, 0), (0, -1), (-1, 0), (0, 1)]}
    while remaining:
        start = min(remaining)
        ring = [start]
        current = start
        direction = (0, 0)
        while True:
            options = remaining.get(current, [])
            if not options:
                break
            if len(options) == 1:
                nxt = options.pop()
            else:
                order = preferences[direction]
                nxt = next(n for n in sorted(options, key=lambda p: order.index((p[0] - current[0], p[1] - current[1]))))
                options.remove(nxt)
            if not options:
                remaining.pop(current, None)
            direction = (nxt[0] - current[0], nxt[1] - current[1])
            current = nxt
            if current == start:
                break
            ring.append(current)
        rings.append(ring)
    ring_array = max(rings, key=len)
    # 前景像素方块以原像素中心为中心，因此边界坐标整体回退半个像素。
    return np.asarray(ring_array, dtype=float) - 0.5


def _rdp_open(points: np.ndarray, epsilon: float) -> np.ndarray:
    if len(points) <= 2:
        return points
    a, b = points[0], points[-1]
    ab = b - a
    denom = float(ab @ ab)
    if denom == 0:
        distance = np.linalg.norm(points - a, axis=1)
    else:
        t = np.clip(((points - a) @ ab) / denom, 0, 1)
        projected = a + t[:, None] * ab
        distance = np.linalg.norm(points - projected, axis=1)
    index = int(np.argmax(distance))
    if distance[index] > epsilon:
        left = _rdp_open(points[:index + 1], epsilon)
        right = _rdp_open(points[index:], epsilon)
        return np.vstack([left[:-1], right])
    return np.vstack([a, b])


def simplify_closed_ring(points: np.ndarray, epsilon_px: float) -> np.ndarray:
    start = int(np.argmin(points[:, 0] + points[:, 1]))
    rolled = np.roll(points, -start, axis=0)
    opposite = int(np.argmax(np.linalg.norm(rolled - rolled[0], axis=1)))
    first = _rdp_open(rolled[:opposite + 1], epsilon_px)
    second = _rdp_open(np.vstack([rolled[opposite:], rolled[0]]), epsilon_px)
    return np.vstack([first[:-1], second[:-1]])


def _pixel_vertices_to_mm(points: np.ndarray, calibration: ScanCalibration) -> np.ndarray:
    x = (points[:, 0] - calibration.horizontal.origin_px) * calibration.horizontal.mm_per_px
    y = (calibration.vertical.origin_px - points[:, 1]) * calibration.vertical.mm_per_px
    return np.column_stack([x, y])


def _measure_variant(gray: np.ndarray, calibration: ScanCalibration, threshold: float, epsilon: float, *, roi: tuple[int, int, int, int] | None = None, seed: tuple[int, int] | None = None) -> dict[str, Any]:
    image_h, image_w = gray.shape
    if roi is None:
        if (image_w, image_h) == (1919, 1280):
            # 189 号实物扫描的 L 形标尺占底边和左边，保持已验证的排除范围。
            roi, seed = (37, 0, 1919, 1242), (950, 700)
        else:
            roi = (1, 1, image_w - 1, image_h - 1)
    px0, py0, px1, py1 = roi
    if not (0 <= px0 < px1 <= image_w and 0 <= py0 < py1 <= image_h):
        raise ValueError("扫描轮廓识别 ROI 超出图片范围")
    filled = _board_mask(gray, threshold, roi, seed)
    raw_pixels = _boundary_ring(filled)
    raw_pixels[:, 0] += px0
    raw_pixels[:, 1] += py0
    simplified_pixels = simplify_closed_ring(raw_pixels, epsilon)
    raw_mm = _pixel_vertices_to_mm(raw_pixels, calibration)
    simplified_mm = _pixel_vertices_to_mm(simplified_pixels, calibration)
    raw_poly = Polygon(raw_mm)
    simplified_poly = Polygon(simplified_mm)
    if not raw_poly.is_valid or not simplified_poly.is_valid or simplified_poly.area <= 0:
        raise ValueError("提取的轮廓不是有效简单多边形")
    min_x, min_y, max_x, max_y = simplified_poly.bounds
    usable_geometry = inset_usable_region(simplified_poly)
    usable_parts = sorted(_polygon_parts(usable_geometry), key=lambda p: p.area, reverse=True)
    usable_area = sum(part.area for part in usable_parts)
    usable_bounds = usable_geometry.bounds if usable_parts else (0.0, 0.0, 0.0, 0.0)
    usable_mm_rings = [np.asarray(part.exterior.coords[:-1], dtype=float) for part in usable_parts]
    usable_pixel_rings = []
    for ring_mm in usable_mm_rings:
        px = ring_mm[:, 0] / calibration.horizontal.mm_per_px + calibration.horizontal.origin_px
        py = calibration.vertical.origin_px - ring_mm[:, 1] / calibration.vertical.mm_per_px
        usable_pixel_rings.append(np.column_stack([px, py]))
    return {
        "threshold": threshold,
        "simplify_tolerance_px": epsilon,
        "filled": filled,
        "raw_pixels": raw_pixels,
        "pixels": simplified_pixels,
        "mm": simplified_mm,
        "width_mm": max_x - min_x,
        "height_mm": max_y - min_y,
        "area_mm2": simplified_poly.area,
        "raw_area_mm2": raw_poly.area,
        "bounds_mm": (min_x, min_y, max_x, max_y),
        "polygon_mm": simplified_poly,
        "usable_area_mm2": usable_area,
        "usable_bounds_mm": usable_bounds,
        "usable_mm_rings": usable_mm_rings,
        "usable_pixel_rings": usable_pixel_rings,
        "usable_parts": len(usable_parts),
    }


def manual_scale_calibration(*, mm_per_px_x: float, mm_per_px_y: float, origin_x_px: float, origin_y_px: float) -> ScanCalibration:
    """采用用户提供的像素当量，适合没有随图实物标尺的已知尺寸扫描。"""
    if mm_per_px_x <= 0 or mm_per_px_y <= 0:
        raise ValueError("每像素毫米数必须大于零")
    axis = lambda origin, mm_per_px: RulerAxis(origin_px=float(origin), tick_period_px=1.0 / float(mm_per_px), tick_interval_mm=1.0, ticks_used=0, rms_px=0.0, max_residual_px=0.0)
    return ScanCalibration(axis(origin_x_px, mm_per_px_x), axis(origin_y_px, mm_per_px_y), mode="manual_pixel_scale")


def _annotation_font(px: int) -> ImageFont.ImageFont:
    font_path = Path(r"C:\Windows\Fonts\msyh.ttc")
    return ImageFont.truetype(str(font_path), px) if font_path.exists() else ImageFont.load_default()


def _wrap_annotation_text(text: str, draw: ImageDraw.ImageDraw, font: ImageFont.ImageFont, max_width: int) -> list[str]:
    rows: list[str] = []
    for paragraph in text.replace("　", " ").split("\n"):
        current = ""
        for token in paragraph.split():
            candidate = (current + " " + token).strip()
            if draw.textlength(candidate, font=font) <= max_width:
                current = candidate
                continue
            if current:
                rows.append(current.rstrip())
                current = ""
            for char in token:
                if current and draw.textlength(current + char, font=font) > max_width:
                    rows.append(current)
                    current = char
                else:
                    current += char
        if current:
            rows.append(current.rstrip())
    return [row for row in rows if row]


def _draw_measurement_notes(image: Image.Image, *, title: str, details: list[str], outline_px: list[tuple[float, float]]) -> dict[str, Any]:
    """只在真实轮廓外接框之外绘制说明；顶部放不下时转入左右空白竖带并换行。"""
    width, height = image.size
    if not outline_px:
        return {"placement": "none", "panel_bbox": None}
    draw = ImageDraw.Draw(image)
    min_x, max_x = min(float(p[0]) for p in outline_px), max(float(p[0]) for p in outline_px)
    min_y, max_y = min(float(p[1]) for p in outline_px), max(float(p[1]) for p in outline_px)
    edge = max(8, int(width * 0.0045))
    title_font = _annotation_font(max(24, int(width * 0.016)))
    detail_font = _annotation_font(max(18, int(width * 0.012)))
    sections = [(title, title_font, (116, 242, 168)), *[(text, detail_font, (255, 197, 100) if index == 0 else (255, 190, 83)) for index, text in enumerate(details)]]
    # 顶部暗边足够时横排，并加不透明深色底板保证标尺或纹理不会干扰阅读。
    boxes = [draw.textbbox((0, 0), text, font=item_font) for text, item_font, _ in sections]
    widths = [box[2] - box[0] for box in boxes]
    heights = [box[3] - box[1] for box in boxes]
    pad_x, pad_y, gap = max(16, int(width * 0.014)), max(10, int(height * 0.009)), max(6, int(height * 0.005))
    panel_w = max(widths) + pad_x * 2
    panel_h = sum(heights) + gap * (len(sections) - 1) + pad_y * 2
    if edge + panel_h + edge <= min_y and panel_w + edge * 2 <= width:
        left, top = edge + 4, edge + 4
        right, bottom = left + panel_w, top + panel_h
        draw.rounded_rectangle((left, top, right, bottom), radius=max(8, int(width * 0.006)), fill=(12, 18, 16))
        x, y = left + pad_x, top + pad_y
        for index, (text, item_font, color) in enumerate(sections):
            box = boxes[index]
            draw.text((x - box[0], y - box[1]), text, font=item_font, fill=color)
            y += heights[index] + gap
        return {"placement": "top", "panel_bbox": [left, top, right, bottom], "font_sizes": [max(24, int(width * 0.016)), max(18, int(width * 0.012))]}

    # 顶部余量不足（如 200 号板仅约 44 px）：移到轮廓外较宽的侧边暗带，逐行换行。
    right_margin, left_margin = width - max_x, min_x
    side = "right" if right_margin >= left_margin else "left"
    band_width = int(math.floor(right_margin if side == "right" else left_margin)) - edge * 2
    if band_width < 80:
        return {"placement": "none", "panel_bbox": None}
    compact = band_width < 180
    title_px = max(18, int(width * (0.010 if compact else 0.013)))
    detail_px = max(14, int(width * (0.008 if compact else 0.010)))
    side_title_font, side_detail_font = _annotation_font(title_px), _annotation_font(detail_px)
    side_pad = max(7, int(width * (0.004 if compact else 0.008)))
    content_width = max(60, band_width - side_pad * 2)
    side_sections = [
        (_wrap_annotation_text(title, draw, side_title_font, content_width), side_title_font, (116, 242, 168)),
        *[(_wrap_annotation_text(text, draw, side_detail_font, content_width), side_detail_font, (255, 197, 100) if index == 0 else (255, 190, 83)) for index, text in enumerate(details)],
    ]
    detail_sample = draw.textbbox((0, 0), "国Ag", font=side_detail_font)
    title_sample = draw.textbbox((0, 0), "国Ag", font=side_title_font)
    detail_step = max(detail_px + 2, int((detail_sample[3] - detail_sample[1]) * 1.4))
    title_step = max(title_px + 4, int((title_sample[3] - title_sample[1]) * 1.34))
    side_gap = max(5, int(height * 0.004))
    total_h = side_pad * 2 + sum((title_step if item_font is side_title_font else detail_step) * len(rows) for rows, item_font, _ in side_sections) + side_gap * (len(side_sections) - 1)
    if total_h + edge * 2 > height:
        return {"placement": "none", "panel_bbox": None}
    if side == "right":
        left = int(math.ceil(max_x)) + edge
    else:
        left = edge
    panel_w = min(band_width, width - edge - left)
    top = max(edge, min(int(height * 0.08), height - edge - total_h))
    right, bottom = left + panel_w, top + total_h
    draw.rounded_rectangle((left, top, right, bottom), radius=max(7, int(width * 0.005)), fill=(12, 18, 16))
    y = top + side_pad
    for section_index, (rows, item_font, color) in enumerate(side_sections):
        step = title_step if item_font is side_title_font else detail_step
        for row in rows:
            draw.text((left + side_pad, y), row, font=item_font, fill=color)
            y += step
        if section_index < len(side_sections) - 1:
            y += side_gap
    return {"placement": side, "panel_bbox": [left, top, right, bottom], "font_sizes": [title_px, detail_px]}


def measure_scan(source: str | Path, output_dir: str | Path, *, threshold: int = 128, simplify_px: float = 0.25, pixels_per_tick: float | None = 10.5144, origin_x_px: float = 36.69881994, origin_y_px: float = 1241.6519432, mm_per_px_x: float | None = None, mm_per_px_y: float | None = None, roi: tuple[int, int, int, int] | None = None, seed: tuple[int, int] | None = None, annotation_title: str | None = None) -> dict[str, Any]:
    """执行完整测量并写出绿线图、透明清洗图、掩膜、顶点 CSV 与 JSON。

    所有图片产物保持输入扫描的原始像素尺寸。默认标定与 ROI 继续适配 189 号
    实物扫描；其他图可用 `mm_per_px_x/y` 和可选 `roi` 提供人工标定。
    """
    source, output_dir = Path(source), Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    rgb_image = Image.open(source).convert("RGB")
    rgb = np.asarray(rgb_image)
    gray = rgb.mean(axis=2)
    if (mm_per_px_x is None) != (mm_per_px_y is None):
        raise ValueError("mm_per_px_x 与 mm_per_px_y 必须同时提供")
    if mm_per_px_x is not None and mm_per_px_y is not None:
        calibration = manual_scale_calibration(mm_per_px_x=mm_per_px_x, mm_per_px_y=mm_per_px_y, origin_x_px=origin_x_px, origin_y_px=origin_y_px)
        fitted_calibration = None
    elif pixels_per_tick is None:
        fitted_calibration = calibrate_rulers(gray)
        calibration = fitted_calibration
    else:
        calibration = manual_calibration(pixels_per_tick=pixels_per_tick, origin_x_px=origin_x_px, origin_y_px=origin_y_px)
        fitted_calibration = None
        if rgb_image.size == (1919, 1280):
            try:
                fitted_calibration = calibrate_rulers(gray)
            except (ValueError, IndexError, np.linalg.LinAlgError):
                # 自动拟合只用于对照；人工固定标定不因图片没有实物刻度而失效。
                fitted_calibration = None
    result = _measure_variant(gray, calibration, threshold, simplify_px, roi=roi, seed=seed)
    variants = [_measure_variant(gray, calibration, t, simplify_px, roi=roi, seed=seed) for t in (96, 112, 128, 144)]
    width = float(result["width_mm"])
    height = float(result["height_mm"])
    area_mm2 = float(result["area_mm2"])
    bounds = result["bounds_mm"]
    raw_area_mm2 = float(result["raw_area_mm2"])
    area_range = max(v["area_mm2"] for v in variants) - min(v["area_mm2"] for v in variants)
    width_range = max(v["width_mm"] for v in variants) - min(v["width_mm"] for v in variants)
    height_range = max(v["height_mm"] for v in variants) - min(v["height_mm"] for v in variants)

    stem = source.stem
    annotated_path = output_dir / f"{stem}_绿线轮廓.png"
    cleaned_path = output_dir / f"{stem}_板面清洗.png"
    mask_path = output_dir / f"{stem}_轮廓掩膜.png"
    usable_mask_path = output_dir / f"{stem}_可切割掩膜.png"
    usable_csv_path = output_dir / f"{stem}_可切割区域顶点.csv"
    csv_path = output_dir / f"{stem}_轮廓顶点.csv"
    json_path = output_dir / f"{stem}_测量结果.json"

    # 先在 4 倍画布上绘制深绿内衬和亮绿主线，再缩回原尺寸，使线中心位于
    # 亚像素轮廓上并获得抗锯齿；不再用整数坐标的粗线覆盖真实边缘。
    line_scale = 4
    overlay_hi = Image.new("RGBA", (rgb_image.width * line_scale, rgb_image.height * line_scale), (0, 0, 0, 0))
    overlay_draw = ImageDraw.Draw(overlay_hi)
    outline = [(float(x), float(y)) for x, y in result["pixels"]]
    scaled_outline = [(x * line_scale, y * line_scale) for x, y in outline + [outline[0]]]
    overlay_draw.line(scaled_outline, fill=(0, 75, 39, 180), width=11, joint="curve")
    overlay_draw.line(scaled_outline, fill=(0, 230, 99, 255), width=6, joint="curve")
    for ring in result["usable_pixel_rings"]:
        inner = [(float(x) * line_scale, float(y) * line_scale) for x, y in ring]
        inner.append(inner[0])
        overlay_draw.line(inner, fill=(255, 166, 35, 255), width=5, joint="curve")
    overlay = overlay_hi.resize(rgb_image.size, Image.Resampling.LANCZOS)
    annotated = Image.alpha_composite(rgb_image.convert("RGBA"), overlay).convert("RGB")
    usable_area_mm2 = float(result["usable_area_mm2"])
    annotation_layout = _draw_measurement_notes(
        annotated,
        title=f"{annotation_title or stem} · 天然大板轮廓测量",
        details=[
            f"外接尺寸 {width:.0f} × {height:.0f} mm   板面净面积 {area_mm2 / 1_000_000:.4f} m²",
            f"橙线内侧为可切割区：轮廓向内 {CONTOUR_INSET_MM:g} mm · 可用面积 {usable_area_mm2 / 1_000_000:.4f} m²",
        ],
        outline_px=[(float(x), float(y)) for x, y in result["pixels"]],
    )
    annotated.save(annotated_path, optimize=True)

    # 用 4 倍超采样多边形生成抗锯齿透明边缘；板面保留原扫描像素以保留纹理。
    supersample = 4
    alpha_hi = Image.new("L", (rgb_image.width * supersample, rgb_image.height * supersample), 0)
    alpha_draw = ImageDraw.Draw(alpha_hi)
    alpha_draw.polygon([(float(x) * supersample, float(y) * supersample) for x, y in result["pixels"]], fill=255)
    alpha = alpha_hi.resize(rgb_image.size, Image.Resampling.LANCZOS)
    cleaned = rgb_image.convert("RGBA")
    cleaned.putalpha(alpha)
    cleaned.save(cleaned_path, optimize=True)
    alpha.save(mask_path, optimize=True)

    usable_hi = Image.new("L", (rgb_image.width * supersample, rgb_image.height * supersample), 0)
    usable_hi_draw = ImageDraw.Draw(usable_hi)
    for ring in result["usable_pixel_rings"]:
        usable_hi_draw.polygon([(float(x) * supersample, float(y) * supersample) for x, y in ring], fill=255)
    usable_alpha = usable_hi.resize(rgb_image.size, Image.Resampling.LANCZOS)
    usable_alpha.save(usable_mask_path, optimize=True)

    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        import csv

        writer = csv.writer(handle)
        writer.writerow(["vertex", "x_px", "y_px", "x_from_left_zero_mm", "y_from_bottom_zero_mm"])
        for index, (pixel, mm) in enumerate(zip(result["pixels"], result["mm"]), start=1):
            writer.writerow([index, f"{pixel[0]:.3f}", f"{pixel[1]:.3f}", f"{mm[0]:.3f}", f"{mm[1]:.3f}"])

    with usable_csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        import csv

        writer = csv.writer(handle)
        writer.writerow(["ring", "vertex", "x_from_left_zero_mm", "y_from_bottom_zero_mm"])
        for ring_index, ring in enumerate(result["usable_mm_rings"], start=1):
            for index, (x, y) in enumerate(ring, start=1):
                writer.writerow([ring_index, index, f"{x:.3f}", f"{y:.3f}"])

    report: dict[str, Any] = {
        "source": str(source),
        "image_size_px": [rgb_image.width, rgb_image.height],
        "calibration": asdict(calibration),
        "fitted_ruler_calibration_for_comparison": asdict(fitted_calibration) if fitted_calibration is not None else None,
        "contour": {
            "method": "largest bright component on black background, holes filled, boundary traced and RDP simplified",
            "gray_threshold": threshold,
            "simplify_tolerance_px": simplify_px,
            "raw_boundary_vertices": len(result["raw_pixels"]),
            "simplified_vertices": len(result["pixels"]),
            "vertices_px": [[round(float(x), 3), round(float(y), 3)] for x, y in result["pixels"]],
            "vertices_mm": [[round(float(x), 3), round(float(y), 3)] for x, y in result["mm"]],
        },
        "measurement": {
            "width_mm": round(width, 2),
            "height_mm": round(height, 2),
            "area_mm2": round(area_mm2, 2),
            "area_m2": round(area_mm2 / 1_000_000, 6),
            "bounding_rectangle_area_m2": round(width * height / 1_000_000, 6),
            "contour_area_to_bounding_rectangle": round(area_mm2 / (width * height), 6),
            "x_min_from_zero_mm": round(float(bounds[0]), 2),
            "y_min_from_zero_mm": round(float(bounds[1]), 2),
            "x_max_from_zero_mm": round(float(bounds[2]), 2),
            "y_max_from_zero_mm": round(float(bounds[3]), 2),
            "raw_boundary_area_mm2": round(raw_area_mm2, 2),
            "simplification_area_change_mm2": round(area_mm2 - raw_area_mm2, 2),
            "usable_cutting_area_mm2": round(usable_area_mm2, 2),
            "usable_cutting_area_m2": round(usable_area_mm2 / 1_000_000, 6),
            "contour_inset_mm": CONTOUR_INSET_MM,
            "edge_allowance_area_mm2": round(area_mm2 - usable_area_mm2, 2),
            "usable_region_components": int(result["usable_parts"]),
            "usable_bounds_from_zero_mm": [round(float(v), 2) for v in result["usable_bounds_mm"]],
        },
        "uncertainty_check": {
            "thresholds_tested": [96, 112, 128, 144],
            "width_range_mm": round(width_range, 4),
            "height_range_mm": round(height_range, 4),
            "area_range_mm2": round(area_range, 2),
            "area_range_m2": round(area_range / 1_000_000, 6),
            "usable_area_range_m2": round((max(v["usable_area_mm2"] for v in variants) - min(v["usable_area_mm2"] for v in variants)) / 1_000_000, 6),
            "max_vertex_deviation_from_simplification_mm": round(simplify_px * max(calibration.horizontal.mm_per_px, calibration.vertical.mm_per_px), 3),
            "note": f"范围是分割阈值敏感性检查，不等同于完整测量不确定度；本次标定为水平 {calibration.horizontal.mm_per_px:.4f} mm/像素、竖向 {calibration.vertical.mm_per_px:.4f} mm/像素。",
        },
        "rule": {"id": RULE_CONTOUR_INSET, "description": f"大板可切割区域为确认轮廓向内偏移 {CONTOUR_INSET_MM:g} mm；净面积不计入该边部退让。", "mandatory": True},
        "outputs": {"annotated": str(annotated_path), "cleaned": str(cleaned_path), "mask": str(mask_path), "usable_mask": str(usable_mask_path), "vertices_csv": str(csv_path), "usable_vertices_csv": str(usable_csv_path), "report": str(json_path)},
        "annotation_layout": annotation_layout,
    }
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report

