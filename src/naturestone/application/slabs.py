from __future__ import annotations

from typing import Literal

from ..domain.errors import Conflict, InvalidGeometry, NotFound
from ..domain.geometry import mm, normalize, polygon
from ..domain.models import (
    ApprovalStatus,
    Calibration,
    Point,
    Restriction,
    SlabRevision,
    SurfaceFeatures,
)
from ..infrastructure.repository import Repository


class SlabService:
    def __init__(self, repo: Repository):
        self.repo = repo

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
        return slab

    def get(self, slab_revision_id: str) -> SlabRevision:
        slab = self.repo.get("slab", SlabRevision, slab_revision_id)
        if not slab:
            raise NotFound("未找到大板版本")
        return slab

