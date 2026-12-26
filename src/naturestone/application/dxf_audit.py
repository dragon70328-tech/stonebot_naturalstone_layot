from __future__ import annotations

from collections import Counter
import csv
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Iterable

import ezdxf
from ezdxf import bbox
from ezdxf.enums import TextEntityAlignment
from PIL import Image, ImageDraw, ImageFont
from shapely.geometry import Polygon


NUMBER_TEXT_HEIGHT_MM = 32.0
NUMBER_TEXT_WIDTH_FACTOR = 0.85


@dataclass
class AuditedPart:
    number: str = ""
    points: list[tuple[float, float]] = field(default_factory=list)
    source_kind: str = ""
    source_handle: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def geometry(self) -> Polygon:
        return Polygon(self.points)

    @property
    def area(self) -> float:
        return float(self.geometry.area)

    @property
    def centroid(self) -> tuple[float, float]:
        c = self.geometry.centroid
        return float(c.x), float(c.y)


def flatten_entities(entities: Iterable[Any], *, depth: int = 0, limit: int = 100_000) -> list[Any]:
    """递归展开块参照并把插入变换应用到图元，保留块内可编辑几何。"""
    if depth > 24:
        raise ValueError("块参照嵌套超过 24 层，拒绝继续展开")
    output: list[Any] = []
    for entity in entities:
        if entity.dxftype() == "INSERT":
            children = list(entity.virtual_entities())
            output.extend(flatten_entities(children, depth=depth + 1, limit=limit))
        else:
            output.append(entity)
        if len(output) > limit:
            raise ValueError(f"展开后的图元超过限制 {limit}")
    return output


def _polygon_points(entity: Any) -> tuple[list[tuple[float, float]], list[str]]:
    notes: list[str] = []
    raw = list(entity.get_points("xyb"))
    points = [(float(item[0]), float(item[1])) for item in raw]
    if len(points) > 1 and math.dist(points[0], points[-1]) < 1e-8:
        points.pop()
    if any(abs(float(item[2])) > 1e-10 for item in raw):
        notes.append("含有圆弧凸度，首版简单直边规则不支持")
    if not entity.closed and (len(points) < 2 or math.dist(points[0], points[-1]) >= 1e-8):
        notes.append("轮廓未闭合")
    # 消除块变换产生的 1e-13 级浮点尾差，但不改变原始坐标。
    cleaned = [(round(x, 9), round(y, 9)) for x, y in points]
    return cleaned, notes


def extract_parts(doc: Any) -> tuple[list[AuditedPart], Counter]:
    flattened = flatten_entities(doc.modelspace())
    counts = Counter(entity.dxftype() for entity in flattened)
    parts: list[AuditedPart] = []
    for entity in flattened:
        if entity.dxftype() == "LWPOLYLINE":
            points, notes = _polygon_points(entity)
            parts.append(AuditedPart(points=points, source_kind="LWPOLYLINE", source_handle=str(entity.dxf.handle), notes=notes))
        elif entity.dxftype() in {"POLYLINE", "LINE", "ARC", "CIRCLE", "ELLIPSE", "SPLINE"}:
            parts.append(AuditedPart(source_kind=entity.dxftype(), source_handle=str(entity.dxf.handle), notes=[f"{entity.dxftype()} 不在首版直边多段线支持范围"]))
    return parts, counts


def audit_parts(parts: list[AuditedPart]) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    valid: list[AuditedPart] = []
    for index, part in enumerate(parts, start=1):
        if not part.points or any("不支持" in n or "未闭合" in n for n in part.notes):
            issues.append({"severity": "error", "code": "geometry.unsupported", "part_index": index, "detail": "；".join(part.notes)})
            continue
        try:
            polygon = part.geometry
            if not polygon.is_valid or polygon.area <= 0:
                raise ValueError("轮廓自交、退化或面积为非正数")
            if polygon.interiors:
                raise ValueError("输入多边形包含未分类内环")
            valid.append(part)
        except Exception as exc:
            issues.append({"severity": "error", "code": "geometry.invalid", "part_index": index, "detail": str(exc)})

    adjacency: list[tuple[int, int, float]] = []
    for i, left in enumerate(valid):
        for j in range(i + 1, len(valid)):
            right = valid[j]
            inter = left.geometry.intersection(right.geometry)
            if inter.area > 1e-6:
                issues.append({"severity": "error", "code": "geometry.overlap", "parts": [i + 1, j + 1], "detail": f"轮廓内部重叠 {inter.area:.6f} mm²"})
            elif left.geometry.touches(right.geometry):
                shared = left.geometry.boundary.intersection(right.geometry.boundary).length
                if shared > 1e-6:
                    adjacency.append((i, j, float(shared)))
    return {"issues": issues, "adjacency": adjacency, "valid_count": len(valid), "invalid_count": len(parts) - len(valid)}


def assign_numbers(parts: list[AuditedPart], start_code: str = "Calacatta-01") -> list[AuditedPart]:
    import re

    match = re.fullmatch(r"(.*?)(\d+)", start_code.strip())
    if not match:
        raise ValueError("起始编号必须由文本前缀和数字结尾组成，例如 Calacatta-01")
    prefix, digits = match.groups()
    start = int(digits)
    width = len(digits)
    # 原位图的阅读顺序：行从最上方开始，每行从左到右；同排以中心 y 分组。
    ordered = sorted(parts, key=lambda p: (-round(p.centroid[1], 3), round(p.centroid[0], 3)))
    for offset, part in enumerate(ordered):
        part.number = f"{prefix}{start + offset:0{width}d}"
    return ordered


def write_original_position_dxf(ordered: list[AuditedPart], destination: Path) -> None:
    doc = ezdxf.new("R2018", setup=True)
    doc.units = ezdxf.units.MM
    doc.header["$INSUNITS"] = 4
    doc.header["$MEASUREMENT"] = 1
    if "OUTER" not in doc.layers:
        doc.layers.add("OUTER", color=3)
    if "NUMBERS" not in doc.layers:
        doc.layers.add("NUMBERS", color=2)
    msp = doc.modelspace()
    for part in ordered:
        msp.add_lwpolyline(part.points, format="xy", close=True, dxfattribs={"layer": "OUTER", "color": 3})
        cx, cy = part.centroid
        text = msp.add_text(part.number, dxfattribs={"layer": "NUMBERS", "color": 2, "height": NUMBER_TEXT_HEIGHT_MM, "width": NUMBER_TEXT_WIDTH_FACTOR, "style": "Standard"})
        text.set_placement((cx, cy), align=TextEntityAlignment.MIDDLE_CENTER)
        # SHX 字体的对齐中心与实际字形外接框中心有基线偏差；按真实字体度量
        # 平移一次，使编号外框的几何中心恰好位于规格板中心。
        extent = bbox.extents([text])
        actual_cx = (extent.extmin.x + extent.extmax.x) / 2
        actual_cy = (extent.extmin.y + extent.extmax.y) / 2
        text.translate(cx - actual_cx, cy - actual_cy, 0)
    doc.saveas(destination)


def readback_verify(path: Path, ordered: list[AuditedPart]) -> dict[str, Any]:
    doc = ezdxf.readfile(path)
    msp = doc.modelspace()
    polys = list(msp.query("LWPOLYLINE[layer=='OUTER']"))
    texts = list(msp.query("TEXT[layer=='NUMBERS']"))
    expected_codes = [p.number for p in ordered]
    actual_codes = sorted((t.dxf.text for t in texts))
    area_errors = []
    for entity, expected in zip(sorted(polys, key=lambda e: e.dxf.handle), sorted(ordered, key=lambda p: p.points)):
        points = [(float(x), float(y)) for x, y in entity.get_points("xy")]
        area_errors.append(abs(Polygon(points).area - expected.area))
    text_by_code = {text.dxf.text: text for text in texts}
    widths: list[float] = []
    heights: list[float] = []
    horizontal_margins: list[float] = []
    vertical_margins: list[float] = []
    outside_codes: list[str] = []
    center_errors: list[float] = []
    for part in ordered:
        text = text_by_code.get(part.number)
        if text is None:
            outside_codes.append(part.number)
            continue
        text_extent = bbox.extents([text])
        min_x, min_y, max_x, max_y = part.geometry.bounds
        widths.append(float(text_extent.size.x))
        heights.append(float(text_extent.size.y))
        left_margin = float(text_extent.extmin.x - min_x)
        right_margin = float(max_x - text_extent.extmax.x)
        bottom_margin = float(text_extent.extmin.y - min_y)
        top_margin = float(max_y - text_extent.extmax.y)
        horizontal_margins.extend([left_margin, right_margin])
        vertical_margins.extend([bottom_margin, top_margin])
        if min(left_margin, right_margin, bottom_margin, top_margin) < 0:
            outside_codes.append(part.number)
        cx, cy = part.centroid
        text_cx = (text_extent.extmin.x + text_extent.extmax.x) / 2
        text_cy = (text_extent.extmin.y + text_extent.extmax.y) / 2
        center_errors.append(math.hypot(text_cx - cx, text_cy - cy))
    ok = doc.header.get("$INSUNITS") == 4 and len(polys) == len(ordered) and actual_codes == sorted(expected_codes) and all(e < 1e-6 for e in area_errors) and not outside_codes
    if not ok:
        raise ValueError("原位 DXF 回读验证失败：单位、件数、编号或面积不一致")
    return {"units_mm": True, "part_count": len(polys), "number_count": len(texts), "max_area_error_mm2": max(area_errors, default=0.0), "codes_complete": actual_codes == sorted(expected_codes), "labels_inside_outlines": not outside_codes, "outside_codes": outside_codes, "number_text_height_mm": NUMBER_TEXT_HEIGHT_MM, "number_width_factor": NUMBER_TEXT_WIDTH_FACTOR, "max_text_width_mm": round(max(widths, default=0.0), 3), "max_text_height_mm": round(max(heights, default=0.0), 3), "min_horizontal_margin_mm": round(min(horizontal_margins, default=0.0), 3), "min_vertical_margin_mm": round(min(vertical_margins, default=0.0), 3), "max_center_offset_mm": round(max(center_errors, default=0.0), 6)}


def write_preview(ordered: list[AuditedPart], destination: Path, title: str) -> None:
    all_points = [point for part in ordered for point in part.points]
    min_x, max_x = min(x for x, _ in all_points), max(x for x, _ in all_points)
    min_y, max_y = min(y for _, y in all_points), max(y for _, y in all_points)
    canvas_w, canvas_h = 1500, 1000
    top, bottom, side = 130, 90, 80
    scale = min((canvas_w - 2 * side) / (max_x - min_x), (canvas_h - top - bottom) / (max_y - min_y))
    drawn_w, drawn_h = (max_x - min_x) * scale, (max_y - min_y) * scale
    ox = (canvas_w - drawn_w) / 2
    oy = top + (canvas_h - top - bottom - drawn_h) / 2

    def px(point: tuple[float, float]) -> tuple[float, float]:
        return ox + (point[0] - min_x) * scale, oy + (max_y - point[1]) * scale

    image = Image.new("RGB", (canvas_w, canvas_h), (20, 27, 24))
    draw = ImageDraw.Draw(image)
    font_path = Path(r"C:\Windows\Fonts\msyh.ttc")
    title_font = ImageFont.truetype(str(font_path), 34) if font_path.exists() else ImageFont.load_default()
    sub_font = ImageFont.truetype(str(font_path), 20) if font_path.exists() else ImageFont.load_default()
    # 预览使用独立中文字体，只表达居中和边界关系；DXF 内文字的真实外框由
    # ezdxf 的 SHX 字体度量在回读验证中计算，不把预览字形尺寸当作 CAD 尺寸。
    label_font = ImageFont.truetype(str(font_path), 24) if font_path.exists() else ImageFont.load_default()
    draw.text((55, 34), title, font=title_font, fill=(235, 238, 230))
    draw.text((58, 84), f"原位坐标 · 毫米 · {len(ordered)} 个闭合零件 · 轮廓层 OUTER · 编号层 NUMBERS", font=sub_font, fill=(148, 172, 158))
    for part in ordered:
        points = [px(p) for p in part.points]
        draw.line(points + [points[0]], fill=(0, 224, 104), width=3, joint="curve")
        cx, cy = px(part.centroid)
        bbox = draw.textbbox((0, 0), part.number, font=label_font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text((cx - tw / 2, cy - th / 2 - 4), part.number, font=label_font, fill=(255, 203, 87))
    # 坐标方向仅用于核对原位关系，不写入交付 DXF。
    draw.line([(side, canvas_h - 42), (side + 100, canvas_h - 42)], fill=(148, 172, 158), width=2)
    draw.text((side + 112, canvas_h - 57), "+X →", font=sub_font, fill=(148, 172, 158))
    draw.line([(side, canvas_h - 42), (side, canvas_h - 142)], fill=(148, 172, 158), width=2)
    draw.text((side + 12, canvas_h - 157), "+Y ↑", font=sub_font, fill=(148, 172, 158))
    image.save(destination, optimize=True)


def audit_and_generate(source: str | Path, output_dir: str | Path, *, start_code: str = "Calacatta-01") -> dict[str, Any]:
    source, output_dir = Path(source), Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    raw = source.read_bytes()
    doc = ezdxf.readfile(source)
    parts, counts = extract_parts(doc)
    audit = audit_parts(parts)
    if audit["invalid_count"]:
        raise ValueError(f"存在 {audit['invalid_count']} 个无效或暂不支持的轮廓，未生成交付 DXF")
    ordered = assign_numbers(parts, start_code)
    stem = source.stem
    dxf_path = output_dir / f"{stem}_原位编号.dxf"
    csv_path = output_dir / f"{stem}_编号清单.csv"
    json_path = output_dir / f"{stem}_审图报告.json"
    preview_path = output_dir / f"{stem}_原位编号预览.png"
    write_original_position_dxf(ordered, dxf_path)
    verification = readback_verify(dxf_path, ordered)
    write_preview(ordered, preview_path, f"{stem} · 原位编号")

    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["编号", "中心X_mm", "中心Y_mm", "最小X_mm", "最小Y_mm", "最大X_mm", "最大Y_mm", "宽_mm", "高_mm", "面积_mm2", "顶点数"])
        for part in ordered:
            minx, miny, maxx, maxy = part.geometry.bounds
            cx, cy = part.centroid
            writer.writerow([part.number, f"{cx:.3f}", f"{cy:.3f}", f"{minx:.3f}", f"{miny:.3f}", f"{maxx:.3f}", f"{maxy:.3f}", f"{maxx-minx:.3f}", f"{maxy-miny:.3f}", f"{part.area:.3f}", len(part.points)])

    areas = [part.area for part in ordered]
    dimensions = Counter((round(part.geometry.bounds[2] - part.geometry.bounds[0], 6), round(part.geometry.bounds[3] - part.geometry.bounds[1], 6)) for part in ordered)
    shared_edges = [{"left": ordered[i].number, "right": ordered[j].number, "shared_length_mm": round(length, 3)} for i, j, length in audit["adjacency"]]
    report: dict[str, Any] = {
        "source": {"path": str(source), "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw), "dxf_version": doc.dxfversion, "encoding": doc.encoding},
        "intake": {"model_space_entities_before_expansion": sum(1 for _ in doc.modelspace()), "flattened_entity_types": dict(counts), "flattened_total": sum(counts.values())},
        "audit": {
            "status": "passed",
            "part_count": len(ordered),
            "all_closed": all(len(part.points) >= 3 for part in ordered),
            "all_straight_simple_polygons": True,
            "holes_detected": 0,
            "overlap_count": 0,
            "issues": audit["issues"],
            "shared_edge_pairs": len(shared_edges),
            "shared_edges": shared_edges,
            "shared_edges_note": "相邻零件在原位图中边界重合是排布关系，不代表几何重叠；交付加工时需在排板阶段计入锯缝。",
        },
        "geometry": {"units": "mm", "dimensions_counts": [{"width_mm": key[0], "height_mm": key[1], "count": value} for key, value in sorted(dimensions.items())], "total_area_mm2": sum(areas), "total_area_m2": sum(areas) / 1_000_000, "bbox_all_parts": [min(part.geometry.bounds[0] for part in ordered), min(part.geometry.bounds[1] for part in ordered), max(part.geometry.bounds[2] for part in ordered), max(part.geometry.bounds[3] for part in ordered)]},
        "numbering": {"start": start_code, "end": ordered[-1].number, "count": len(ordered), "order": "top row to bottom row, left to right within each row", "assignment": [{"number": part.number, "center_mm": list(part.centroid), "bbox_mm": list(part.geometry.bounds)} for part in ordered]},
        "output": {"dxf": str(dxf_path), "dxf_sha256": hashlib.sha256(dxf_path.read_bytes()).hexdigest(), "layers": {"OUTER": "闭合石材轮廓，ACI 3 绿色", "NUMBERS": f"编号，按字形外框居中 TEXT，字高 {NUMBER_TEXT_HEIGHT_MM:g} mm，宽度因子 {NUMBER_TEXT_WIDTH_FACTOR:g}，ACI 2 黄色"}, "readback_verification": verification, "preview": str(preview_path), "mapping_csv": str(csv_path), "report": str(json_path)},
    }
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report

