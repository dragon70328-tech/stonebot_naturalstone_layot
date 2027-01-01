from __future__ import annotations

from collections import Counter, defaultdict
import csv
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys

import ezdxf
from ezdxf import bbox, colors
from PIL import Image, ImageDraw, ImageEnhance, ImageFont
from shapely.geometry import Point, Polygon

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from naturestone.domain.models import Placement, SlabRevision  # noqa: E402
from naturestone.domain.geometry import placed_polygon  # noqa: E402
from naturestone.domain.scan_cleanup import ScanCleanupRecord  # noqa: E402

SOURCE_DXF = Path(r"C:\Users\drago\Desktop\AI-training\鱼肚白\鱼肚白排板练习2_原位DXF.dxf")
OUT = ROOT / "output" / "鱼肚白三板排板方案"
PROJECT_ID = "prj_d52ad06db25e"
LABELS = ["189", "195", "196"]
MARGIN_MM = 5.0
KERF_MM = 5.0
PIXEL_SCALE = 0.56  # 最终图片输出像素/毫米
PANEL_PAD = 86
LABEL_WIDTH_FACTOR = 0.72
BG = (13, 22, 19)
PANEL_BG = (18, 29, 25)

# 带底色组硬约束的共同边排法：A组195只排600×300，B组189/196只排600×600。
# 每块从可加工区左下可落位处起，先向右、再向上一层、层内从左到右；成品轮廓零间距贴合。
RAW_PLACEMENTS = [
    # B组189：5列×3层完整方阵，15件全部600×600，层内从左到右，自下而上。
    ("189", "S", 37, 38, 0), ("189", "S", 637, 38, 0), ("189", "S", 1237, 38, 0), ("189", "S", 1837, 38, 0), ("189", "S", 2437, 38, 0),
    ("189", "S", 37, 638, 0), ("189", "S", 637, 638, 0), ("189", "S", 1237, 638, 0), ("189", "S", 1837, 638, 0), ("189", "S", 2437, 638, 0),
    ("189", "S", 37, 1238, 0), ("189", "S", 637, 1238, 0), ("189", "S", 1237, 1238, 0), ("189", "S", 1837, 1238, 0), ("189", "S", 2437, 1238, 0),
    # A组195：为保持成品纹理左下→右上，600×300全部保持0°横向；在2400×600共边块内先底层向右4件，
    # 再上一层从左向右3件。195实测纹理方向约+41.63°，无需旋转即可保持正斜率。
    ("195", "R", 108, -21, 0), ("195", "R", 708, -21, 0), ("195", "R", 1308, -21, 0), ("195", "R", 1908, -21, 0),
    ("195", "R", 108, 279, 0), ("195", "R", 708, 279, 0), ("195", "R", 1308, 279, 0),
    # B组196：2列×3层完整方阵，6件全部600×600，层内从左到右，自下而上。
    ("196", "S", 369, 31, 0), ("196", "S", 969, 31, 0),
    ("196", "S", 369, 631, 0), ("196", "S", 969, 631, 0),
    ("196", "S", 369, 1231, 0), ("196", "S", 969, 1231, 0),
]

# 取纹接续映射：原位方形区为7列×3行。物理摆放 RAW_PLACEMENTS 中的 S 按每层从左到右、自下而上输入，
# 将原位矩阵划为左侧5列×3行全部取自189、右侧2列×3行全部取自196，行列均不翻转，
# 使同板相邻区域放回原位图后在拼接边上保持原始纹理连续。
PHYSICAL_SQUARE_CODES = [
    # 189 物理底层→原位最下行左5列；中层→中间行左5列；顶层→最上行左5列
    "Calacatta-22", "Calacatta-23", "Calacatta-24", "Calacatta-25", "Calacatta-26",
    "Calacatta-15", "Calacatta-16", "Calacatta-17", "Calacatta-18", "Calacatta-19",
    "Calacatta-08", "Calacatta-09", "Calacatta-10", "Calacatta-11", "Calacatta-12",
    # 196 物理底层→原位最下行右2列；中层→中间行右2列；顶层→最上行右2列
    "Calacatta-27", "Calacatta-28", "Calacatta-20", "Calacatta-21", "Calacatta-13", "Calacatta-14",
]


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in (["msyhbd.ttc", "msyh.ttc"] if bold else ["msyh.ttc"]):
        path = Path(r"C:\Windows\Fonts") / name
        if path.is_file():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def load_sources():
    raw = SOURCE_DXF.read_bytes()
    source_sha = hashlib.sha256(raw).hexdigest()
    doc = ezdxf.readfile(SOURCE_DXF)
    polys = list(doc.modelspace().query("LWPOLYLINE"))
    texts = list(doc.modelspace().query("TEXT"))
    assert len(polys) == 28 and len(texts) == 28 and len(doc.audit().errors) == 0
    parts, squares, rectangles = [], [], []
    for ordinal, entity in enumerate(polys, 1):
        xy = [(float(x), float(y)) for x, y, _ in entity.get_points("xyb")]
        shape = Polygon(xy)
        assert entity.closed and shape.is_valid and len(xy) == 4
        code = f"Calacatta-{ordinal:02d}"
        assert any(t.dxf.text == code for t in texts)
        width, height = round(shape.bounds[2] - shape.bounds[0], 6), round(shape.bounds[3] - shape.bounds[1], 6)
        assert (width, height) in {(600.0, 600.0), (600.0, 300.0)}
        from naturestone.domain.models import Point as DomainPoint

        part = {
            "code": code,
            "width_mm": width,
            "height_mm": height,
            "area_m2": shape.area / 1_000_000,
            "bounds_mm": shape.bounds,
            "outline_um": [DomainPoint(x=int(round(x * 1000)), y=int(round(y * 1000))) for x, y in xy],
        }
        parts.append(part)
        (squares if width == 600.0 and height == 600.0 else rectangles).append(part)
    assert len(squares) == 21 and len(rectangles) == 7

    con = sqlite3.connect("file:" + str(ROOT / "data" / "naturestone.sqlite3") + "?mode=ro", uri=True)
    slabs = {}
    for (payload,) in con.execute("select payload from records where kind='slab' and project_id=?", (PROJECT_ID,)):
        slab = SlabRevision.model_validate_json(payload)
        if slab.label in LABELS:
            slabs[slab.label] = slab
    cleanups = {}
    for (payload,) in con.execute("select payload from records where kind='scan_cleanup' and project_id=?", (PROJECT_ID,)):
        record = ScanCleanupRecord.model_validate_json(payload)
        if record.label in LABELS:
            cleanups[record.label] = record
    con.close()
    assert set(slabs) == set(LABELS) and set(cleanups) == set(LABELS)
    return source_sha, parts, squares, rectangles, slabs, cleanups


def board_geometry(slab: SlabRevision):
    outline = Polygon([(p.x / 1000.0, p.y / 1000.0) for p in slab.outline])
    inset = outline.buffer(-MARGIN_MM)
    usable = inset
    raw_regions, buffered_regions = [], []
    for region in slab.restrictions:
        if region.status != "confirmed":
            continue
        raw = Polygon([(p.x / 1000.0, p.y / 1000.0) for p in region.outline])
        if not raw.is_valid:
            raw = raw.buffer(0)
        halo = raw.buffer(MARGIN_MM)
        raw_regions.append((region.kind, raw))
        buffered_regions.append((region.kind, halo))
        usable = usable.difference(halo)
    if usable.geom_type == "MultiPolygon":
        usable = max(usable.geoms, key=lambda item: item.area)
    return {"outline": outline, "inset": inset, "usable": usable, "raw_regions": raw_regions, "buffered_regions": buffered_regions}


def build_layout(squares, rectangles, slabs):
    square_by_code = {part["code"]: part for part in squares}
    sq, rr = iter([square_by_code[code] for code in PHYSICAL_SQUARE_CODES]), iter(rectangles)
    placements = []
    for label, kind, x, y, rotation in RAW_PLACEMENTS:
        part = next(sq) if kind == "S" else next(rr)
        placement = Placement(part_id=part["code"], slab_id=slabs[label].id, rotation_deg=rotation, dx_um=x * 1000, dy_um=y * 1000)
        placed = placed_polygon(part["outline_um"], placement)
        polygon_mm = [(px / 1000.0, py / 1000.0) for px, py in placed.exterior.coords[:-1]]
        source_angle = float(slabs[label].surface.vein_angle_deg)
        final_angle = ((source_angle - rotation + 90.0) % 180.0) - 90.0
        placements.append({"code": part["code"], "slab": label, "kind": "600×600" if kind == "S" else "600×300", "rotation": rotation,
                           "x_mm": float(x), "y_mm": float(y), "width_mm": part["width_mm"], "height_mm": part["height_mm"],
                           "area_m2": part["area_m2"], "source_vein_angle_deg": source_angle, "final_texture_angle_deg": round(final_angle, 3), "polygon": polygon_mm, "shape": Polygon(polygon_mm)})
    return placements


def validate_layout(placements, geometry, cleanups):
    expected_group = {"600×300": "A", "600×600": "B"}
    for label in LABELS:
        items = [p for p in placements if p["slab"] == label]
        usable = geometry[label]["usable"]
        actual_group = cleanups[label].base_color_tolerance.group_label.rsplit(" ", 1)[-1]
        for item in items:
            assert actual_group == expected_group[item["kind"]], f"{item['code']} 规格 {item['kind']} 不能排入底色{actual_group}组{label}号板"
            assert 0.0 < item["final_texture_angle_deg"] < 90.0, f"{item['code']} 成品纹理方向 {item['final_texture_angle_deg']}° 不符合左下→右上"
            assert usable.covers(item["shape"]), f"{item['code']} 越界或进入避让区"
        for i, left in enumerate(items):
            for right in items[i + 1:]:
                # 共边排法允许边界贴合，只拒绝真实面积重叠。
                assert left["shape"].intersection(right["shape"]).area <= 1e-6, f"{left['code']} 与 {right['code']} 轮廓面积重叠"


def cut_network_metrics(placements):
    from shapely.ops import unary_union

    result = {"per_slab": {}, "total_perimeter_mm": 0.0, "shared_edge_mm": 0.0, "unique_cut_length_mm": 0.0}
    for label in LABELS:
        shapes = [p["shape"] for p in placements if p["slab"] == label]
        perimeter = sum(shape.length for shape in shapes)
        unique_length = unary_union([shape.boundary for shape in shapes]).length
        shared = sum(shapes[i].boundary.intersection(shapes[j].boundary).length for i in range(len(shapes)) for j in range(i + 1, len(shapes)))
        assert abs((perimeter - shared) - unique_length) < 1e-3, (label, perimeter, shared, unique_length)
        result["per_slab"][label] = {"pieces": len(shapes), "total_perimeter_mm": round(perimeter, 3), "shared_edge_mm": round(shared, 3), "unique_cut_length_mm": round(unique_length, 3)}
        result["total_perimeter_mm"] += perimeter; result["shared_edge_mm"] += shared; result["unique_cut_length_mm"] += unique_length
    result["total_perimeter_mm"] = round(result["total_perimeter_mm"], 3)
    result["shared_edge_mm"] = round(result["shared_edge_mm"], 3)
    result["unique_cut_length_mm"] = round(result["unique_cut_length_mm"], 3)
    result["kerf_estimated_m2"] = round(result["unique_cut_length_mm"] * (KERF_MM / 1000.0) / 1000.0, 6)
    return result


def texture_continuity_metrics(placements, parts):
    """原位渲染中，同板相邻边只有保持原平移方向和纹理不旋转时才算连续。"""
    part_by_code = {part["code"]: part for part in parts}
    item_by_code = {item["code"]: item for item in placements}
    centers_original = {code: ((p["bounds_mm"][0] + p["bounds_mm"][2]) / 2, (p["bounds_mm"][1] + p["bounds_mm"][3]) / 2) for code, p in part_by_code.items()}
    centers_physical = {code: (item["shape"].centroid.x, item["shape"].centroid.y) for code, item in item_by_code.items()}
    edges, continuous, breaks = [], [], []
    codes = sorted(item_by_code)
    for i, left in enumerate(codes):
        a = part_by_code[left]["bounds_mm"]
        for right in codes[i + 1:]:
            b = part_by_code[right]["bounds_mm"]
            horizontal_contact = (abs(a[2] - b[0]) < 1e-6 or abs(b[2] - a[0]) < 1e-6) and min(a[3], b[3]) - max(a[1], b[1]) > 1e-6
            vertical_contact = (abs(a[3] - b[1]) < 1e-6 or abs(b[3] - a[1]) < 1e-6) and min(a[2], b[2]) - max(a[0], b[0]) > 1e-6
            if not (horizontal_contact or vertical_contact):
                continue
            ia, ib = item_by_code[left], item_by_code[right]
            original_delta = (centers_original[right][0] - centers_original[left][0], centers_original[right][1] - centers_original[left][1])
            physical_delta = (centers_physical[right][0] - centers_physical[left][0], centers_physical[right][1] - centers_physical[left][1])
            same_mapping = ia["slab"] == ib["slab"] and ia["rotation"] == 0 and ib["rotation"] == 0 and abs(original_delta[0] - physical_delta[0]) < 1e-6 and abs(original_delta[1] - physical_delta[1]) < 1e-6
            record = {"left": left, "right": right, "left_slab": ia["slab"], "right_slab": ib["slab"]}
            edges.append(record)
            (continuous if same_mapping else breaks).append(record)
    return {"adjacent_edges_total": len(edges), "continuous_same_pattern_edges": len(continuous), "unavoidable_pattern_breaks": len(breaks), "continuity_ratio": round(len(continuous) / len(edges), 4) if edges else 0.0, "break_edges": breaks}


def rgba_hex(color, alpha=255):
    return (*color, alpha)


def polygon_parts(shape):
    return list(shape.geoms) if shape.geom_type == "MultiPolygon" else [shape]


def board_pixel_geometry(geom, bounds, pad=PANEL_PAD, scale=PIXEL_SCALE):
    xmin, _, _, ymax = bounds
    def xy(point):
        x, y = point
        return (pad + (x - xmin) * scale, pad + (ymax - y) * scale)
    return xy


def transformed_texture(cleanup: ScanCleanupRecord, bounds, size):
    digest = cleanup.archive_base_sha256
    source = Image.open(ROOT / "data" / "artifacts" / digest[:2] / digest).convert("RGBA")
    factor = float(cleanup.calibration["horizontal"]["tick_period_px"]) / float(cleanup.calibration["horizontal"]["tick_interval_mm"])
    origin_x, origin_y = float(cleanup.calibration["horizontal"]["origin_px"]), float(cleanup.calibration["vertical"]["origin_px"])
    xmin, _, _, ymax = bounds
    ratio = factor / PIXEL_SCALE
    bx, by = factor * xmin + origin_x, origin_y - factor * ymax
    return source.transform(size, Image.Transform.AFFINE, (ratio, 0, bx, 0, ratio, by), resample=Image.Resampling.BICUBIC)


def draw_centered(draw, text, cx, cy, text_font, fill, stroke=2, stroke_fill=(8, 16, 13)):
    box = draw.textbbox((0, 0), text, font=text_font, stroke_width=stroke)
    draw.text((cx - (box[0] + box[2]) / 2, cy - (box[1] + box[3]) / 2), text, font=text_font, fill=fill, stroke_width=stroke, stroke_fill=stroke_fill)


def dims_for(geometry):
    xmin, ymin, xmax, ymax = geometry["outline"].bounds
    return xmin, ymin, xmax, ymax, round(xmax - xmin, 2), round(ymax - ymin, 2)


def render_effect_panel(slab, cleanup, geometry, items):
    xmin, ymin, xmax, ymax, width, height = dims_for(geometry)
    bw, bh = max(1, round(width * PIXEL_SCALE)), max(1, round(height * PIXEL_SCALE))
    pw, ph = bw + 2 * PANEL_PAD, bh + 2 * PANEL_PAD
    mapped = transformed_texture(cleanup, (xmin, ymin, xmax, ymax), (bw, bh))
    bright = Image.alpha_composite(Image.new("RGBA", (bw, bh), (*PANEL_BG, 255)), mapped).convert("RGB")
    dim = ImageEnhance.Color(ImageEnhance.Brightness(bright).enhance(0.34)).enhance(0.24)
    mask = Image.new("L", (bw, bh), 0)
    md = ImageDraw.Draw(mask)
    to_panel = board_pixel_geometry(geometry, (xmin, ymin, xmax, ymax))
    for item in items:
        pts = [(to_panel((x, y))[0] - PANEL_PAD, to_panel((x, y))[1] - PANEL_PAD) for x, y in item["polygon"]]
        md.polygon(pts, fill=255)
    effect = dim.copy()
    effect.paste(bright, (0, 0), mask)
    panel = Image.new("RGBA", (pw, ph), (*PANEL_BG, 255))
    panel.paste(effect.convert("RGBA"), (PANEL_PAD, PANEL_PAD))
    overlay = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    outline = [to_panel((x, y)) for x, y in geometry["outline"].exterior.coords[:-1]]
    draw.line(outline + outline[:1], fill=(167, 190, 178, 220), width=2, joint="curve")
    small = font(14)
    for item in items:
        pts = [to_panel((x, y)) for x, y in item["polygon"]]
        draw.line(pts + pts[:1], fill=(120, 255, 194, 245), width=3, joint="curve")
        cx = sum(p[0] for p in pts) / len(pts); cy = sum(p[1] for p in pts) / len(pts)
        label = item["code"] + (f" · {item['rotation']}°" if item["rotation"] else "")
        box = draw.textbbox((0, 0), label, font=small, stroke_width=1)
        tw, th = box[2] - box[0], box[3] - box[1]
        draw.rounded_rectangle((cx - tw / 2 - 7, cy - th / 2 - 5, cx + tw / 2 + 7, cy + th / 2 + 6), radius=5, fill=(8, 21, 18, 188))
        draw_centered(draw, label, cx, cy, small, (231, 255, 244, 255), stroke=1, stroke_fill=(8, 21, 18))
    panel = Image.alpha_composite(panel, overlay)
    return panel.convert("RGB")


def render_planning_panel(slab, cleanup, geometry, items):
    xmin, ymin, xmax, ymax, width, height = dims_for(geometry)
    bw, bh = max(1, round(width * PIXEL_SCALE)), max(1, round(height * PIXEL_SCALE))
    pw, ph = bw + 2 * PANEL_PAD, bh + 2 * PANEL_PAD
    mapped = transformed_texture(cleanup, (xmin, ymin, xmax, ymax), (bw, bh))
    bright = Image.alpha_composite(Image.new("RGBA", (bw, bh), (*PANEL_BG, 255)), mapped).convert("RGB")
    dim = ImageEnhance.Color(ImageEnhance.Brightness(bright).enhance(0.28)).enhance(0.15)
    panel = Image.new("RGBA", (pw, ph), (*PANEL_BG, 255)); panel.paste(dim.convert("RGBA"), (PANEL_PAD, PANEL_PAD))
    overlay = Image.new("RGBA", (pw, ph), (0, 0, 0, 0)); draw = ImageDraw.Draw(overlay)
    to_panel = board_pixel_geometry(geometry, (xmin, ymin, xmax, ymax))
    def loop(ring):
        return [to_panel((x, y)) for x, y in list(ring.coords)[:-1]]
    outline_pts = loop(geometry["outline"].exterior)
    inset_pts = loop(geometry["inset"].exterior)
    usable_pts = loop(geometry["usable"].exterior)
    draw.polygon(outline_pts, fill=(69, 84, 77, 95))
    draw.line(outline_pts + outline_pts[:1], fill=(175, 193, 183, 255), width=3, joint="curve")
    draw.polygon(usable_pts, fill=(44, 145, 119, 128))
    draw.line(inset_pts + inset_pts[:1], fill=(255, 181, 88, 245), width=3, joint="curve")
    for _, halo in geometry["buffered_regions"]:
        pts = loop(halo.exterior)
        draw.polygon(pts, fill=(232, 73, 84, 82))
        draw.line(pts + pts[:1], fill=(255, 126, 137, 245), width=3, joint="curve")
    for _, raw in geometry["raw_regions"]:
        pts = loop(raw.exterior)
        draw.polygon(pts, fill=(255, 126, 73, 150))
        draw.line(pts + pts[:1], fill=(255, 213, 187, 255), width=2, joint="curve")
    small = font(14)
    for item in items:
        pts = [to_panel((x, y)) for x, y in item["polygon"]]
        draw.polygon(pts, fill=(107, 211, 209, 92))
        draw.line(pts + pts[:1], fill=(134, 244, 207, 255), width=3, joint="curve")
        cx = sum(p[0] for p in pts) / len(pts); cy = sum(p[1] for p in pts) / len(pts)
        label = item["code"] + (f" · {item['rotation']}°" if item["rotation"] else "")
        draw_centered(draw, label, cx, cy, small, (239, 255, 249, 255), stroke=2)
    # 外形尺寸标注
    dim_color = (174, 194, 184, 255)
    x0, x1, ytop, ybottom = PANEL_PAD, PANEL_PAD + bw, PANEL_PAD, PANEL_PAD + bh
    dim_y = ytop - 35
    draw.line((x0, dim_y, x1, dim_y), fill=dim_color, width=1)
    draw.line((x0, dim_y - 7, x0, dim_y + 7), fill=dim_color, width=2); draw.line((x1, dim_y - 7, x1, dim_y + 7), fill=dim_color, width=2)
    draw_centered(draw, f"{width:.2f} mm", (x0 + x1) / 2, dim_y - 14, font(14), (232, 239, 235, 255), stroke=1, stroke_fill=PANEL_BG)
    dim_x = x0 - 35
    draw.line((dim_x, ytop, dim_x, ybottom), fill=dim_color, width=1)
    draw.line((dim_x - 7, ytop, dim_x + 7, ytop), fill=dim_color, width=2); draw.line((dim_x - 7, ybottom, dim_x + 7, ybottom), fill=dim_color, width=2)
    height_label = f"{height:.2f} mm"
    hf = font(14); hb = hf.getbbox(height_label) if hasattr(hf, "getbbox") else (0, 0, 100, 16)
    ht = Image.new("RGBA", (hb[2] - hb[0] + 8, hb[3] - hb[1] + 8), (0, 0, 0, 0)); hd = ImageDraw.Draw(ht); hd.text((4 - hb[0], 4 - hb[1]), height_label, font=hf, fill=(232, 239, 235, 255))
    ht = ht.rotate(90, expand=True); overlay.alpha_composite(ht, (int(dim_x - 28), int((ytop + ybottom - ht.height) / 2)))
    panel = Image.alpha_composite(panel, overlay)
    return panel.convert("RGB")


def texture_patch_from_slab(cleanup: ScanCleanupRecord, placed_bounds, rotation: int, output_scale: float) -> Image.Image:
    """从大板无标注底图裁出实际落位纹理，并转回原位 DXF 的零件方向。"""
    xmin, ymin, xmax, ymax = placed_bounds
    physical_width, physical_height = xmax - xmin, ymax - ymin
    out_w, out_h = max(1, round(physical_width * output_scale)), max(1, round(physical_height * output_scale))
    digest = cleanup.archive_base_sha256
    source = Image.open(ROOT / "data" / "artifacts" / digest[:2] / digest).convert("RGBA")
    factor = float(cleanup.calibration["horizontal"]["tick_period_px"]) / float(cleanup.calibration["horizontal"]["tick_interval_mm"])
    origin_x, origin_y = float(cleanup.calibration["horizontal"]["origin_px"]), float(cleanup.calibration["vertical"]["origin_px"])
    ratio = factor / output_scale
    patch = source.transform((out_w, out_h), Image.Transform.AFFINE, (ratio, 0, factor * xmin + origin_x, 0, ratio, origin_y - factor * ymax), resample=Image.Resampling.BICUBIC)
    if rotation == 0:
        return patch
    if rotation == 90:
        # 在大板上竖放（300 宽×600 高）的板件，转回原位 DXF 的 600 宽×300 高。
        return patch.transpose(Image.Transpose.ROTATE_270) if physical_width < physical_height else patch.rotate(-90, expand=True)
    raise ValueError(f"效果图取纹暂只支持 0/90 度，实际为 {rotation}")


def render_original_dxf_effect(destination, parts, placements, cleanups):
    """把各件从大板实际选中的纹理回填到原位 DXF 坐标，并按原编号显示。"""
    by_code = {part["code"]: part for part in parts}
    xmin = min(part["bounds_mm"][0] for part in parts); ymin = min(part["bounds_mm"][1] for part in parts)
    xmax = max(part["bounds_mm"][2] for part in parts); ymax = max(part["bounds_mm"][3] for part in parts)
    scale = 0.92
    margin_x, header, footer = 72, 174, 124
    board_w, board_h = round((xmax - xmin) * scale), round((ymax - ymin) * scale)
    canvas_w, canvas_h = board_w + margin_x * 2, header + board_h + footer
    canvas = gradient_canvas(canvas_w, canvas_h).convert("RGBA")
    title_font, subtitle_font, label_font = font(44, bold=True), font(20), font(21, bold=True)
    draw = ImageDraw.Draw(canvas)
    draw.text((margin_x, 28), "鱼肚白 · 原位 DXF 取纹排板效果图", font=title_font, fill=(238, 245, 240, 255))
    draw.text((margin_x + 2, 91), "按最终原位 DXF 原始坐标与编号排列 · A组195取600×300 / B组189、196取600×600 · 成品纹理统一左下→右上 · 28件 / 8.820 m²", font=subtitle_font, fill=(158, 183, 169, 255))
    def point(x, y):
        return (margin_x + (x - xmin) * scale, header + (ymax - y) * scale)
    accent = {"189": (116, 238, 181), "195": (255, 184, 101), "196": (127, 208, 235)}
    # 先铺真实取纹；轮廓和编号最后绘制，保证每个规格板都清晰可辨。
    for item in placements:
        part = by_code[item["code"]]
        patch = texture_patch_from_slab(cleanups[item["slab"]], item["shape"].bounds, item["rotation"], scale)
        bx0, by0, bx1, by1 = part["bounds_mm"]
        px, py = point(bx0, by1)
        target_w, target_h = max(1, round((bx1 - bx0) * scale)), max(1, round((by1 - by0) * scale))
        if patch.size != (target_w, target_h):
            patch = patch.resize((target_w, target_h), Image.Resampling.LANCZOS)
        # 纹理原位贴到 DXF 轮廓内；板面 RGBA 的透明部分落在轮廓外，不污染邻件。
        canvas.paste(patch, (int(round(px)), int(round(py))), patch)
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0)); ink = ImageDraw.Draw(overlay)
    for item in placements:
        part = by_code[item["code"]]; color = accent[item["slab"]]
        pts = [point(p.x / 1000.0, p.y / 1000.0) for p in part["outline_um"]]
        ink.line(pts + pts[:1], fill=(*color, 255), width=4, joint="curve")
        cx = sum(p[0] for p in pts) / len(pts); cy = sum(p[1] for p in pts) / len(pts)
        label = item["code"]
        box = ink.textbbox((0, 0), label, font=label_font, stroke_width=1)
        tw, th = box[2] - box[0], box[3] - box[1]
        ink.rounded_rectangle((cx - tw / 2 - 10, cy - th / 2 - 7, cx + tw / 2 + 10, cy + th / 2 + 7), radius=7, fill=(8, 21, 18, 212), outline=(*color, 210), width=2)
        draw_centered(ink, label, cx, cy, label_font, (238, 248, 243, 255), stroke=1, stroke_fill=(8, 21, 18))
    canvas = Image.alpha_composite(canvas, overlay).convert("RGB")
    draw = ImageDraw.Draw(canvas); legend_font = font(17)
    lx, ly = margin_x, header + board_h + 36
    for label in LABELS:
        count = sum(1 for item in placements if item["slab"] == label)
        color = accent[label]
        draw.rounded_rectangle((lx, ly + 1, lx + 22, ly + 17), radius=4, outline=color, width=3, fill=None)
        group = cleanups[label].base_color_tolerance.group_label.rsplit(" ", 1)[-1]
        text = f"{label}号大板（{group}组底色）取纹 · {count}件"
        draw.text((lx + 32, ly - 3), text, font=legend_font, fill=(211, 224, 216))
        lx += int(draw.textlength(text, font=legend_font)) + 84
    note = "轮廓颜色仅标识取纹来源；几何位置和编号与最终原位 DXF 一致"
    draw.text((canvas_w - margin_x - int(draw.textlength(note, font=font(15))), ly - 1), note, font=font(15), fill=(134, 158, 145))
    canvas.save(destination, optimize=True)
    return canvas.size


def render_texture_planning_panel(slab, cleanup, geometry, items):
    """规划图采用真实板面效果图形式，但叠加已确认瑕疵原区与 5 mm 缓冲避让。"""
    panel = render_effect_panel(slab, cleanup, geometry, items).convert("RGBA")
    xmin, ymin, xmax, ymax, _, _ = dims_for(geometry)
    to_panel = board_pixel_geometry(geometry, (xmin, ymin, xmax, ymax))
    overlay = Image.new("RGBA", panel.size, (0, 0, 0, 0)); draw = ImageDraw.Draw(overlay)
    def loop(shape):
        return [to_panel((x, y)) for x, y in list(shape.exterior.coords)[:-1]]
    for _, halo in geometry["buffered_regions"]:
        pts = loop(halo)
        draw.polygon(pts, fill=(223, 70, 91, 68))
        draw.line(pts + pts[:1], fill=(255, 112, 137, 242), width=4, joint="curve")
    for _, raw in geometry["raw_regions"]:
        pts = loop(raw)
        draw.polygon(pts, fill=(255, 109, 63, 150))
        draw.line(pts + pts[:1], fill=(255, 228, 201, 255), width=2, joint="curve")
        cx = sum(p[0] for p in pts) / len(pts); cy = sum(p[1] for p in pts) / len(pts)
        # 小十字定位瑕疵中心，不遮挡板面纹理与零件编号。
        draw.line((cx - 9, cy, cx + 9, cy), fill=(255, 247, 237, 245), width=2)
        draw.line((cx, cy - 9, cx, cy + 9), fill=(255, 247, 237, 245), width=2)
    return Image.alpha_composite(panel, overlay).convert("RGB")


def gradient_canvas(width, height, top=(12, 22, 19), bottom=(22, 34, 29)):
    image = Image.new("RGB", (width, height), top)
    draw = ImageDraw.Draw(image)
    for y in range(height):
        t = y / max(1, height - 1)
        draw.line((0, y, width, y), fill=tuple(round(top[i] * (1 - t) + bottom[i] * t) for i in range(3)))
    return image


def compose_image(panels, panel_titles, destination, *, title, subtitle, legend, footer_note):
    gap, margin, header, footer = 46, 64, 208, 96
    width = margin * 2 + sum(p.width for p in panels) + gap * (len(panels) - 1)
    maximum = max(p.height for p in panels)
    height = header + maximum + footer
    canvas = gradient_canvas(width, height)
    draw = ImageDraw.Draw(canvas)
    draw.text((margin, 30), title, font=font(44, bold=True), fill=(238, 245, 240))
    draw.text((margin + 2, 92), subtitle, font=font(20), fill=(158, 183, 169))
    x = margin
    title_colors = [(125, 240, 190), (255, 184, 101), (127, 208, 235)]
    for index, panel in enumerate(panels):
        draw.text((x + 4, 149), panel_titles[index], font=font(21, bold=True), fill=title_colors[index % len(title_colors)])
        canvas.paste(panel, (x, header))
        x += panel.width + gap
    ly = header + maximum + 26
    lx = margin
    for color, text in legend:
        draw.ellipse((lx, ly + 3, lx + 17, ly + 20), fill=color)
        draw.text((lx + 26, ly), text, font=font(16), fill=(205, 219, 211))
        lx += int(draw.textlength(text, font=font(16))) + 64
    draw.text((width - margin - int(draw.textlength(footer_note, font=font(15))), ly + 1), footer_note, font=font(15), fill=(131, 154, 143))
    destination.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(destination, optimize=True)


def panel_offsets(geometry, slab_order):
    gap = 600.0
    offsets = {}
    cursor = 0.0
    for label in slab_order:
        xmin, ymin, xmax, ymax = geometry[label]["outline"].bounds
        offsets[label] = (cursor - xmin, -ymin)
        cursor += (xmax - xmin) + gap
    return offsets


def write_dxf(destination, geometry, placements, slab_order, groups=None):
    doc = ezdxf.new("R2018", setup=True); doc.units = ezdxf.units.MM
    doc.header["$INSUNITS"] = 4; doc.header["$MEASUREMENT"] = 1
    layer_specs = [
        ("SLAB_BOUNDARY", 8), ("SLAB_INSET_5MM", 30), ("USABLE_EFFECTIVE", 94), ("RESTRICTED_CONFIRMED", 1),
        ("RESTRICTED_BUFFER_5MM", 6), ("PLACEMENTS", 3), ("PLACEMENT_LABELS", 7), ("SLAB_TITLES", 5),
    ]
    for name, color in layer_specs:
        if name not in doc.layers:
            doc.layers.add(name, color=color)
    msp = doc.modelspace(); offsets = panel_offsets(geometry, slab_order)
    def tx(label, x, y):
        ox, oy = offsets[label]
        return (x + ox, y + oy)
    def add_polygon(layer, polygon, label, **attrs):
        pts = [tx(label, x, y) for x, y in list(polygon.exterior.coords)[:-1]]
        msp.add_lwpolyline(pts, close=True, dxfattribs={"layer": layer, **attrs})
        for interior in polygon.interiors:
            msp.add_lwpolyline([tx(label, x, y) for x, y in list(interior.coords)[:-1]], close=True, dxfattribs={"layer": layer, **attrs})
    for label in slab_order:
        g = geometry[label]
        add_polygon("SLAB_BOUNDARY", g["outline"], label, lineweight=35)
        add_polygon("SLAB_INSET_5MM", g["inset"], label, lineweight=25)
        add_polygon("USABLE_EFFECTIVE", g["usable"], label, lineweight=30)
        for _, halo in g["buffered_regions"]:
            add_polygon("RESTRICTED_BUFFER_5MM", halo, label, linetype="DASHED", lineweight=20)
        for _, raw in g["raw_regions"]:
            add_polygon("RESTRICTED_CONFIRMED", raw, label, lineweight=25)
        xmin, _, xmax, ymax = g["outline"].bounds
        group_text = f"Group {groups[label]} | " if groups and label in groups else ""
        title = msp.add_text(f"SLAB {label} | {group_text}{sum(1 for p in placements if p['slab']==label)} pcs | effective usable {g['usable'].area/1e6:.4f} m2", dxfattribs={"layer": "SLAB_TITLES", "height": 42, "color": 5})
        title.set_placement(tx(label, xmin, ymax + 150))
    for item in placements:
        pts = [tx(item["slab"], x, y) for x, y in item["polygon"]]
        msp.add_lwpolyline(pts, close=True, dxfattribs={"layer": "PLACEMENTS", "color": 3, "lineweight": 35})
        cx = sum(p[0] for p in pts) / len(pts); cy = sum(p[1] for p in pts) / len(pts)
        placed_width = max(p[0] for p in pts) - min(p[0] for p in pts)
        placed_height = max(p[1] for p in pts) - min(p[1] for p in pts)
        # 规格板编号随图形短边自适应：600 短边用 20 mm，300 短边用 16.5 mm；只写规格板编号，不叠压边框。
        text_height = round(min(20.0, min(placed_width, placed_height) * 0.055), 3)
        label = msp.add_text(item["code"], dxfattribs={"layer": "PLACEMENT_LABELS", "height": text_height, "width": LABEL_WIDTH_FACTOR, "style": "Standard"})
        label.set_placement((cx, cy), align=ezdxf.enums.TextEntityAlignment.MIDDLE_CENTER)
        # DXF 的中心对齐点是字体对齐参考点，不一定是实际字形外框中心；按回算字形框做一次微调。
        extent = bbox.extents([label])
        if extent.has_data:
            dx = cx - (extent.extmin.x + extent.extmax.x) / 2
            dy = cy - (extent.extmin.y + extent.extmax.y) / 2
            label.translate(dx, dy, 0)
    destination.parent.mkdir(parents=True, exist_ok=True); doc.saveas(destination)
    return offsets


def main():
    source_sha, parts, squares, rectangles, slabs, cleanups = load_sources()
    geometry = {label: board_geometry(slabs[label]) for label in LABELS}
    placements = build_layout(squares, rectangles, slabs); validate_layout(placements, geometry, cleanups); cut_metrics = cut_network_metrics(placements); continuity = texture_continuity_metrics(placements, parts)
    OUT.mkdir(parents=True, exist_ok=True)
    # 1) 取纹排板效果图：各件实际选中的纹理回填到最终原位 DXF 的坐标和编号上。
    effect_path = OUT / "鱼肚白三板排板效果图.png"
    render_original_dxf_effect(effect_path, parts, placements, cleanups)
    # 2) 大板规划图：沿用三板真实扫描图的高亮取纹形式，并保留确认瑕疵及避让缓冲标记。
    plan_panels, plan_titles = [], []
    for label in LABELS:
        items = [p for p in placements if p["slab"] == label]; g = geometry[label]
        plan_panels.append(render_texture_planning_panel(slabs[label], cleanups[label], g, items))
        restrictions = f" · {len(g['raw_regions'])}处瑕疵" if g["raw_regions"] else " · 无确认瑕疵"
        group = cleanups[label].base_color_tolerance.group_label.rsplit(" ", 1)[-1]
        kind_label = "全部600×300" if label == "195" else "全部600×600"
        plan_titles.append(f"{label}号大板 · 底色{group}组 · {len(items)}件{kind_label} · 成品 {sum(p['area_m2'] for p in items):.3f} m²{restrictions}")
    plan_path = OUT / "鱼肚白三板大板规划图.png"
    compose_image(plan_panels, plan_titles, plan_path, title="鱼肚白 · 三张大板规划图", subtitle=f"A组195排600×300 · B组189/196排600×600 · 成品纹理左下→右上 · 零间距共边 {cut_metrics['shared_edge_mm']/1000:.3f} m，去重刀线 {cut_metrics['unique_cut_length_mm']/1000:.3f} m · 红色/粉色为确认瑕疵及避让",
                  legend=[((108, 236, 183), "实际取纹零件（高亮并标号）"), ((75, 91, 83), "未用板面（压暗）"), ((255, 126, 86), "已确认瑕疵原区"), ((246, 99, 124), "瑕疵 5 mm 避让缓冲")], footer_note="规划坐标均为毫米；DXF 中三张板并排分面板显示")
    # 3) 排板 DXF
    dxf_path = OUT / "鱼肚白三板排板.dxf"
    offsets = panel_offsets(geometry, LABELS)
    groups = {label: cleanups[label].base_color_tolerance.group_label.rsplit(" ", 1)[-1] for label in LABELS}
    # CAD 正在打开旧 DXF 时文件会被锁定；内容未变则保留该成果，不终止图片和说明更新。
    if "--rewrite-dxf" in sys.argv or not dxf_path.exists():
        offsets = write_dxf(dxf_path, geometry, placements, LABELS, groups)
    # 4) 清单
    csv_path = OUT / "鱼肚白三板排板清单.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle); writer.writerow(["零件编号", "大板号", "规格_mm", "旋转角度_deg", "板内X_mm", "板内Y_mm", "零件面积_m2", "底色容差组", "人工色差板判定"])
        for item in sorted(placements, key=lambda p: (LABELS.index(p["slab"]), p["code"])):
            group = cleanups[item["slab"]].base_color_tolerance.group_label.rsplit(" ", 1)[-1]
            writer.writerow([item["code"], item["slab"], item["kind"].replace("×", "x"), item["rotation"], f"{item['x_mm']:.1f}", f"{item['y_mm']:.1f}", f"{item['area_m2']:.4f}", group, cleanups[item["slab"]].color_difference_judgment.status])
    # 5) DXF 回读及说明
    check = ezdxf.readfile(dxf_path); msp = check.modelspace(); counts = Counter((e.dxf.layer, e.dxftype()) for e in msp)
    placement_entities = list(msp.query("LWPOLYLINE[layer=='PLACEMENTS']"))
    assert check.header["$INSUNITS"] == 4 and len(placement_entities) == 28
    areas_mm2 = [abs(Polygon([(x, y) for x, y, *_ in e.get_points("xy")]).area) for e in placement_entities]
    assert abs(sum(areas_mm2) / 1_000_000 - 8.82) < 1e-6
    label_entities = list(msp.query("TEXT[layer=='PLACEMENT_LABELS']"))
    assert len(label_entities) == 28 and sorted(e.dxf.text for e in label_entities) == sorted(p["code"] for p in placements)
    placement_by_code = {p["code"]: p for p in placements}; label_readback = []
    for entity in label_entities:
        item = placement_by_code[entity.dxf.text]
        ox, oy = offsets[item["slab"]]
        rect = [(x + ox, y + oy) for x, y in item["polygon"]]
        rminx, rmaxx = min(x for x, _ in rect), max(x for x, _ in rect)
        rminy, rmaxy = min(y for _, y in rect), max(y for _, y in rect)
        extent = bbox.extents([entity]); assert extent.has_data
        clearance = min(extent.extmin.x - rminx, rmaxx - extent.extmax.x, extent.extmin.y - rminy, rmaxy - extent.extmax.y)
        center_error = math.hypot((extent.extmin.x + extent.extmax.x) / 2 - (rminx + rmaxx) / 2, (extent.extmin.y + extent.extmax.y) / 2 - (rminy + rmaxy) / 2)
        assert clearance > 0, f"{entity.dxf.text} 超出零件图形，最小净距 {clearance}"
        assert center_error < 0.05, f"{entity.dxf.text} 未居中，偏差 {center_error}"
        label_readback.append({"code": entity.dxf.text, "height_mm": round(float(entity.dxf.height), 3), "width_factor": float(entity.dxf.width), "min_clearance_mm": round(float(clearance), 3), "center_error_mm": round(float(center_error), 6)})
    manifest = {
        "project": "鱼肚白三板排板方案", "status": "带底色组硬约束的默认规则排法（左下起排、向右再向上、零间距共边、成品纹理左下→右上）/ 已通过几何校验，未定稿", "source_original_dxf": {"path": str(SOURCE_DXF), "sha256": source_sha, "size_bytes": SOURCE_DXF.stat().st_size, "untouched": hashlib.sha256(SOURCE_DXF.read_bytes()).hexdigest() == source_sha},
        "rules": {"length_unit": "mm", "contour_inset_mm": 5.0, "joint_mode": "common-edge-zero-gap", "part_to_part_gap_mm": 0.0, "saw_kerf_mm": 5.0, "kerf_accounting": "同一大板上的零件边界共边只计一次通刀线，锯缝面积按去重后的切割线总长×锯片宽度估算", "confirmed_restriction_buffer_mm": 5.0, "default_traversal": "带特殊约束时按约束分板：A组195只排600×300，B组189/196只排600×600；各组仍按可加工区左下可落位处起，先向右，再向上一层，从左到右", "color_group_constraints": {"A": {"slabs": ["195"], "spec_mm": "600×300"}, "B": {"slabs": ["189", "196"], "spec_mm": "600×600"}}, "texture_direction": "每件成品在原位方向上的纹理须为左下→右上正斜率（0°<最终纹理角<90°）；来源大板实测纹理角减零件放置旋转角，按180°线方向归一"},
        "parts": {"count": 28, "square_600": 21, "rect_600x300": 7, "area_m2": 8.82, "kerf_estimated_m2": cut_metrics["kerf_estimated_m2"], "tail_m2": 0.0},
        "cut_network": cut_metrics,
        "texture_continuity": continuity,
        "boards": {label: {"slab_revision_id": slabs[label].id, "cleanup_id": cleanups[label].id, "base_color_group": groups[label], "measured_vein_angle_deg": slabs[label].surface.vein_angle_deg, "outer_mm": [dims_for(geometry[label])[4], dims_for(geometry[label])[5]], "face_net_m2": round(geometry[label]["outline"].area/1e6, 6), "inset5_m2": round(geometry[label]["inset"].area/1e6, 6), "effective_usable_m2": round(geometry[label]["usable"].area/1e6, 6), "confirmed_restrictions": [kind for kind, _ in geometry[label]["raw_regions"]], "placed_count": sum(1 for p in placements if p["slab"] == label), "placed_area_m2": round(sum(p["area_m2"] for p in placements if p["slab"] == label), 6), "maximum_final_texture_angle_deg": max(p["final_texture_angle_deg"] for p in placements if p["slab"] == label), "minimum_final_texture_angle_deg": min(p["final_texture_angle_deg"] for p in placements if p["slab"] == label), "dxf_panel_offset_mm": [round(v, 3) for v in offsets[label]]} for label in LABELS},
        "placements": [{k: v for k, v in p.items() if k not in {"shape", "polygon"}} for p in placements],
        "labels": {"text_policy": "只显示规格板编号 Calacatta-XX；按零件放置后的短边自适应：短边600→字高20 mm，短边300→字高16.5 mm", "width_factor": LABEL_WIDTH_FACTOR, "alignment": "实际字形外框中心与零件矩形中心重合", "minimum_text_height_mm": min(r["height_mm"] for r in label_readback), "maximum_text_height_mm": max(r["height_mm"] for r in label_readback), "minimum_clearance_to_graphic_mm": min(r["min_clearance_mm"] for r in label_readback), "maximum_center_error_mm": max(r["center_error_mm"] for r in label_readback), "readback": label_readback},
        "dxf": {"path": str(dxf_path), "sha256": hashlib.sha256(dxf_path.read_bytes()).hexdigest(), "entity_counts": {f"{layer}:{kind}": n for (layer, kind), n in sorted(counts.items())}, "placement_polygons": len(placement_entities), "placement_area_m2": round(sum(areas_mm2)/1_000_000, 6)},
        "outputs": {"effect_png": str(effect_path), "planning_png": str(plan_path), "layout_dxf": str(dxf_path), "placements_csv": str(csv_path)},
    }
    # 修正清单中的面积余量并写盘
    manifest["parts"]["tail_m2"] = round(sum(g["usable"].area / 1e6 for g in geometry.values()) - 8.82 - cut_metrics["kerf_estimated_m2"], 6)
    manifest_path = OUT / "鱼肚白三板排板说明.json"; manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"output": str(OUT), "files": [{"name": p.name, "bytes": p.stat().st_size} for p in [effect_path, plan_path, dxf_path, csv_path, manifest_path]], "cut_network": cut_metrics, "texture_continuity": {k: v for k, v in continuity.items() if k != "break_edges"}, "kerf_m2": cut_metrics["kerf_estimated_m2"], "tail_m2": manifest["parts"]["tail_m2"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
