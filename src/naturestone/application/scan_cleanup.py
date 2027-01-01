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
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from shapely.geometry import LineString, Point as ShapelyPoint, Polygon

from ..domain.errors import Conflict, InvalidGeometry, NotFound
from ..domain.geometry import mm
from ..domain.models import ApprovalStatus, Artifact, Point, Project, Restriction, SlabRevision, SurfaceFeatures, utcnow
from ..domain.scan_cleanup import BASE_SHADE_LABELS, BASE_SHADE_SCALE_ID, COLOR_TOLERANCE_DELTA_E, COLOR_TOLERANCE_DEPTH_BAND_MIN, COLOR_TOLERANCE_DEPTH_CLEAR_MAX, BaseColorTolerance, BaseShadeGrade, ColorDifferenceJudgment, LAB_TONE_CLASSES, InkStroke, LabReview, ScanCleanupRecord, defect_palette
from ..infrastructure.repository import ArtifactStore, Repository
from .scan_measure import measure_scan


LAB_ALGORITHM_VERSION = "lab-base-tone-v2-texture-separated"
MAX_SCAN_BYTES = 50 * 1024 * 1024
MAX_SCAN_PIXELS = 50_000_000


def classify_base_shade(score_l: float) -> BaseShadeGrade:
    """把恢复后的底色 L* 转成系统十档参数：1档最浅，10档最深。

    当前刻度面向白色／浅色天然石材：L*100～88每1.2单位一档，覆盖1～10档；
    更深于L*88的统一落在10档。档位是系统测量参数，不替代人工“是否算色差板”
    的验收判断，也不根据图片文件名或人工备注改变。
    """
    value = float(score_l)
    if not math.isfinite(value) or not (0.0 <= value <= 100.0):
        raise ValueError("底色 L* 必须在0到100之间")
    depth = max(0.0, 100.0 - value)
    grade = min(10, max(1, int(math.ceil(depth / 1.2 - 1e-9))))
    return BaseShadeGrade(grade=grade, grade_label=BASE_SHADE_LABELS[grade], group_key=f"{BASE_SHADE_SCALE_ID}:{grade:02d}", score_l=round(value, 4))


@dataclass(frozen=True)
class ToneAnalysis:
    overlay: np.ndarray
    labels: np.ndarray
    texture_mask: np.ndarray
    base_lab: np.ndarray
    reliable_mask: np.ndarray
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


def _filter_small_components(mask: np.ndarray, min_area: int) -> np.ndarray:
    """去掉零散小响应，只保留达到最小面积的底色区域。"""
    height, width = mask.shape
    remaining = set(np.flatnonzero(mask).astype(int).tolist())
    kept: list[int] = []
    while remaining:
        seed = remaining.pop()
        stack, component = [seed], [seed]
        while stack:
            index = stack.pop()
            x = index % width
            neighbours = []
            if x > 0:
                neighbours.append(index - 1)
            if x + 1 < width:
                neighbours.append(index + 1)
            if index >= width:
                neighbours.append(index - width)
            if index + width < height * width:
                neighbours.append(index + width)
            for neighbour in neighbours:
                if neighbour in remaining:
                    remaining.remove(neighbour)
                    stack.append(neighbour)
                    component.append(neighbour)
        if len(component) >= min_area:
            kept.extend(component)
    result = np.zeros(height * width, dtype=bool)
    if kept:
        result[np.asarray(kept, dtype=int)] = True
    return result.reshape(height, width)


def analyze_lab_tones(rgb: np.ndarray, board_mask: np.ndarray, *, sensitivity: float = 1.0, mm_per_px: tuple[float, float] = (1.0, 1.0), blur_radius_px: int | None = None) -> ToneAnalysis:
    """区分天然石材纹理与底色，只用 L* 的底层浅深生成 Lab 复核图层。

    L* 中细而深的灰纹会制造强烈局部明度落差。直接平滑或比较原始像素，会把
    灰纹误当成“底色偏深”。这里先用低分辨率形态学包络估计遮挡前的亮度：亮底
    深纹用闭运算、暗底亮纹用开运算恢复。原始与包络的 Lab 局部 ΔE 残差用于
    识别并剔除纹理，形态包络本身不再直接充当最终底色，以免留下纹脉形状的平台。

    最终底色面只由通过纹理检查的底色样本做大尺度归一化低通得到；靠近粗纹、
    有效底色样本不足的位置明确弃权。最后对这张连续的底色面做稳健基线比较和
    最小面积筛选，所以沿石纹延伸的灰带不是色差。a*、b*用于纹理辨识和色度
    基线，不把偏暖/偏冷当作色差着色。此函数不修改输入 RGB。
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
    # 恢复底色的尺度应明显大于纹理线宽。189 的 1919×1280 扫描得到约 40 px
    # 半径；小图按短边缩放，也可由调用方明确给出。
    radius = int(blur_radius_px if blur_radius_px is not None else max(4, min(height, width) // 32))
    lab = rgb_to_lab(rgb_array)
    # 去掉 JPEG/像素级噪声，保留有意义的纹理明暗。
    smoothed_lab = np.stack([_box_blur(lab[..., channel], 1) for channel in range(3)], axis=-1)
    source_l = Image.fromarray(np.uint8(np.clip(smoothed_lab[..., 0] + 0.5, 0, 255)), "L")
    half_size = (max(8, width // 2), max(8, height // 2))
    half_l = source_l.resize(half_size, Image.Resampling.LANCZOS)
    radius_half = max(1, radius // 2)
    smooth_half = max(1, int(round(radius * 0.2)))
    kernel = 2 * radius_half + 1
    # 亮底深纹：灰度闭运算先膨胀亮底再收回，填平比结构元窄的深色纹脉。
    closed_half = np.asarray(half_l.filter(ImageFilter.MaxFilter(kernel)).filter(ImageFilter.MinFilter(kernel))).astype(np.float32)
    # 暗底亮纹：灰度开运算先腐蚀亮纹再扩张，削除亮色纹脉。
    opened_half = np.asarray(half_l.filter(ImageFilter.MinFilter(kernel)).filter(ImageFilter.MaxFilter(kernel))).astype(np.float32)
    raw_half = np.asarray(half_l).astype(np.float32)
    half_board = np.asarray(Image.fromarray(board.astype(np.uint8) * 255, "L").resize(half_size, Image.Resampling.NEAREST)) > 127
    half_interior = _box_blur(half_board.astype(np.float32), radius_half + 2) >= 0.9999
    if int(half_interior.sum()) < 16:
        raise InvalidGeometry("板面内部有效像素过少，无法分离纹理与底色")
    closed_change = float(np.mean(np.abs(closed_half[half_interior] - raw_half[half_interior])))
    opened_change = float(np.mean(np.abs(opened_half[half_interior] - raw_half[half_interior])))
    if closed_change <= opened_change:
        polarity, polarity_label, chosen_half = "light_base_dark_texture", "亮底深纹", closed_half
    else:
        polarity, polarity_label, chosen_half = "dark_base_light_texture", "暗底亮纹", opened_half
    base_half = Image.fromarray(np.uint8(np.clip(chosen_half + 0.5, 0, 255)), "L").filter(ImageFilter.GaussianBlur(smooth_half))
    envelope_l = np.asarray(base_half.resize((width, height), Image.Resampling.BICUBIC), dtype=np.float32)
    margin = 2 * radius_half + 2 * smooth_half
    # 轮廓抗锯齿边和形态滤波边界都不是底色，复核色不延伸到板边。
    support = _box_blur(board.astype(np.float32), margin) >= 0.9999
    if int(support.sum()) < 16:
        raise InvalidGeometry("板面内部有效像素过少，无法分析 Lab 底色")

    # a*、b* 不用于色差着色；先排除明显纹理，再用归一化低通估计底色色度，
    # 与原始 Lab 的局部距离共同写入纹理审计掩膜。
    luminance_delta = np.abs(envelope_l - smoothed_lab[..., 0])
    provisional_texture = luminance_delta > 0.9
    chroma_support = support & ~provisional_texture
    chroma_radius = max(2, radius // 2)
    base_a = _smooth_masked(smoothed_lab[..., 1], chroma_support, chroma_radius)
    base_b = _smooth_masked(smoothed_lab[..., 2], chroma_support, chroma_radius)
    texture_delta_e = np.sqrt((envelope_l - smoothed_lab[..., 0]) ** 2 + (base_a - smoothed_lab[..., 1]) ** 2 + (base_b - smoothed_lab[..., 2]) ** 2)
    texture_delta_threshold = 1.8
    texture_mask = support & (texture_delta_e > texture_delta_threshold)
    # 最终底色不直接沿用形态包络：只聚合通过纹理检查的可靠底色样本，得到
    # 连续、无纹脉轮廓的底层深浅面。纹脉处没有足够样本时保持弃权。
    base_radius = max(2, int(round(radius * 0.5)))
    valid_base = support & ~texture_mask
    if int(valid_base.sum()) < 16:
        raise InvalidGeometry("剔除纹理后可靠底色样本过少，无法判断底色深浅")
    base_l = _smooth_masked(smoothed_lab[..., 0], valid_base, base_radius)
    local_base_density = _box_blur(valid_base.astype(np.float32), base_radius)
    base_density_threshold = 0.65
    estimate_support = valid_base & (local_base_density >= base_density_threshold)
    if int(estimate_support.sum()) < 16:
        raise InvalidGeometry("可靠底色覆盖不足，无法判断底色深浅")
    base_values = base_l[estimate_support]
    median_l = float(np.median(base_values))
    sigma_l = float(1.4826 * np.median(np.abs(base_values - median_l)))
    # 灵敏度只缩放“恢复后的底色深浅偏差”，不改变纹理分离尺度。
    depth_threshold = max(1.4, sigma_l * 1.5) / float(sensitivity)
    signed_depth = base_l - median_l
    labels = np.zeros((height, width), dtype=np.uint8)
    lighter = estimate_support & (signed_depth > depth_threshold)
    darker = estimate_support & (signed_depth < -depth_threshold)
    min_area_px = max(16, int(radius * radius))
    lighter = _filter_small_components(lighter, min_area_px)
    darker = _filter_small_components(darker, min_area_px)
    labels[lighter] = 1
    labels[darker] = 2
    overlay = np.zeros((height, width, 4), dtype=np.uint8)
    for value, info in LAB_TONE_CLASSES.items():
        selected = labels == value
        overlay[selected] = (*info["rgb"], info["alpha"])
    analysis_pixels = int(support.sum())
    pixel_area_mm2 = float(mm_per_px[0]) * float(mm_per_px[1])
    classes: dict[str, Any] = {}
    for value, info in LAB_TONE_CLASSES.items():
        count = int((labels == value).sum())
        classes[info["key"]] = {
            "label": info["label"],
            "pixels": count,
            "area_m2": round(count * pixel_area_mm2 / 1_000_000, 6),
            "percent_of_board": round(count * 100.0 / analysis_pixels, 3),
            "overlay_rgb": list(info["rgb"]),
            "overlay_alpha": info["alpha"],
        }
    candidate_pixels = int((labels > 0).sum())
    texture_pixels = int(texture_mask.sum())
    texture_influence_pixels = int((support & ~estimate_support).sum())
    confident_raw_median = [float(np.median(smoothed_lab[..., channel][estimate_support])) for channel in range(3)]
    for value, info in LAB_TONE_CLASSES.items():
        selected_class = labels == value
        if selected_class.any():
            classes[info["key"]]["observed_smoothed_lab_median"] = [round(float(np.median(smoothed_lab[..., channel][selected_class])), 4) for channel in range(3)]
    base_chroma_values = np.column_stack([base_a[support], base_b[support]])
    chroma_median = np.median(base_chroma_values, axis=0)
    chroma_sigma = 1.4826 * np.median(np.abs(base_chroma_values - chroma_median), axis=0)
    texture_png = (texture_mask.astype(np.uint8) * 255)
    # 从实际扫描计算大板表面参数，供天然大板建档自动填写。
    # 纹理方向：对纹理像素上的明度梯度求结构张量，主梯度方向旋转90°即纹理切向；
    # 坐标采用x向右、y向上，角度取[-90°,90°)：向右上方延伸为正，向右下方为负。
    orientation_l = _box_blur(smoothed_lab[..., 0], 2)
    gradient_y, gradient_x = np.gradient(orientation_l.astype(np.float32))
    texture_weight = texture_mask.astype(np.float32)
    jxx = float(np.sum(texture_weight * gradient_x * gradient_x, dtype=np.float64))
    jyy = float(np.sum(texture_weight * gradient_y * gradient_y, dtype=np.float64))
    jxy = float(np.sum(texture_weight * gradient_x * gradient_y, dtype=np.float64))
    trace = jxx + jyy
    discriminant = math.sqrt((jxx - jyy) ** 2 + 4.0 * jxy * jxy)
    orientation_coherence = float((discriminant / (trace + 1e-12)))
    gradient_angle = 0.5 * math.atan2(2.0 * jxy, jxx - jyy)
    tangent_cartesian = (-(gradient_angle + math.pi / 2.0)) * 180.0 / math.pi
    vein_angle_deg = float(((tangent_cartesian + 90.0) % 180.0) - 90.0)
    if vein_angle_deg <= -90.0 + 1e-9:
        vein_angle_deg += 180.0
    vein_angle_deg = round(vein_angle_deg, 2)
    if vein_angle_deg >= 90.0:
        vein_angle_deg -= 180.0
    if vein_angle_deg < -90.0:
        vein_angle_deg += 180.0
    texture_residual = (smoothed_lab[..., 0] - base_l)[texture_mask]
    contrast_rms = float(np.sqrt(np.mean(texture_residual ** 2))) if texture_residual.size else 0.0
    vein_strength = float(np.clip(contrast_rms / 15.0, 0.0, 1.0))
    base_l_array = base_l[estimate_support]
    color_variation = float(np.clip(np.std(base_l_array) / 10.0, 0.0, 1.0))
    surface_features = {
        "mean_lab": [round(float(median_l), 4), round(float(chroma_median[0]), 4), round(float(chroma_median[1]), 4)],
        "vein_angle_deg": vein_angle_deg,
        "vein_strength": round(vein_strength, 4),
        "color_variation": round(color_variation, 4),
        "source": "measured",
    }
    summary = {
        "algorithm_version": LAB_ALGORITHM_VERSION,
        "color_space": "CIE L*a*b* D65",
        "channels_used": ["L*", "a*", "b*"],
        "channel_roles": {"L*": "恢复底色并判断深浅色差", "a*": "辅助辨识色度纹理并估计底色色度", "b*": "辅助辨识色度纹理并估计底色色度"},
        "purpose": "base_depth_only_after_texture_separation",
        "sensitivity": sensitivity,
        "base_separation": {
            "method": "morphological Lab envelope for texture detection only; final continuous base depth is estimated by large-scale normalized low-pass from confident non-texture base samples",
            "polarity": polarity,
            "polarity_label": polarity_label,
            "morphology_radius_px": int(2 * radius_half),
            "envelope_smoothing_radius_px": int(2 * smooth_half),
            "closed_envelope_change_lab": round(closed_change, 4),
            "opened_envelope_change_lab": round(opened_change, 4),
            "selection_rule": "choose the envelope that changes the original lightness least; it is closer to the dominant base rather than the veins",
            "envelope_role": "texture_detection_only_not_final_base_tone",
            "chroma_baseline_radius_px": int(chroma_radius * 2),
            "texture_delta_e_threshold": texture_delta_threshold,
            "texture_pixels": texture_pixels,
            "texture_area_m2": round(texture_pixels * pixel_area_mm2 / 1_000_000, 6),
            "texture_percent_of_board": round(texture_pixels * 100.0 / analysis_pixels, 3),
            "texture_observed_smoothed_l_median": round(float(np.median(smoothed_lab[..., 0][texture_mask])), 4) if texture_pixels else None,
            "texture_pixels_excluded_from_base_tone": True,
            "base_estimation_radius_px": base_radius,
            "base_estimation_passes": 2,
            "base_sample_coverage_threshold": base_density_threshold,
            "texture_guard_radius_px": base_radius,
            "texture_influence_pixels": texture_influence_pixels,
            "texture_influence_percent_of_board": round(texture_influence_pixels * 100.0 / analysis_pixels, 3),
            "abstain_near_texture": True,
        },
        "analysis_mask": "board alpha eroded past morphology support; base-tone judgment additionally requires sufficient confident non-texture samples locally and abstains near thick texture",
        "baseline_lab_median": [round(float(median_l), 4), round(float(chroma_median[0]), 4), round(float(chroma_median[1]), 4)],
        "confident_base_observed_lab_median": [round(v, 4) for v in confident_raw_median],
        "robust_sigma_lab_mad": [round(float(sigma_l), 4), round(float(chroma_sigma[0]), 4), round(float(chroma_sigma[1]), 4)],
        "thresholds_lab": {"base_depth_L": round(float(depth_threshold), 4), "texture_delta_e": texture_delta_threshold},
        "minimum_base_region_px": min_area_px,
        "analysis_pixels": analysis_pixels,
        "candidate_pixels": candidate_pixels,
        "candidate_percent": round(candidate_pixels * 100.0 / analysis_pixels, 3),
        "classes": classes,
        "surface_features": surface_features,
        "surface_feature_basis": {
            "vein_angle": "dominant tangent of luminance gradients on texture mask; structure tensor; x-right y-up, rising right positive, [-90,90)",
            "orientation_coherence": round(orientation_coherence, 4),
            "texture_contrast_rms_lab_l": round(contrast_rms, 4),
            "vein_strength": "texture luminance-contrast RMS / 15, clipped to [0,1]",
            "base_l_std": round(float(np.std(base_l_array)), 4),
            "color_variation": "recovered base L* standard deviation / 10, clipped to [0,1]",
        },
        "overlay_baked_into_base": False,
        "note": "只用经纹理剔除后聚合的连续底色面判断深浅：琥珀色为底色偏浅，靛蓝色为底色偏深。灰色纹脉及一般纹理不当作色差，粗纹附近可靠底色不足时不着色；确认后图层默认隐藏，原始纹理和最终底图保持原色。",
    }
    return ToneAnalysis(overlay=overlay, labels=labels, texture_mask=texture_png, base_lab=np.stack([base_l, base_a, base_b], axis=-1).astype(np.float32), reliable_mask=estimate_support, summary=summary)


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

    def _png_bytes(self, image: Image.Image) -> bytes:
        stream = io.BytesIO()
        image.save(stream, format="PNG", optimize=True)
        return stream.getvalue()

    def _write_png(self, path: Path, image: Image.Image) -> None:
        self._write_bytes(path, self._png_bytes(image))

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
                if image_format not in {"JPEG", "PNG", "TIFF"}:
                    raise InvalidGeometry("大板扫描仅支持 JPEG、PNG 或 TIFF")
                if image_format == "TIFF" and getattr(probe, "n_frames", 1) != 1:
                    raise InvalidGeometry("TIFF 扫描图仅支持单页图像")
                width, height = probe.size
                if width < 64 or height < 64 or width * height > MAX_SCAN_PIXELS:
                    raise InvalidGeometry("扫描图像尺寸不在支持范围内")
                probe.load()
        except InvalidGeometry:
            raise
        except Exception as exc:
            raise InvalidGeometry("无法读取扫描图片") from exc
        if image_format == "PNG":
            extension, media_type = ".png", "image/png"
        elif image_format == "TIFF":
            extension, media_type = (".tiff" if safe_name.lower().endswith(".tiff") else ".tif"), "image/tiff"
        else:
            extension, media_type = ".jpg", "image/jpeg"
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
            report = measure_scan(original_path, measurement_dir, threshold=threshold, simplify_px=simplify_px, pixels_per_tick=pixels_per_tick, origin_x_px=origin_x_px, origin_y_px=origin_y_px, mm_per_px_x=mm_per_px_x, mm_per_px_y=mm_per_px_y, roi=roi, seed=seed, annotation_title=record.label)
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
        record.measurement = {**report["measurement"], "uncertainty_check": report["uncertainty_check"], "rule": report["rule"], "contour_method": report["contour"]["method"], "raw_boundary_vertices": report["contour"]["raw_boundary_vertices"], "simplified_vertices": report["contour"]["simplified_vertices"], "annotation_layout": report.get("annotation_layout")}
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
        self._write_png(lab_dir / "lab_texture_mask.png", Image.fromarray(analysis.texture_mask, "L"))
        # 审计快照带彩色半透明复核色；只存于 lab 目录，绝不覆盖最终底图。
        with Image.open(directory / record.layers["contour_overlay"]) as contour_base:
            snapshot = Image.alpha_composite(contour_base.convert("RGBA"), overlay_image).convert("RGB")
            if snapshot.size != (record.width_px, record.height_px):
                raise Conflict("Lab 复核快照改变了原始像素尺寸")
            self._write_png(lab_dir / "lab_review_on_contour.png", snapshot)
        self._write_json(lab_dir / "lab_analysis.json", analysis.summary)
        record.layers["lab_overlay"] = "lab/lab_overlay.png"
        record.layers["lab_labels"] = "lab/lab_labels.png"
        record.layers["lab_texture_mask"] = "lab/lab_texture_mask.png"
        record.layers["lab_review_preview"] = "lab/lab_review_on_contour.png"
        record.lab_review = LabReview(status="candidate", sensitivity=float(sensitivity), analysis_round=record.lab_review.analysis_round + 1, overlay_visible=True, summary=analysis.summary)
        # 停用未经容差校准的等宽硬分档；改为对项目内恢复底色做ΔE容差分组。
        record.base_shade = None
        self._save(record)
        self.recompute_color_tolerance(record.project_id)
        return self.get(record.id)

    def recompute_color_tolerance(self, project_id: str) -> list[ScanCleanupRecord]:
        """按 CIE76 ΔE*ab≤2 对项目内已分析大板做底色容差分组。

        先用ΔE≤2建立可接受连接，再校验每组所有成员到组中心的ΔE≤2，防止
        链式传递造成容差漂移。ΔL<3主要不是深浅分区；3≤ΔL<4为深浅过渡带；
        ΔL≥4提示明显分属不同深浅区。分组只消费系统测量的恢复底色，不改人工
        “是否算色差板”的结论。
        """
        records = self.list(project_id)
        signatures: dict[str, tuple[float, float, float]] = {}
        for item in records:
            values = item.lab_review.summary.get("baseline_lab_median")
            if item.status != "uploaded" and isinstance(values, list) and len(values) == 3:
                signatures[item.id] = (float(values[0]), float(values[1]), float(values[2]))
        ids = sorted(signatures)
        adjacency = {key: set() for key in ids}
        for index, left in enumerate(ids):
            for right in ids[index + 1:]:
                if math.dist(signatures[left], signatures[right]) <= COLOR_TOLERANCE_DELTA_E:
                    adjacency[left].add(right); adjacency[right].add(left)
        components: list[list[str]] = []
        unseen = set(ids)
        while unseen:
            seed = min(unseen); stack, component = [seed], set()
            while stack:
                current = stack.pop()
                if current in component:
                    continue
                component.add(current); stack.extend(adjacency[current] - component)
            unseen -= component; components.append(sorted(component))
        # 容差中心稳定守卫：若传递链使某成员距中心超过ΔE2，将最远成员拆出复核。
        stable_groups: list[list[str]] = []
        for component in components:
            pending = list(component)
            while pending:
                center = tuple(sum(signatures[key][channel] for key in pending) / len(pending) for channel in range(3))
                distances = {key: math.dist(signatures[key], center) for key in pending}
                farthest = max(pending, key=lambda key: distances[key])
                if distances[farthest] <= COLOR_TOLERANCE_DELTA_E or len(pending) == 1:
                    break
                pending.remove(farthest); stable_groups.append([farthest])
            if pending:
                stable_groups.append(sorted(pending))
        centers: dict[int, tuple[float, float, float]] = {}
        for index, group in enumerate(stable_groups):
            centers[index] = tuple(sum(signatures[key][channel] for key in group) / len(group) for channel in range(3))
        # 按底色代表 L* 由浅到深排列；A为当前最浅组。
        ordered = sorted(range(len(stable_groups)), key=lambda index: (-centers[index][0], centers[index]))
        assigned: dict[str, BaseColorTolerance] = {}
        now = utcnow()
        for order_index, group_index in enumerate(ordered):
            group = stable_groups[group_index]; center = centers[group_index]
            label = f"底色容差组 {'ABCDEFGHIJ'[order_index] if order_index < 10 else order_index + 1}"
            group_id = "tol_" + hashlib.sha256(",".join(sorted(group)).encode("utf-8")).hexdigest()[:10]
            other_centers = [value for idx, value in centers.items() if idx != group_index]
            nearest_other = min(other_centers, key=lambda value: math.dist(center, value)) if other_centers else None
            for key in group:
                lab = signatures[key]; delta_e = math.dist(lab, center); delta_l = lab[0] - center[0]
                if nearest_other is None:
                    other_de, other_dl, relation = None, None, "single_group"
                else:
                    other_de = math.dist(lab, nearest_other); other_dl = lab[0] - nearest_other[0]
                    magnitude = abs(other_dl)
                    relation = "clear_depth_separate" if magnitude >= COLOR_TOLERANCE_DEPTH_CLEAR_MAX else ("transition_depth_3_to_4" if magnitude >= COLOR_TOLERANCE_DEPTH_BAND_MIN else "near_depth")
                assigned[key] = BaseColorTolerance(group_id=group_id, group_label=label, group_size=len(group), group_center_lab=[round(value, 4) for value in center], distance_to_center_delta_e=round(delta_e, 4), distance_to_center_delta_l=round(delta_l, 4), nearest_other_group_delta_e=round(other_de, 4) if other_de is not None else None, nearest_other_group_delta_l=round(other_dl, 4) if other_dl is not None else None, depth_relation=relation, generated_at=now)
        for item in records:
            if item.id in assigned:
                item.base_color_tolerance = assigned[item.id]; item.base_shade = None; self.repo.put("scan_cleanup", item, project_id=project_id)
        return [self.get(key) for key in ids]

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

    def judge_color_difference(self, cleanup_id: str, decision: str, *, actor: str, note: str = "") -> ScanCleanupRecord:
        """记录人工对单张大板“是否算色差板”的分类；系统不代替人作结论。"""
        record = self.get(cleanup_id)
        if record.status == "confirmed":
            raise Conflict("已确认的扫描清理资料不可改写")
        if record.status == "uploaded":
            raise Conflict("请先完成轮廓识别")
        if decision not in {"not_color_difference", "color_difference"}:
            raise InvalidGeometry("单板判定只能选择“算色差板”或“不算色差板”")
        record.color_difference_judgment = ColorDifferenceJudgment(status=decision, reviewed_by=actor, reviewed_at=utcnow(), note=note.strip()[:300])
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
        if record.base_color_tolerance is None:
            raise Conflict("系统恢复底色容差分组尚未生成，请先完成 Lab 底色分析")
        if record.color_difference_judgment.status == "unjudged":
            raise Conflict("尚未完成单板判定：请由人工选择这张大板算不算色差板")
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
        measured = record.lab_review.summary.get("surface_features")
        if not measured:
            raise Conflict("扫描实测表面参数尚未生成，请先重新执行 Lab 底色分析")
        measured_surface = SurfaceFeatures(**{key: measured[key] for key in ("mean_lab", "vein_angle_deg", "vein_strength", "color_variation", "source")})
        # 系统实测自动建立大板档案；人工只在“天然大板建档”里审核确认，不再手填参数。
        slab = SlabRevision(project_id=record.project_id, slab_id=f"scan-{record.id[-6:]}", label=record.label, outline=[Point(x=mm(x), y=mm(y)) for x, y in record.outline_mm], restrictions=restrictions, calibration={"pixels_per_mm_x": 1.0 / mm_x, "pixels_per_mm_y": 1.0 / mm_y, "origin_px": [origin_x, origin_y], "method": "manual"}, scan_artifact_id=record.original_artifact_id, scan_cleanup_id=record.id, surface=measured_surface, status=ApprovalStatus.DRAFT, confirmed_by=None, input_digest=record.original_sha256)
        self.repo.put("slab", slab, project_id=record.project_id)
        record.slab_revision_id = slab.id
        record.status = "confirmed"
        record.confirmed_by = actor
        record.confirmed_at = utcnow()
        record.lab_review.overlay_visible = False
        # 清理确认时即固定无标注取纹底图资产，使草案大板也能进入归档暂存并随时按需生成带标注 PNG。
        record.archive_base_sha256, _ = self.artifacts.put_bytes((directory / record.layers["final_effect_base"]).read_bytes())
        record = self._save(record)
        self._write_json(directory / "cleanup_manifest.json", {"schema": "naturestone.scan-cleanup.v2", "record": record.model_dump(mode="json"), "avoidance_zones": zones, "files": {key: {"relative_path": value, "bytes": (directory / value).stat().st_size} for key, value in record.layers.items()}})
        return record

    def _render_archive_display(self, record: ScanCleanupRecord, base_image: Image.Image, *, slab: SlabRevision | None = None) -> Image.Image:
        """在原尺寸透明清洗底图上合成展示标注，输出不透明RGBA归档图。"""
        size = (record.width_px, record.height_px)
        if base_image.mode != "RGBA" or base_image.size != size:
            raise Conflict("归档底图必须是与原始扫描同尺寸的RGBA图像")
        canvas = Image.alpha_composite(Image.new("RGBA", size, (20, 27, 24, 255)), base_image)
        scale = 4
        line_layer = Image.new("RGBA", (size[0] * scale, size[1] * scale), (0, 0, 0, 0))
        drawer = ImageDraw.Draw(line_layer)
        outline = [(float(x) * scale, float(y) * scale) for x, y in record.outline_px]
        if len(outline) >= 3:
            ring = outline + [outline[0]]
            drawer.line(ring, fill=(0, 75, 39, 235), width=11, joint="curve")
            drawer.line(ring, fill=(0, 230, 99, 255), width=6, joint="curve")
            # 5 mm轮廓内缩边界：由已确认毫米轮廓重新内缩，再映射回原始像素坐标。
            mm_x, mm_y = self._mm_per_px(record)
            origin_x = float(record.calibration["horizontal"]["origin_px"])
            origin_y = float(record.calibration["vertical"]["origin_px"])
            from .scan_measure import CONTOUR_INSET_MM, inset_usable_region
            usable_geometry = inset_usable_region(Polygon(record.outline_mm), CONTOUR_INSET_MM)
            usable_polygons = [usable_geometry] if usable_geometry.geom_type == "Polygon" else [part for part in getattr(usable_geometry, "geoms", []) if part.geom_type == "Polygon"]
            for polygon_part in usable_polygons:
                inner = [((x / mm_x + origin_x) * scale, (origin_y - y / mm_y) * scale) for x, y in list(polygon_part.exterior.coords)]
                drawer.line(inner, fill=(255, 166, 35, 255), width=6, joint="curve")
        lines_native = line_layer.resize(size, Image.Resampling.LANCZOS)
        canvas = Image.alpha_composite(canvas, lines_native)
        # 人工瑕疵笔画重新叠加；只使用人工保存的笔画，不把纹理或Lab候选当瑕疵。
        palette = defect_palette()
        strokes = Image.new("RGBA", size, (0, 0, 0, 0)); ink = ImageDraw.Draw(strokes)
        counts: dict[str, int] = {}
        for stroke in record.defects:
            counts[stroke.kind] = counts.get(stroke.kind, 0) + 1
            color = (*palette[stroke.kind]["rgb"], 235); points = [tuple(point) for point in stroke.points]; radius = stroke.width_px / 2.0
            if len(points) > 1:
                ink.line(points, fill=color, width=stroke.width_px, joint="curve")
            for x, y in (points if len(points) == 1 else (points[0], points[-1])):
                ink.ellipse((x - radius, y - radius, x + radius, y + radius), fill=color)
        canvas = Image.alpha_composite(canvas, strokes)
        # 实测量纲、面积、线型图例与人工瑕疵统计，直接印在展示图上。
        font_path = r"C:\Windows\Fonts\msyh.ttc"
        font = lambda px: ImageFont.truetype(font_path, px) if Path(font_path).exists() else ImageFont.load_default()
        title_font, detail_font = font(max(24, int(size[0] * 0.017))), font(max(17, int(size[0] * 0.0115)))
        measured = record.measurement
        display_width = slab.measured_width_um / 1000.0 if slab and slab.measured_width_um else float(measured["width_mm"])
        display_height = slab.measured_height_um / 1000.0 if slab and slab.measured_height_um else float(measured["height_mm"])
        title = f"{record.label}　外接尺寸 {display_width:.2f} × {display_height:.2f} mm"
        subtitle = f"绿线：真实轮廓　橙线：内缩 {record.contour_inset_mm:g} mm 可切割边界　板面净面积 {float(measured['area_m2']):.4f} m²"
        if counts:
            defect_line = "人工瑕疵：" + "、".join(f"{palette[kind]['label']} {number}笔" for kind, number in counts.items())
        else:
            defect_line = "人工瑕疵：无（人工空标记已复核）"
        # 说明只画在真实轮廓外接框之外的深色空白带，不能压到板面像素。
        outline_x = [float(p[0]) for p in record.outline_px]; outline_y = [float(p[1]) for p in record.outline_px]
        min_x, max_x, min_y, max_y = min(outline_x), max(outline_x), min(outline_y), max(outline_y)
        scratch = ImageDraw.Draw(canvas)
        pad_x, pad_y, gap = max(16, int(size[0] * 0.012)), max(9, int(size[1] * 0.007)), max(4, int(size[1] * 0.0035))
        sections = [(title, title_font, (116, 242, 168, 255)), (subtitle, detail_font, (255, 197, 100, 255)), (defect_line, detail_font, (255, 235, 230, 255))]
        boxes = [scratch.textbbox((0, 0), text, font=item_font) for text, item_font, _ in sections]; widths = [box[2] - box[0] for box in boxes]; heights = [box[3] - box[1] for box in boxes]
        horizontal_w, horizontal_h = max(widths) + pad_x * 2, sum(heights) + gap * 2 + pad_y * 2; edge = max(6, int(size[0] * 0.004))
        if edge + horizontal_h + edge <= min_y and horizontal_w + edge * 2 <= size[0]:
            # 顶部黑边足够：保持清晰的大字号横排。
            left, top = edge + 4, edge + 3
            header = Image.new("RGBA", size, (0, 0, 0, 0)); ImageDraw.Draw(header).rounded_rectangle((left, top, left + horizontal_w, top + horizontal_h), radius=max(8, int(size[0] * 0.006)), fill=(12, 18, 16, 224))
            canvas = Image.alpha_composite(canvas, header); draw = ImageDraw.Draw(canvas); x, y = left + pad_x, top + pad_y
            for index, (text, item_font, color) in enumerate(sections):
                draw.text((x, y), text, font=item_font, fill=color); y += heights[index] + gap
        else:
            # 顶部余量不足（如200号板仅44 px）：在右侧真实轮廓外的黑色竖带内自动换行。
            right_margin = size[0] - max_x; left_margin = min_x
            if right_margin >= 96:
                panel_left, band_width = int(math.ceil(max_x)) + edge, int(math.floor(right_margin)) - edge * 2
            elif left_margin >= 96:
                panel_left, band_width = edge, int(math.floor(left_margin)) - edge * 2
            else:
                # 极窄通用保底：选择较宽侧全高条带，用更小字号。
                panel_left, band_width = (int(math.ceil(max_x)) + edge, max(80, int(size[0] - max_x) - edge * 2)) if right_margin >= left_margin else (edge, max(80, int(left_margin) - edge * 2))
            compact = band_width < 180
            side_title_font = font(max(18, int(size[0] * (0.0095 if compact else 0.013))))
            side_detail_font = font(max(14, int(size[0] * (0.0075 if compact else 0.010))))
            side_pad = max(7, int(size[0] * (0.004 if compact else 0.008))); content_width = max(60, band_width - side_pad * 2)

            def wrap_chars(text_value: str, item_font: ImageFont.ImageFont) -> list[str]:
                rows: list[str] = []
                for paragraph in text_value.split("\n"):
                    current = ""
                    for token in paragraph.replace("　", " ").split():
                        candidate = (current + " " + token).strip()
                        if scratch.textlength(candidate, font=item_font) <= content_width:
                            current = candidate
                        else:
                            if current:
                                rows.append(current.rstrip()); current = ""
                            # 单个词仍超宽时按字符拆行，数字和单位尽量保持在同一行。
                            for char in token:
                                if current and scratch.textlength(current + char, font=item_font) > content_width:
                                    rows.append(current); current = char
                                else:
                                    current += char
                    if current:
                        rows.append(current.rstrip())
                return [row for row in rows if row]

            side_sections = [(wrap_chars(title, side_title_font), side_title_font, (116, 242, 168, 255)), (wrap_chars(subtitle, side_detail_font), side_detail_font, (255, 197, 100, 255)), (wrap_chars(defect_line, side_detail_font), side_detail_font, (255, 235, 230, 255))]
            side_gap = max(5, int(size[1] * 0.004)); sample_bbox = scratch.textbbox((0, 0), "国Ag", font=side_detail_font); detail_step = max(16, int((sample_bbox[3] - sample_bbox[1]) * 1.38)); title_sample = scratch.textbbox((0, 0), "国Ag", font=side_title_font); title_step = max(20, int((title_sample[3] - title_sample[1]) * 1.32))
            total_side_h = side_pad * 2 + sum((title_step if item_font is side_title_font else detail_step) * len(rows) for rows, item_font, _ in side_sections) + side_gap * 2
            panel_top = max(edge, min(int(size[1] * 0.08), size[1] - edge - total_side_h)); panel_width = min(band_width, content_width + side_pad * 2)
            header = Image.new("RGBA", size, (0, 0, 0, 0)); ImageDraw.Draw(header).rounded_rectangle((panel_left, panel_top, panel_left + panel_width, panel_top + total_side_h), radius=max(7, int(size[0] * 0.005)), fill=(12, 18, 16, 230)); canvas = Image.alpha_composite(canvas, header); draw = ImageDraw.Draw(canvas); y = panel_top + side_pad
            for section_index, (rows, item_font, color) in enumerate(side_sections):
                step = title_step if item_font is side_title_font else detail_step
                for row in rows:
                    draw.text((panel_left + side_pad, y), row, font=item_font, fill=color); y += step
                if section_index < len(side_sections) - 1:
                    y += side_gap
        return canvas.convert("RGBA")

    def archive_confirmed_slab(self, slab_id: str) -> Path | None:
        """审核通过后只归档按组、按板号命名的最终无叠色PNG，并删除该板过程目录。

        图片库结构：`data/cleanups/<材质>/<A组|B组>/<板号>.png`。数据库仍保留
        结构化实测参数、人工判断和避让记录；图片库中不保留测量、掩膜、笔画或JSON。
        """
        slab = self.repo.get("slab", SlabRevision, slab_id)
        if not slab or not slab.scan_cleanup_id:
            return None
        if slab.status != ApprovalStatus.CONFIRMED:
            raise Conflict("大板尚未审核通过，不能进入最终图片库")
        record = self.get(slab.scan_cleanup_id)
        if record.status != "confirmed" or record.slab_revision_id != slab.id:
            raise Conflict("大板与扫描清理确认版本不一致，不能归档")
        existing = record.layers.get("final_effect_base", "")
        existing_path = Path(existing)
        if existing_path.is_absolute() and existing_path.is_file():
            return existing_path
        source_directory = self._dir(record.id).resolve()
        if self.root.resolve() not in source_directory.parents:
            raise Conflict("清理过程目录不在受控存储空间")
        source = source_directory / existing
        if not source.is_file():
            raise NotFound("未找到待归档的最终无叠色清洗图")
        with Image.open(source) as image:
            if image.mode != "RGBA" or image.size != (record.width_px, record.height_px):
                raise Conflict("最终清洗图通道或像素尺寸异常，不能归档")
            display_image = self._render_archive_display(record, image.copy())
        raw_digest, _ = self.artifacts.put_bytes(source.read_bytes())
        record.archive_base_sha256 = raw_digest
        # 材质从“板号 · 材质”标签读取；容差组A/B是当前人工确认后的系统分组。
        label_parts = [part.strip() for part in record.label.split("·", 1)]
        material = label_parts[1] if len(label_parts) == 2 and label_parts[1] else "未分类"
        slab_number = label_parts[0] if label_parts[0] else record.id[-6:]
        if any(char in material for char in '<>:"/\\|?*') or any(char in slab_number for char in '<>:"/\\|?*'):
            raise Conflict("材质或板号包含不能用于归档文件名的字符")
        tolerance = record.base_color_tolerance
        if tolerance is None:
            raise Conflict("系统底色容差分组尚未生成，不能归档")
        # 板号/材质未按“板号 · 材质”标注时不强制创建“未分类”目录；保留内容寻址底图，展示图按需在内存生成。
        if material == "未分类":
            record.layers = {}
            record.archive_image_path = None
            self._save(record)
            shutil.rmtree(source_directory)
            return None
        group_name = tolerance.group_label.rsplit(" ", 1)[-1].strip()
        archive_directory = self.root.parent / "cleanups" / material / f"{group_name}组"
        archive_directory.mkdir(parents=True, exist_ok=True)
        destination = archive_directory / f"{slab_number}.png"
        self._write_png(destination, display_image)
        # 图片库中只保留这一张带轮廓、内缩、瑕疵和尺寸的展示图。
        record.layers = {"final_effect_base": str(destination.resolve())}
        record.archive_image_path = str(destination.resolve())
        self._save(record)
        shutil.rmtree(source_directory)
        return destination

    def refresh_archive_display(self, slab_id: str) -> Path | None:
        """用数据库保存的无标注RGBA底图，按人工校正后的实测参数重绘最终归档图。"""
        slab = self.repo.get("slab", SlabRevision, slab_id)
        if not slab or not slab.scan_cleanup_id:
            raise NotFound("未找到扫描实测大板")
        record = self.get(slab.scan_cleanup_id)
        if not record.archive_base_sha256:
            raise Conflict("该档案缺少取纹底图资产，不能重绘归档图")
        raw = Image.open(io.BytesIO(self.artifacts.read(record.archive_base_sha256))).convert("RGBA")
        destination_value = record.archive_image_path or record.layers.get("final_effect_base", "")
        if not destination_value:
            return None
        destination = Path(destination_value)
        if not destination.is_absolute():
            raise Conflict("归档图片路径无效，不能重绘")
        archive_root = (self.root.parent / "cleanups").resolve()
        try:
            destination.resolve().relative_to(archive_root)
        except ValueError as exc:
            raise Conflict("归档图片不在受控图片库内，不能重绘") from exc
        # 用户移动或清理归档库后，不在后台重新制造目录；界面与导出改为按需内存渲染。
        if not destination.parent.is_dir():
            return destination
        rendered = self._render_archive_display(record, raw, slab=slab)
        self._write_png(destination, rendered)
        self._save(record)
        return destination

    def render_archive_png(self, slab_id: str) -> bytes:
        """按当前实测参数从内容寻址底图按需生成最新归档 PNG，不写入任何目录。"""
        slab = self.repo.get("slab", SlabRevision, slab_id)
        if not slab or not slab.scan_cleanup_id:
            raise NotFound("未找到扫描实测大板")
        record = self.get(slab.scan_cleanup_id)
        if not record.archive_base_sha256:
            self._ensure_archive_base(record)
        raw = Image.open(io.BytesIO(self.artifacts.read(record.archive_base_sha256))).convert("RGBA")
        return self._png_bytes(self._render_archive_display(record, raw, slab=slab))

    def _ensure_archive_base(self, record: ScanCleanupRecord) -> None:
        """为升级前已确认但尚未进入审核归档的档案惰性固定无标注底图资产。"""
        relative = record.layers.get("final_effect_base", "")
        if record.status != "confirmed" or not relative or Path(relative).is_absolute():
            raise Conflict("该档案缺少取纹底图资产，不能生成归档图")
        source = self._dir(record.id) / relative
        if not source.is_file():
            raise Conflict("该档案缺少取纹底图资产，不能生成归档图")
        record.archive_base_sha256, _ = self.artifacts.put_bytes(source.read_bytes())
        self._save(record)

    def export_archive_image(self, slab_id: str, directory: str, filename: str) -> Path:
        """将最新带标注归档图保存到用户指定的位置；允许自动创建新文件夹。"""
        rendered = self.render_archive_png(slab_id)
        directory_text = directory.strip()
        if not directory_text:
            raise InvalidGeometry("请填写保存位置")
        folder = Path(directory_text).expanduser()
        if not folder.is_absolute():
            raise InvalidGeometry("保存位置需要填写完整文件夹路径，例如 C:\\Users\\你\\Desktop\\大板归档")
        clean_name = filename.strip()
        if not clean_name or Path(clean_name).name != clean_name or any(char in clean_name for char in '<>:"/\\|?*'):
            raise InvalidGeometry("文件名不能包含路径分隔符或非法字符")
        if not clean_name.lower().endswith(".png"):
            clean_name += ".png"
        folder.mkdir(parents=True, exist_ok=True)
        destination = folder / clean_name
        self._write_bytes(destination, rendered)
        return destination.resolve()

    def reopen_archived(self, cleanup_id: str, *, actor: str) -> ScanCleanupRecord:
        """重新打开已归档大板，恢复可编辑工作区并重置人工判定；旧归档图保留到重新确认覆盖。"""
        record = self.get(cleanup_id)
        if record.status != "confirmed":
            raise Conflict("只有已确认归档的大板才需要重新打开")
        if not record.archive_base_sha256:
            raise Conflict("缺少无标注归档底图资产，无法重新打开")
        directory = self._dir(record.id); directory.mkdir(parents=True, exist_ok=True)
        suffix = Path(record.original_filename).suffix.lower()
        if record.original_media_type == "image/tiff":
            if suffix not in {".tif", ".tiff"}:
                suffix = ".tiff"
        elif suffix not in {".jpg", ".jpeg", ".png"}:
            suffix = ".png" if record.original_media_type == "image/png" else ".jpg"
        original_relative = f"original/{record.id}{suffix}"; self._write_bytes(directory / original_relative, self.artifacts.read(record.original_sha256))
        layers_dir = directory / "layers"; layers_dir.mkdir(parents=True, exist_ok=True)
        raw_bytes = self.artifacts.read(record.archive_base_sha256); raw = Image.open(io.BytesIO(raw_bytes)).convert("RGBA"); raw.load()
        self._write_bytes(layers_dir / "final_effect_base.png", raw_bytes)
        # 供人工重新标注的干净轮廓图：无旧笔画、无尺寸说明、无Lab叠色。
        review = Image.alpha_composite(Image.new("RGBA", raw.size, (20, 27, 24, 255)), raw); scale = 4; hi = Image.new("RGBA", (raw.width * scale, raw.height * scale), (0, 0, 0, 0)); draw = ImageDraw.Draw(hi); points = [(float(x) * scale, float(y) * scale) for x, y in record.outline_px]; ring = points + [points[0]]
        draw.line(ring, fill=(0, 75, 39, 235), width=11, joint="curve"); draw.line(ring, fill=(0, 230, 99, 255), width=6, joint="curve")
        mm_x, mm_y = self._mm_per_px(record); origin_x = float(record.calibration["horizontal"]["origin_px"]); origin_y = float(record.calibration["vertical"]["origin_px"])
        from .scan_measure import CONTOUR_INSET_MM, inset_usable_region
        usable_geo = inset_usable_region(Polygon(record.outline_mm), CONTOUR_INSET_MM); usable_polys = [usable_geo] if usable_geo.geom_type == "Polygon" else [p for p in getattr(usable_geo, "geoms", []) if p.geom_type == "Polygon"]
        for part in usable_polys:
            inner = [((x / mm_x + origin_x) * scale, (origin_y - y / mm_y) * scale) for x, y in list(part.exterior.coords)]; draw.line(inner, fill=(255, 166, 35, 255), width=6, joint="curve")
        review = Image.alpha_composite(review, hi.resize(raw.size, Image.Resampling.LANCZOS)); self._write_png(layers_dir / "contour_overlay.png", review.convert("RGB"))
        # 重建轮廓及5 mm可用区掩膜，供重新确认时校验。
        ss = 4; contour_hi = Image.new("L", (raw.width * ss, raw.height * ss), 0); ImageDraw.Draw(contour_hi).polygon([(float(x) * ss, float(y) * ss) for x, y in record.outline_px], fill=255); self._write_png(layers_dir / "contour_mask.png", contour_hi.resize(raw.size, Image.Resampling.LANCZOS))
        usable_hi = Image.new("L", (raw.width * ss, raw.height * ss), 0); usable_draw = ImageDraw.Draw(usable_hi)
        for part in usable_polys:
            usable_draw.polygon([((x / mm_x + origin_x) * ss, (origin_y - y / mm_y) * ss) for x, y in list(part.exterior.coords)], fill=255)
        self._write_png(layers_dir / "usable_mask.png", usable_hi.resize(raw.size, Image.Resampling.LANCZOS))
        record.layers = {"original": original_relative, "contour_overlay": "layers/contour_overlay.png", "contour_mask": "layers/contour_mask.png", "usable_mask": "layers/usable_mask.png", "final_effect_base": "layers/final_effect_base.png"}
        old_slab_id = record.slab_revision_id
        if old_slab_id:
            self.repo.delete("slab", old_slab_id)
        record.slab_revision_id = None; record.status = "contour_ready"; record.confirmed_by = None; record.confirmed_at = None
        record.lab_review = LabReview(status="candidate", sensitivity=record.lab_review.sensitivity, analysis_round=record.lab_review.analysis_round, overlay_visible=True)
        record.color_difference_judgment = ColorDifferenceJudgment()
        self._save(record)
        return self.analyze_lab(record.id, sensitivity=record.lab_review.sensitivity, actor=actor)

    def reset_project_cleanups(self, project_id: str, *, actor: str) -> dict[str, Any]:
        """一键清空当前项目全部扫描判定、瑕疵、归档图及派生大板；桌面原始图片不动。"""
        records = self.list(project_id); archive_files: set[Path] = set(); removed_slabs = 0; removed_artifacts = 0
        artifact_ids = {r.original_artifact_id for r in records if r.original_artifact_id}
        for record in records:
            if record.slab_revision_id:
                self.repo.get("slab", SlabRevision, record.slab_revision_id) and self.repo.delete("slab", record.slab_revision_id); removed_slabs += 1
            for candidate in (record.archive_image_path, record.layers.get("final_effect_base")):
                if candidate and Path(candidate).is_absolute(): archive_files.add(Path(candidate))
            directory = self._dir(record.id)
            if directory.exists(): shutil.rmtree(directory)
            self.repo.delete("scan_cleanup", record.id)
        for artifact_id in artifact_ids:
            if self.repo.get("artifact", Artifact, artifact_id): self.repo.delete("artifact", artifact_id); removed_artifacts += 1
        # 大板被清除后，本项目未定稿/历史方案及导出索引也不再成立。
        from ..domain.models import ExportBundle, LayoutPlan
        removed_plans = len(self.repo.list("plan", LayoutPlan, project_id=project_id)); removed_exports = len(self.repo.list("export", ExportBundle, project_id=project_id))
        for plan in self.repo.list("plan", LayoutPlan, project_id=project_id): self.repo.delete("plan", plan.id)
        for bundle in self.repo.list("export", ExportBundle, project_id=project_id): self.repo.delete("export", bundle.id)
        for path in archive_files:
            if path.is_file(): path.unlink()
        # 删除不再被任何记录引用的扫描原件/无标注底图内容文件。
        remaining_records = self.list(project_id); referenced_digests = {r.archive_base_sha256 for r in remaining_records if r.archive_base_sha256}
        remaining_artifacts = self.repo.list("artifact", Artifact); remaining_artifact_digests = {a.sha256 for a in remaining_artifacts}; referenced_digests |= remaining_artifact_digests
        for record in records:
            for digest in (record.original_sha256, record.archive_base_sha256):
                if digest and digest not in referenced_digests:
                    blob = self.artifacts.path_for(digest)
                    if blob.is_file(): blob.unlink()
        # 清理变空的材质/分组目录；保留data/cleanups根供下次重新上传。
        archive_root = self.root.parent / "cleanups"
        if archive_root.exists():
            for directory in sorted([p for p in archive_root.rglob("*") if p.is_dir()], key=lambda p: len(p.parts), reverse=True):
                if not any(directory.iterdir()): directory.rmdir()
        if self.root.exists():
            for directory in sorted([p for p in self.root.rglob("*") if p.is_dir()], key=lambda p: len(p.parts), reverse=True):
                if not any(directory.iterdir()): directory.rmdir()
            if not any(self.root.iterdir()): self.root.rmdir()
        return {"cleared_boards": len(records), "removed_slabs": removed_slabs, "removed_plans": removed_plans, "removed_exports": removed_exports, "removed_artifacts": removed_artifacts, "actor": actor}

    def layer_path(self, cleanup_id: str, layer: str) -> tuple[Path, str]:
        record = self.get(cleanup_id)
        relative = record.layers.get(layer)
        if not relative:
            raise NotFound("未找到该清理图层")
        archived = Path(relative)
        if layer == "final_effect_base" and archived.is_absolute():
            if not archived.is_file():
                raise NotFound("已归档的大板图片不存在")
            return archived, "image/png"
        path = (self._dir(record.id) / relative).resolve()
        if self._dir(record.id).resolve() not in path.parents or not path.is_file():
            raise NotFound("图层文件不存在")
        if layer == "original":
            media = record.original_media_type or "application/octet-stream"
        else:
            media = "application/json" if path.suffix == ".json" else "image/png"
        return path, media

    def storage_directory_label(self, cleanup_id: str) -> str:
        self.get(cleanup_id)
        return f"scan_cleanups/{cleanup_id}"
