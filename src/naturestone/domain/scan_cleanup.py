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


def defect_palette() -> dict[str, dict[str, Any]]:
    """人工瑕疵标记笔；颜色与用途固定，便于审计同一图层。"""
    return {
        "crack": {"label": "裂纹", "color_hex": "#EF4444", "rgb": (239, 68, 68)},
        "hole": {"label": "孔洞", "color_hex": "#84CC16", "rgb": (132, 204, 22)},
        "discoloration": {"label": "色斑 / 污染", "color_hex": "#F97316", "rgb": (249, 115, 22)},
        "edge_damage": {"label": "崩边 / 边损", "color_hex": "#8B5CF6", "rgb": (139, 92, 246)},
    }


LAB_TONE_CLASSES: dict[int, dict[str, Any]] = {
    1: {"key": "lighter", "label": "底色偏亮", "rgb": (251, 191, 36), "alpha": 104},
    2: {"key": "darker", "label": "底色偏暗", "rgb": (79, 70, 229), "alpha": 108},
    3: {"key": "warmer", "label": "底色偏暖", "rgb": (236, 72, 153), "alpha": 100},
    4: {"key": "cooler", "label": "底色偏冷", "rgb": (14, 165, 233), "alpha": 100},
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
    defects: list[InkStroke] = Field(default_factory=list)
    layers: dict[str, str] = Field(default_factory=dict)
    slab_revision_id: str | None = None
    created_by: str = "local"
    created_at: Any = Field(default_factory=utcnow)
    updated_at: Any = Field(default_factory=utcnow)
    confirmed_by: str | None = None
    confirmed_at: Any = None
