"""独立的排板前工序：大板扫描资料清理与持久化工作区。

工序顺序：保存原图 → 标定并识别真实轮廓/尺寸 → Lab 底色候选 → 人工瑕疵笔 →
人工确认。所有派生图都与原图同宽高；Lab 和瑕疵颜色只是独立复核图层。
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
import json
import math
from pathlib import Path
import shutil
from typing import Any, Literal

import numpy as np
from PIL import Image, ImageDraw, ImageFilter
from shapely.geometry import LineString, Point as ShapelyPoint, Polygon

from ..domain.errors import Conflict, InvalidGeometry, NotFound
from ..domain.geometry import mm
from ..domain.models import ApprovalStatus, Artifact, Point, Project, Restriction, SlabRevision, SurfaceFeatures, utcnow
from ..domain.scan_cleanup import LAB_TONE_CLASSES, InkStroke, LabReview, ScanCleanupRecord, defect_palette
from ..infrastructure.repository import ArtifactStore, Repository
from .scan_measure import measure_scan


LAB_ALGORITHM_VERSION = "lab-base-tone-v1"
MAX_SCAN_BYTES = 50 * 1024 * 1024
MAX_SCAN_PIXELS = 50_000_000


@dataclass(frozen=True)
class ToneAnalysis:
    overlay: np.ndarray
    labels: np.ndarray
    summary: dict[str, Any]


def rgb_to_lab(rgb: np.ndarray) -> np.ndarray:
    """sRGB (0..255) → CIE L*a*b* (D65)，向量化且不依赖外部色彩库。"""
    source = np.asarray(rgb)
    if source.ndim < 1 or source.shape[-1] != 3:
        raise ValueError("RGB 数组最后一维必须为 3")
    value = source.astype(np.float32) / 255.0
    linear = np.where(value <= 0.04045, value / 12.92, ((value + 0.055) / 1.055) ** 2.4)
    # sRGB D65 矩阵归一化到参考白 Xn=0.95047、Yn=1、Zn=1.08883。
    x = (0.4124564 * linear[..., 0] + 0.3575761 * linear[..., 1] + 0.1804375 * linear[..., 2]) / 0.95047
    y = 0.2126729 * linear[..., 0] + 0.7151522 * linear[..., 1] + 0.0721750 * linear[..., 2]
    z = (0.0193339 * linear[..., 0] + 0.1191920 * linear[..., 1] + 0.9503041 * linear[..., 2]) / 1.08883

    epsilon = 216.0 / 24389.0
    kappa = 24389.0 / 27.0

    def pivot(v: np.ndarray) -> np.ndarray:
        return np.where(v > epsilon, np.cbrt(v), (kappa * v + 16.0) / 116.0)

    fx, fy, fz = pivot(x), pivot(y), pivot(z)
    return np.stack([116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz)], axis=-1).astype(np.float32)


def _box_blur(values: np.ndarray, radius: int) -> np.ndarray:
    if radius <= 0:
        return values.astype(np.float32, copy=False)
    result = values.astype(np.float64, copy=False)
    width = 2 * radius + 1
    for axis in (0, 1):
        padding = [(0, 0), (0, 0)]
        padding[axis] = (radius, radius)
        padded = np.pad(result, padding, mode="edge")
        cumulative = np.cumsum(padded, axis=axis, dtype=np.float64)
        zeros_shape = list(cumulative.shape)
        zeros_shape[axis] = 1
        cumulative = np.concatenate([np.zeros(zeros_shape, dtype=np.float64), cumulative], axis=axis)
        high = [slice(None), slice(None)]
        low = [slice(None), slice(None)]
        high[axis] = slice(width, None)
        low[axis] = slice(None, -width)
        result = (cumulative[tuple(high)] - cumulative[tuple(low)]) / width
    return result.astype(np.float32)


def _smooth_masked(values: np.ndarray, board: np.ndarray, radius: int, passes: int = 2) -> np.ndarray:
    weights = board.astype(np.float32)
    numerator = values.astype(np.float32) * weights
    for _ in range(passes):
        numerator = _box_blur(numerator, radius)
    denominator = weights.copy()
    for _ in range(passes):
        denominator = _box_blur(denominator, radius)
    # 分母在板面内不会为 0；用最大值兜底，板外结果随后会被置为候选 0。
    return numerator / np.maximum(denominator, np.float32(1e-6))


def analyze_lab_tones(rgb: np.ndarray, board_mask: np.ndarray, *, sensitivity: float = 1.0, mm_per_px: tuple[float, float] = (1.0, 1.0), blur_radius_px: int | None = None) -> ToneAnalysis:
    """用 Lab 三个通道生成底色不一致候选及半透明复核图层。

    先平滑以压低细纹和扫描噪声，再对 L*、a*、b* 分别用板面稳健中位数和 MAD
    建立基线。超过阈值且贡献最大的通道决定偏亮、偏暗、偏暖或偏冷。结果只是
    供人判断的候选；此函数不修改 RGB 输入，也不生成烘焙后的成品图。
    """
    if not (0.2 <= sensitivity <= 3.0):
        raise ValueError("Lab 灵敏度应在 0.2 到 3.0 之间")
    rgb_array = np.asarray(rgb, dtype=np.uint8)
    board = np.asarray(board_mask)
    if rgb_array.ndim != 3 or rgb_array.shape[2] != 3:
        raise ValueError("需要原始 RGB 图像")
    height, width = rgb_array.shape[:2]
    if board.shape != (height, width):
        raise ValueError("板面掩膜尺寸与原图不一致")
    board = board > 127
    if int(board.sum()) < 16:
        raise InvalidGeometry("板面有效像素过少，无法分析 Lab 底色")
    radius = int(blur_radius_px if blur_radius_px is not None else max(4, min(height, width) // 100))
    # 轮廓抗锯齿边缘混有黑色背景。先腐蚀分析范围，避免把边缘混色误报为
    # “底色偏暗”；复核颜色有意不延伸到板边。
    support = np.asarray(Image.fromarray(board.astype(np.uint8) * 255, "L").filter(ImageFilter.MinFilter(2 * radius + 1))) > 127
    if int(support.sum()) < 16:
        raise InvalidGeometry("板面内部有效像素过少，无法分析 Lab 底色")
    lab = rgb_to_lab(rgb_array)
    smooth = np.stack([_smooth_masked(lab[..., channel], support, radius) for channel in range(3)], axis=-1)
    board_values = smooth[support]
    medians = np.median(board_values, axis=0).astype(np.float32)
    deviations = np.abs(board_values - medians)
    mad = np.median(deviations, axis=0).astype(np.float32)
    sigma = (1.4826 * mad).astype(np.float32)
    # L 变化约 3 以上才足以成为可见底色差异；色度阈值更高，减少把天然纹理
    # 中的细线误判为底色偏色。MAD 门槛随该板自身波动放大。
    thresholds = np.array([
        max(3.0, float(sigma[0]) * 1.6),
        max(1.8, float(sigma[1]) * 1.8),
        max(2.0, float(sigma[2]) * 1.8),
    ], dtype=np.float32)
    signed = (smooth - medians) * np.float32(sensitivity)
    scores = np.abs(signed) / thresholds
    labels = np.zeros((height, width), dtype=np.uint8)
    strongest_l = (scores[..., 0] >= 1.0) & (scores[..., 0] >= scores[..., 1]) & (scores[..., 0] >= scores[..., 2])
    labels[support & strongest_l & (signed[..., 0] > 0)] = 1
    labels[support & strongest_l & (signed[..., 0] < 0)] = 2
    chroma = support & ~strongest_l & ((scores[..., 1] >= 1.0) | (scores[..., 2] >= 1.0))
    # a*>基线偏红、b*>基线偏黄都归入偏暖；反向的绿/蓝归入偏冷。
    warmth = signed[..., 1] / thresholds[1] + signed[..., 2] / thresholds[2]
    labels[chroma & (warmth >= 0)] = 3
    labels[chroma & (warmth < 0)] = 4
    overlay = np.zeros((height, width, 4), dtype=np.uint8)
    for value, info in LAB_TONE_CLASSES.items():
        selected = labels == value
        overlay[selected] = (*info["rgb"], info["alpha"])
    board_pixels = int(support.sum())
    pixel_area_mm2 = float(mm_per_px[0]) * float(mm_per_px[1])
    classes: dict[str, Any] = {}
    for value, info in LAB_TONE_CLASSES.items():
        count = int((labels == value).sum())
        classes[info["key"]] = {
            "label": info["label"],
            "pixels": count,
            "area_m2": round(count * pixel_area_mm2 / 1_000_000, 6),
            "percent_of_board": round(count * 100.0 / board_pixels, 3),
            "overlay_rgb": list(info["rgb"]),
            "overlay_alpha": info["alpha"],
        }
    candidate_pixels = int((labels > 0).sum())
    summary = {
        "algorithm_version": LAB_ALGORITHM_VERSION,
        "color_space": "CIE L*a*b* D65",
        "channels_used": ["L*", "a*", "b*"],
        "purpose": "candidate_only_for_human_review",
        "sensitivity": sensitivity,
        "blur_radius_px": radius,
        "blur_passes": 2,
        "analysis_mask": "board alpha eroded by blur radius to exclude mixed boundary pixels",
        "baseline_lab_median": [round(float(v), 4) for v in medians],
        "robust_sigma_lab_mad": [round(float(v), 4) for v in sigma],
        "thresholds_lab": {"L": round(float(thresholds[0]), 4), "a": round(float(thresholds[1]), 4), "b": round(float(thresholds[2]), 4)},
        "board_pixels": board_pixels,
        "candidate_pixels": candidate_pixels,
        "candidate_percent": round(candidate_pixels * 100.0 / board_pixels, 3),
        "classes": classes,
        "overlay_baked_into_base": False,
        "note": "半透明颜色仅用于人工复核 Lab 底色候选；确认后图层默认隐藏，原始纹理和最终底图保持原色。",
    }
    return ToneAnalysis(overlay=overlay, labels=labels, summary=summary)


class ScanCleanupService:
    """管理独立的扫描清理档案；每个档案拥有自己的持久化目录。"""

    def __init__(self, repo: Repository, artifacts: ArtifactStore, root: Path):
        self.repo = repo
        self.artifacts = artifacts
        self.root = Path(root)

    def _dir(self, cleanup_id: str) -> Path:
        if not cleanup_id.startswith("cln_") or any(c not in "0123456789abcdef" for c in cleanup_id[4:]):
            raise NotFound("未找到扫描清理档案")
        return self.root / cleanup_id

    def _write_bytes(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_bytes(data)
        temporary.replace(path)

    def _write_png(self, path: Path, image: Image.Image) -> None:
        stream = io.BytesIO()
        image.save(stream, format="PNG", optimize=True)
        self._write_bytes(path, stream.getvalue())

    def _write_json(self, path: Path, value: Any) -> None:
        self._write_bytes(path, json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))

    def _save(self, record: ScanCleanupRecord) -> ScanCleanupRecord:
        record.updated_at = utcnow()
        self.repo.put("scan_cleanup", record, project_id=record.project_id)
        return record

    def get(self, cleanup_id: str) -> ScanCleanupRecord:
        record = self.repo.get("scan_cleanup", ScanCleanupRecord, cleanup_id)
        if not record:
            raise NotFound("未找到扫描清理档案")
        return record

    def list(self, project_id: str) -> list[ScanCleanupRecord]:
        return self.repo.list("scan_cleanup", ScanCleanupRecord, project_id=project_id)

    def create(self, project_id: str, filename: str, data: bytes, *, label: str = "", actor: str = "local", **recognition: Any) -> ScanCleanupRecord:
        if not self.repo.get("project", Project, project_id):
            raise NotFound("未找到项目")
        if not data:
            raise InvalidGeometry("扫描图片为空")
        if len(data) > MAX_SCAN_BYTES:
            raise InvalidGeometry("扫描图片超过 50 MB 限制")
        safe_name = Path(filename or "scan.jpg").name
        try:
            with Image.open(io.BytesIO(data)) as probe:
                image_format = (probe.format or "").upper()
                if image_format not in {"JPEG", "PNG"}:
                    raise InvalidGeometry("大板扫描仅支持 JPEG 或 PNG")
                width, height = probe.size
                if width < 64 or height < 64 or width * height > MAX_SCAN_PIXELS:
                    raise InvalidGeometry("扫描图像尺寸不在支持范围内")
                probe.load()
        except InvalidGeometry:
            raise
        except Exception as exc:
            raise InvalidGeometry("无法读取扫描图片") from exc
        extension = ".png" if image_format == "PNG" else (".jpg" if safe_name.lower().endswith((".jpg", ".jpeg")) else ".jpg")
        media_type = "image/png" if image_format == "PNG" else "image/jpeg"
        digest, size = self.artifacts.put_bytes(data)
        artifact = Artifact(project_id=project_id, kind="scan", filename=safe_name, sha256=digest, media_type=media_type, size_bytes=size)
        self.repo.put("artifact", artifact)
        record = ScanCleanupRecord(project_id=project_id, label=(label.strip() or Path(safe_name).stem)[:80], original_filename=safe_name, original_artifact_id=artifact.id, original_sha256=digest, original_media_type=media_type, width_px=width, height_px=height, created_by=actor)
        original_relative = f"original/{record.id}{extension}"
        # 原始文件按上传字节原样保存，不重编码、不改像素尺寸、不去除内容。
        self._write_bytes(self._dir(record.id) / original_relative, data)
        record.layers["original"] = original_relative
        self._save(record)
        return self.recognize(record.id, actor=actor, **recognition)

    def recognize(self, cleanup_id: str, *, actor: str = "local", threshold: int = 128, simplify_px: float = 0.25, pixels_per_tick: float = 10.5144, origin_x_px: float = 36.69881994, origin_y_px: float = 1241.6519432, mm_per_px_x: float | None = None, mm_per_px_y: float | None = None, roi: tuple[int, int, int, int] | None = None, seed: tuple[int, int] | None = None, sensitivity: float = 1.0) -> ScanCleanupRecord:
        record = self.get(cleanup_id)
        if record.status == "confirmed":
            raise Conflict("已确认的扫描清理资料不可重新识别")
        if not (1 <= threshold <= 254) or not (0 <= simplify_px <= 10) or pixels_per_tick <= 0:
            raise InvalidGeometry("轮廓识别参数无效")
        directory = self._dir(record.id)
        original_path = directory / record.layers["original"]
        if not original_path.is_file() or hashlib.sha256(original_path.read_bytes()).hexdigest() != record.original_sha256:
            raise Conflict("原始扫描文件校验失败")
        measurement_dir = directory / "measurement"
        try:
            report = measure_scan(original_path, measurement_dir, threshold=threshold, simplify_px=simplify_px, pixels_per_tick=pixels_per_tick, origin_x_px=origin_x_px, origin_y_px=origin_y_px, mm_per_px_x=mm_per_px_x, mm_per_px_y=mm_per_px_y, roi=roi, seed=seed)
        except (ValueError, RuntimeError) as exc:
            raise InvalidGeometry(f"轮廓识别未完成：{exc}") from exc
        if report["image_size_px"] != [record.width_px, record.height_px]:
            raise Conflict("轮廓识别输出改变了原始像素尺寸")
        layers_dir = directory / "layers"
        layers_dir.mkdir(parents=True, exist_ok=True)
        canonical = [
            ("contour_overlay", report["outputs"]["annotated"], "contour_overlay.png"),
            ("contour_mask", report["outputs"]["mask"], "contour_mask.png"),
            ("usable_mask", report["outputs"]["usable_mask"], "usable_mask.png"),
        ]
        for key, source, name in canonical:
            destination = layers_dir / name
            shutil.copyfile(source, destination)
            with Image.open(destination) as image:
                if image.size != (record.width_px, record.height_px):
                    raise Conflict("派生轮廓图层尺寸与原图不一致")
            record.layers[key] = f"layers/{name}"
        final_base = layers_dir / "final_effect_base.png"
        shutil.copyfile(report["outputs"]["cleaned"], final_base)
        with Image.open(final_base) as image:
            if image.size != (record.width_px, record.height_px) or image.mode != "RGBA":
                raise Conflict("清洗底图尺寸或通道异常")
        record.layers["final_effect_base"] = "layers/final_effect_base.png"
        record.calibration = report["calibration"]
        record.measurement = {**report["measurement"], "uncertainty_check": report["uncertainty_check"], "rule": report["rule"], "contour_method": report["contour"]["method"], "raw_boundary_vertices": report["contour"]["raw_boundary_vertices"], "simplified_vertices": report["contour"]["simplified_vertices"]}
        record.outline_px = report["contour"]["vertices_px"]
        record.outline_mm = report["contour"]["vertices_mm"]
        record.usable_area_m2 = report["measurement"]["usable_cutting_area_m2"]
        record.contour_inset_mm = report["measurement"]["contour_inset_mm"]
        record.defects = []
        for key in [k for k in record.layers if k.startswith(("lab_", "defect"))]:
            record.layers.pop(key, None)
        for stale in (directory / "lab", directory / "annotations"):
            if stale.is_dir():
                shutil.rmtree(stale)
        record.lab_review = LabReview()
        record.status = "contour_ready"
        self._save(record)
        return self.analyze_lab(record.id, sensitivity=sensitivity, actor=actor)

    def _mm_per_px(self, record: ScanCleanupRecord) -> tuple[float, float]:
        horizontal, vertical = record.calibration["horizontal"], record.calibration["vertical"]
        return horizontal["tick_interval_mm"] / horizontal["tick_period_px"], vertical["tick_interval_mm"] / vertical["tick_period_px"]

    def analyze_lab(self, cleanup_id: str, *, sensitivity: float = 1.0, actor: str = "local") -> ScanCleanupRecord:
        record = self.get(cleanup_id)
        if record.status == "confirmed":
            raise Conflict("已确认的扫描清理资料不可改写")
        if record.status == "uploaded":
            raise Conflict("请先完成轮廓识别")
        directory = self._dir(record.id)
        with Image.open(directory / record.layers["original"]) as original:
            rgb = np.asarray(original.convert("RGB"))
        with Image.open(directory / record.layers["final_effect_base"]) as base:
            mask = np.asarray(base.getchannel("A"))
        try:
            analysis = analyze_lab_tones(rgb, mask, sensitivity=float(sensitivity), mm_per_px=self._mm_per_px(record))
        except ValueError as exc:
            raise InvalidGeometry(str(exc)) from exc
        lab_dir = directory / "lab"
        overlay_image = Image.fromarray(analysis.overlay, "RGBA")
        self._write_png(lab_dir / "lab_overlay.png", overlay_image)
        self._write_png(lab_dir / "lab_labels.png", Image.fromarray(analysis.labels, "L"))
        # 审计快照带彩色半透明复核色；只存于 lab 目录，绝不覆盖最终底图。
        with Image.open(directory / record.layers["contour_overlay"]) as contour_base:
            snapshot = Image.alpha_composite(contour_base.convert("RGBA"), overlay_image).convert("RGB")
            if snapshot.size != (record.width_px, record.height_px):
                raise Conflict("Lab 复核快照改变了原始像素尺寸")
            self._write_png(lab_dir / "lab_review_on_contour.png", snapshot)
        self._write_json(lab_dir / "lab_analysis.json", analysis.summary)
        record.layers["lab_overlay"] = "lab/lab_overlay.png"
        record.layers["lab_labels"] = "lab/lab_labels.png"
        record.layers["lab_review_preview"] = "lab/lab_review_on_contour.png"
        record.lab_review = LabReview(status="candidate", sensitivity=float(sensitivity), analysis_round=record.lab_review.analysis_round + 1, overlay_visible=True, summary=analysis.summary)
        return self._save(record)

    def confirm_lab(self, cleanup_id: str, *, actor: str) -> ScanCleanupRecord:
        record = self.get(cleanup_id)
        if record.status == "confirmed":
            raise Conflict("已确认的扫描清理资料不可改写")
        if record.lab_review.status != "candidate" or "lab_overlay" not in record.layers:
            raise Conflict("没有等待人工确认的 Lab 底色候选")
        record.lab_review.status = "confirmed"
        record.lab_review.overlay_visible = False
        record.lab_review.reviewed_by = actor
        record.lab_review.reviewed_at = utcnow()
        return self._save(record)

    def save_defects(self, cleanup_id: str, strokes: list[dict[str, Any]], *, actor: str) -> ScanCleanupRecord:
        record = self.get(cleanup_id)
        if record.status == "confirmed":
            raise Conflict("已确认的扫描清理资料不可改写")
        if record.status == "uploaded":
            raise Conflict("请先完成轮廓识别")
        if len(strokes) > 500:
            raise InvalidGeometry("单张扫描的瑕疵笔画过多")
        palette = defect_palette()
        validated: list[InkStroke] = []
        for raw in strokes:
            kind = raw.get("kind")
            if kind not in palette:
                raise InvalidGeometry("未知的瑕疵标记笔类型")
            width = int(raw.get("width_px", 12))
            points_raw = raw.get("points") or []
            if not (2 <= width <= 200) or not (1 <= len(points_raw) <= 20_000):
                raise InvalidGeometry("瑕疵笔画宽度或点数无效")
            points: list[list[float]] = []
            for pair in points_raw:
                if len(pair) != 2:
                    raise InvalidGeometry("瑕疵笔画坐标格式无效")
                x, y = float(pair[0]), float(pair[1])
                if not math.isfinite(x) or not math.isfinite(y) or not (0 <= x <= record.width_px - 1 and 0 <= y <= record.height_px - 1):
                    raise InvalidGeometry("瑕疵笔画坐标超出原始扫描图")
                if not points or (x, y) != tuple(points[-1]):
                    points.append([round(x, 3), round(y, 3)])
            validated.append(InkStroke(kind=kind, color_hex=palette[kind]["color_hex"], width_px=width, points=points, note=str(raw.get("note", ""))[:200], created_by=actor))
        directory = self._dir(record.id)
        size = (record.width_px, record.height_px)
        overlay = Image.new("RGBA", size, (0, 0, 0, 0))
        union = Image.new("L", size, 0)
        by_kind = {kind: Image.new("L", size, 0) for kind in palette}
        overlay_draw, union_draw = ImageDraw.Draw(overlay), ImageDraw.Draw(union)
        kind_draw = {kind: ImageDraw.Draw(mask) for kind, mask in by_kind.items()}
        for stroke in validated:
            rgb = palette[stroke.kind]["rgb"]
            points = [tuple(point) for point in stroke.points]
            radius = stroke.width_px / 2
            if len(points) > 1:
                overlay_draw.line(points, fill=(*rgb, 220), width=stroke.width_px, joint="curve")
                union_draw.line(points, fill=255, width=stroke.width_px, joint="curve")
                kind_draw[stroke.kind].line(points, fill=255, width=stroke.width_px, joint="curve")
            for x, y in (points if len(points) == 1 else (points[0], points[-1])):
                box = (x - radius, y - radius, x + radius, y + radius)
                overlay_draw.ellipse(box, fill=(*rgb, 220))
                union_draw.ellipse(box, fill=255)
                kind_draw[stroke.kind].ellipse(box, fill=255)
        annotations = directory / "annotations"
        self._write_png(annotations / "defect_overlay.png", overlay)
        self._write_png(annotations / "defect_mask.png", union)
        for kind, mask in by_kind.items():
            self._write_png(annotations / f"defect_{kind}_mask.png", mask)
        record.defects = validated
        record.layers["defect_overlay"] = "annotations/defect_overlay.png"
        record.layers["defect_mask"] = "annotations/defect_mask.png"
        for kind in palette:
            record.layers[f"defect_{kind}_mask"] = f"annotations/defect_{kind}_mask.png"
        with Image.open(directory / record.layers["contour_overlay"]) as contour_base:
            snapshot = Image.alpha_composite(contour_base.convert("RGBA"), overlay).convert("RGB")
            self._write_png(annotations / "defect_review_preview.png", snapshot)
        record.layers["defect_review_preview"] = "annotations/defect_review_preview.png"
        self._write_json(annotations / "defects.json", [stroke.model_dump(mode="json") for stroke in validated])
        return self._save(record)

    def _avoidance_zones(self, record: ScanCleanupRecord) -> list[dict[str, Any]]:
        palette = defect_palette()
        mm_x, mm_y = self._mm_per_px(record)
        origin_x = float(record.calibration["horizontal"]["origin_px"])
        origin_y = float(record.calibration["vertical"]["origin_px"])
        zones: list[dict[str, Any]] = []
        for stroke in record.defects:
            points = [(float(x), float(y)) for x, y in stroke.points]
            geometry = ShapelyPoint(points[0]).buffer(stroke.width_px / 2.0) if len(points) == 1 else LineString(points).buffer(stroke.width_px / 2.0, cap_style="round", join_style="round", quad_segs=4)
            geometry = geometry.simplify(max(0.05, stroke.width_px * 0.015), preserve_topology=True)
            polygons = [geometry] if geometry.geom_type == "Polygon" else [g for g in getattr(geometry, "geoms", []) if g.geom_type == "Polygon"]
            for polygon in polygons:
                if polygon.is_empty or polygon.area <= 0:
                    continue
                # 笔画缓冲区若有内孔，外环按实心区域处理，避让只会更保守。
                outline_mm = [[round((x - origin_x) * mm_x, 3), round((origin_y - y) * mm_y, 3)] for x, y in list(polygon.exterior.coords)[:-1]]
                zones.append({"stroke_id": stroke.id, "kind": stroke.kind, "kind_label": palette[stroke.kind]["label"], "color_hex": stroke.color_hex, "outline_mm": outline_mm, "area_mm2": round(polygon.area * mm_x * mm_y, 2), "note": stroke.note})
        return zones

    def confirm(self, cleanup_id: str, *, actor: str) -> ScanCleanupRecord:
        record = self.get(cleanup_id)
        if record.status == "confirmed":
            return record
        if record.status != "contour_ready" or not record.outline_mm:
            raise Conflict("轮廓与尺寸尚未识别完成")
        if record.lab_review.status != "confirmed":
            raise Conflict("Lab 底色候选尚未经人工判断确认")
        directory = self._dir(record.id)
        original_bytes = (directory / record.layers["original"]).read_bytes()
        if hashlib.sha256(original_bytes).hexdigest() != record.original_sha256:
            raise Conflict("原始扫描文件校验失败")
        for key in ("original", "contour_overlay", "contour_mask", "usable_mask", "final_effect_base"):
            with Image.open(directory / record.layers[key]) as image:
                if image.size != (record.width_px, record.height_px):
                    raise Conflict(f"图层 {key} 改变了原始扫描分辨率")
        zones = self._avoidance_zones(record)
        self._write_json(directory / "avoidance_mm.json", {"coordinate_space": "mm_from_calibration_zero", "source": "manual_colored_marker_strokes", "rule": "future_layout_must_avoid_confirmed_defects", "zones": zones})
        mm_x, mm_y = self._mm_per_px(record)
        origin_x = float(record.calibration["horizontal"]["origin_px"])
        origin_y = float(record.calibration["vertical"]["origin_px"])
        restrictions = [Restriction(kind=zone["kind"], outline=[Point(x=mm(x), y=mm(y)) for x, y in zone["outline_mm"]], status=ApprovalStatus.CONFIRMED, note=f"扫描清理 {record.id} · 人工标记{zone['kind_label']}" + (f" · {zone['note']}" if zone["note"] else "")) for zone in zones]
        baseline = record.lab_review.summary.get("baseline_lab_median", [50.0, 0.0, 0.0])
        slab = SlabRevision(project_id=record.project_id, slab_id=f"scan-{record.id[-6:]}", label=record.label, outline=[Point(x=mm(x), y=mm(y)) for x, y in record.outline_mm], restrictions=restrictions, calibration={"pixels_per_mm_x": 1.0 / mm_x, "pixels_per_mm_y": 1.0 / mm_y, "origin_px": [origin_x, origin_y], "method": "manual"}, scan_artifact_id=record.original_artifact_id, scan_cleanup_id=record.id, surface=SurfaceFeatures(mean_lab=baseline, source="measured"), status=ApprovalStatus.CONFIRMED, confirmed_by=actor, input_digest=record.original_sha256)
        self.repo.put("slab", slab, project_id=record.project_id)
        record.slab_revision_id = slab.id
        record.status = "confirmed"
        record.confirmed_by = actor
        record.confirmed_at = utcnow()
        record.lab_review.overlay_visible = False
        record = self._save(record)
        self._write_json(directory / "cleanup_manifest.json", {"schema": "naturestone.scan-cleanup.v1", "record": record.model_dump(mode="json"), "avoidance_zones": zones, "files": {key: {"relative_path": value, "bytes": (directory / value).stat().st_size} for key, value in record.layers.items()}})
        return record

    def layer_path(self, cleanup_id: str, layer: str) -> tuple[Path, str]:
        record = self.get(cleanup_id)
        relative = record.layers.get(layer)
        if not relative:
            raise NotFound("未找到该清理图层")
        path = (self._dir(record.id) / relative).resolve()
        if self._dir(record.id).resolve() not in path.parents or not path.is_file():
            raise NotFound("图层文件不存在")
        media = "image/jpeg" if layer == "original" and record.original_media_type == "image/jpeg" else ("application/json" if path.suffix == ".json" else "image/png")
        return path, media

    def storage_directory_label(self, cleanup_id: str) -> str:
        self.get(cleanup_id)
        return f"scan_cleanups/{cleanup_id}"
