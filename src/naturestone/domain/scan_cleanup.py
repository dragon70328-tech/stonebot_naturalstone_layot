"""排板前的大板扫描清理资料。

原图以原始字节和原始像素尺寸保存；轮廓、人工瑕疵与 Lab 底色候选都作为
独立图层记录，任何复核用的半透明颜色都不写回原图或最终取纹底图。
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from .models import Record, new_id, utcnow


DefectKind = Literal["crack", "hole", "discoloration", "edge_damage"]
CleanupStatus = Literal["uploaded", "contour_ready", "confirmed"]
LabReviewStatus = Literal["pending", "candidate", "confirmed", "rejected"]
ColorDifferenceStatus = Literal["unjudged", "not_color_difference", "color_difference"]

BASE_SHADE_SCALE_ID = "white_marble_base_depth_10_v1"
COLOR_TOLERANCE_DELTA_E = 2.0
COLOR_TOLERANCE_DEPTH_BAND_MIN = 3.0
COLOR_TOLERANCE_DEPTH_CLEAR_MAX = 4.0
BASE_SHADE_LABELS: dict[int, str] = {
    1: "极浅", 2: "很浅", 3: "浅亮", 4: "较浅", 5: "中浅",
    6: "中等", 7: "中深", 8: "较深", 9: "很深", 10: "深",
}


def defect_palette() -> dict[str, dict[str, Any]]:
    """人工瑕疵标记笔；颜色与用途固定，便于审计同一图层。"""
    return {
        "crack": {"label": "裂纹", "color_hex": "#EF4444", "rgb": (239, 68, 68)},
        "hole": {"label": "孔洞", "color_hex": "#84CC16", "rgb": (132, 204, 22)},
        "discoloration": {"label": "色斑 / 污染", "color_hex": "#F97316", "rgb": (249, 115, 22)},
        "edge_damage": {"label": "崩边 / 边损", "color_hex": "#8B5CF6", "rgb": (139, 92, 246)},
    }


LAB_TONE_CLASSES: dict[int, dict[str, Any]] = {
    1: {"key": "lighter", "label": "底色偏浅", "rgb": (251, 191, 36), "alpha": 104},
    2: {"key": "darker", "label": "底色偏深", "rgb": (79, 70, 229), "alpha": 108},
}


class InkStroke(Record):
    """人工标记笔的一笔，全部坐标保存在原始扫描图的像素坐标系。"""

    id: str = Field(default_factory=lambda: new_id("ink"))
    kind: DefectKind
    color_hex: str
    width_px: int = Field(ge=2, le=200)
    points: list[list[float]] = Field(min_length=1)
    note: str = ""
    created_by: str = "local"
    created_at: Any = Field(default_factory=utcnow)


class LabReview(Record):
    """Lab 底色候选的分析与人工判断记录。"""

    status: LabReviewStatus = "pending"
    sensitivity: float = Field(default=1.0, ge=0.2, le=3.0)
    analysis_round: int = 0
    overlay_visible: bool = False
    reviewed_by: str | None = None
    reviewed_at: Any = None
    summary: dict[str, Any] = Field(default_factory=dict)


class ColorDifferenceJudgment(Record):
    """人工对单张大板的最终分类：是否算作需要单独归类的色差板。"""

    status: ColorDifferenceStatus = "unjudged"
    reviewed_by: str | None = None
    reviewed_at: Any = None
    note: str = ""


class BaseShadeGrade(Record):
    """系统由剔除纹理后的底色 L* 自动生成的十档深浅参数，不允许人工改写。"""

    scale_id: str = BASE_SHADE_SCALE_ID
    scale_description: str = "浅色天然石材底色深浅十档：1档最浅，10档最深；每档宽度1.2个L*单位，覆盖L*88～100"
    grade: int = Field(ge=1, le=10)
    grade_label: str
    group_key: str
    score_l: float = Field(ge=0, le=100)
    basis: str = "confident recovered base L* median after texture removal"
    generated_at: Any = Field(default_factory=utcnow)


class BaseColorTolerance(Record):
    """系统按恢复底色 Lab 的行业容差自动生成的分组判定，不替代人工验收。"""

    metric: str = "CIE76_DELTA_E_AB"
    accept_delta_e: float = COLOR_TOLERANCE_DELTA_E
    depth_band_min_delta_l: float = COLOR_TOLERANCE_DEPTH_BAND_MIN
    depth_clear_delta_l: float = COLOR_TOLERANCE_DEPTH_CLEAR_MAX
    group_id: str
    group_label: str
    group_size: int = Field(ge=1)
    group_center_lab: list[float] = Field(min_length=3, max_length=3)
    distance_to_center_delta_e: float = Field(ge=0)
    distance_to_center_delta_l: float
    nearest_other_group_delta_e: float | None = Field(default=None, ge=0)
    nearest_other_group_delta_l: float | None = None
    depth_relation: Literal["single_group", "near_depth", "transition_depth_3_to_4", "clear_depth_separate"]
    algorithm_version: str = "lab-tolerance-groups-dE2-dL3-4-v1"
    generated_at: Any = Field(default_factory=utcnow)


class ScanCleanupRecord(Record):
    id: str = Field(default_factory=lambda: new_id("cln"))
    project_id: str
    label: str
    original_filename: str
    original_artifact_id: str | None = None
    original_sha256: str
    original_media_type: str
    width_px: int
    height_px: int
    status: CleanupStatus = "uploaded"
    calibration: dict[str, Any] = Field(default_factory=dict)
    measurement: dict[str, Any] = Field(default_factory=dict)
    outline_px: list[list[float]] = Field(default_factory=list)
    outline_mm: list[list[float]] = Field(default_factory=list)
    usable_area_m2: float | None = None
    contour_inset_mm: float = 5.0
    lab_review: LabReview = Field(default_factory=LabReview)
    base_shade: BaseShadeGrade | None = None
    base_color_tolerance: BaseColorTolerance | None = None
    color_difference_judgment: ColorDifferenceJudgment = Field(default_factory=ColorDifferenceJudgment)
    defects: list[InkStroke] = Field(default_factory=list)
    layers: dict[str, str] = Field(default_factory=dict)
    archive_base_sha256: str | None = None
    archive_image_path: str | None = None
    slab_revision_id: str | None = None
    created_by: str = "local"
    created_at: Any = Field(default_factory=utcnow)
    updated_at: Any = Field(default_factory=utcnow)
    confirmed_by: str | None = None
    confirmed_at: Any = None
