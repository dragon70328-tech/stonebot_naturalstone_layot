from __future__ import annotations

from typing import Callable, Literal

from ..domain.errors import Conflict, InvalidGeometry, NotFound
from ..domain.geometry import mm, normalize, polygon
from ..domain.models import (
    ApprovalStatus,
    Calibration,
    Point,
    Restriction,
    SlabRevision,
    SurfaceFeatures,
    utcnow,
)
from ..infrastructure.repository import Repository


class SlabService:
    def __init__(self, repo: Repository, *, on_confirmed: Callable[[str], object] | None = None):
        self.repo = repo
        self.on_confirmed = on_confirmed

    def create_draft(
        self,
        project_id: str,
        label: str,
        width_mm: float,
        height_mm: float,
        *,
        outline_mm: list[tuple[float, float]] | None = None,
        scan_artifact_id: str | None = None,
        calibration: Calibration | None = None,
        surface: SurfaceFeatures | None = None,
    ) -> SlabRevision:
        if width_mm <= 0 or height_mm <= 0 or width_mm > 10_000 or height_mm > 10_000:
            raise InvalidGeometry("大板尺寸应在 0 到 10000 mm 之间")
        raw = outline_mm or [(0, 0), (width_mm, 0), (width_mm, height_mm), (0, height_mm)]
        outline = normalize([Point(x=mm(x), y=mm(y)) for x, y in raw])
        polygon(outline)
        existing = self.repo.list("slab", SlabRevision, project_id=project_id)
        slab_id = f"slb_{len(existing) + 1:04d}"
        slab = SlabRevision(project_id=project_id, slab_id=slab_id, label=label, outline=outline, scan_artifact_id=scan_artifact_id, calibration=calibration or Calibration(), surface=surface or SurfaceFeatures(), status=ApprovalStatus.DRAFT)
        self.repo.put("slab", slab)
        return slab

    def add_restriction(self, slab_revision_id: str, kind: str, outline_mm: list[tuple[float, float]], note: str = "") -> Restriction:
        slab = self.get(slab_revision_id)
        if slab.status == ApprovalStatus.CONFIRMED:
            raise Conflict("已确认大板不可直接修改，请创建新版本")
        points = [Point(x=mm(x), y=mm(y)) for x, y in outline_mm]
        polygon(points)
        region = Restriction(kind=kind, outline=points, note=note)
        slab.restrictions.append(region)
        self.repo.put("slab", slab)
        return region

    def confirm_restriction(self, slab_revision_id: str, region_id: str, actor: str) -> Restriction:
        slab = self.get(slab_revision_id)
        region = next((r for r in slab.restrictions if r.id == region_id), None)
        if not region:
            raise NotFound("未找到大板限制区")
        region.status = ApprovalStatus.CONFIRMED
        region.note = (region.note + f" · 由 {actor} 确认").strip(" ·")
        self.repo.put("slab", slab)
        return region

    def set_calibration(self, slab_revision_id: str, calibration: Calibration) -> SlabRevision:
        slab = self.get(slab_revision_id)
        if slab.status == ApprovalStatus.CONFIRMED:
            raise Conflict("已确认大板不可直接修改，请创建新版本")
        if calibration.method != "uncalibrated" and (calibration.pixels_per_mm_x <= 0 or calibration.pixels_per_mm_y <= 0):
            raise InvalidGeometry("标定比例必须大于零")
        slab.calibration = calibration
        self.repo.put("slab", slab)
        return slab

    def confirm(self, slab_revision_id: str, actor: str) -> SlabRevision:
        slab = self.get(slab_revision_id)
        if slab.status == ApprovalStatus.CONFIRMED:
            return slab
        if not slab.calibration.usable:
            raise Conflict("大板尚未完成可靠标定，不能用于毫米排板")
        polygon(slab.outline)
        for region in slab.restrictions:
            polygon(region.outline)
        slab.status = ApprovalStatus.CONFIRMED
        slab.confirmed_by = actor
        self.repo.put("slab", slab)
        if self.on_confirmed is not None:
            self.on_confirmed(slab.id)
        return slab

    def correct_measured(self, slab_revision_id: str, *, width_mm: float, height_mm: float, mean_lab: list[float], vein_angle_deg: float, vein_strength: float, color_variation: float, actor: str, note: str = "") -> SlabRevision:
        """人工校正实测参数；用于纠正自动识别偏差，并记录修订人和时间。"""
        slab = self.get(slab_revision_id)
        if not (50.0 <= width_mm <= 10_000.0 and 50.0 <= height_mm <= 10_000.0):
            raise InvalidGeometry("实测宽高应在50到10000 mm之间")
        if len(mean_lab) != 3 or not (0.0 <= float(mean_lab[0]) <= 100.0) or not (-128.0 <= float(mean_lab[1]) <= 127.0) or not (-128.0 <= float(mean_lab[2]) <= 127.0):
            raise InvalidGeometry("Lab颜色参数超出有效范围")
        if not (-180.0 <= vein_angle_deg <= 180.0):
            raise InvalidGeometry("纹理角度应在-180到180度之间")
        if not (0.0 <= vein_strength <= 1.0) or not (0.0 <= color_variation <= 1.0):
            raise InvalidGeometry("纹理强度和底色波动应在0到1之间")
        shape = polygon(slab.outline); min_x, min_y, max_x, max_y = shape.bounds
        old_width, old_height = max_x - min_x, max_y - min_y
        if old_width <= 0 or old_height <= 0:
            raise InvalidGeometry("大板轮廓尺寸无效")
        target_width, target_height = int(round(width_mm * 1000)), int(round(height_mm * 1000))
        scale_x, scale_y = target_width / old_width, target_height / old_height

        def adjust(points):
            return [Point(x=int(round(min_x + (point.x - min_x) * scale_x)), y=int(round(min_y + (point.y - min_y) * scale_y))) for point in points]

        # 轮廓与限制区处于同一毫米坐标系，一起按外接边界缩放，避让区随板同步校正。
        slab.outline = adjust(slab.outline)
        for region in slab.restrictions:
            region.outline = adjust(region.outline)
        slab.measured_width_um, slab.measured_height_um = target_width, target_height
        slab.surface = SurfaceFeatures(mean_lab=[float(v) for v in mean_lab], vein_angle_deg=float(vein_angle_deg), vein_strength=float(vein_strength), color_variation=float(color_variation), source="measured")
        slab.corrected_by, slab.corrected_at, slab.correction_note = actor, utcnow(), note.strip()[:300]
        self.repo.put("slab", slab)
        return slab

    def get(self, slab_revision_id: str) -> SlabRevision:
        slab = self.repo.get("slab", SlabRevision, slab_revision_id)
        if not slab:
            raise NotFound("未找到大板版本")
        return slab

