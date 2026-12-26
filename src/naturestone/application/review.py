from __future__ import annotations

import io
import math
from pathlib import Path
from typing import Literal

import ezdxf
import pymupdf as fitz
from ezdxf import DXFError

from ..domain.errors import Conflict, InvalidGeometry, NotFound
from ..domain.geometry import mm, normalize, polygon
from ..domain.models import (
    ApprovalStatus,
    Artifact,
    EvidenceRef,
    Finding,
    PartRevision,
    Point,
    VisualObservation,
)
from ..infrastructure.repository import ArtifactStore, Repository
from .dxf_audit import flatten_entities


RULE_CURVE = "geometry.unsupported-curve"
RULE_OPEN = "geometry.open-contour"
RULE_AREA = "geometry.invalid-outline"


class ReviewService:
    def __init__(self, repo: Repository, artifacts: ArtifactStore):
        self.repo = repo
        self.artifacts = artifacts

    def save_original(self, project_id: str, filename: str, data: bytes, kind: Literal["drawing", "scan", "reference"]) -> Artifact:
        if len(data) > 50 * 1024 * 1024:
            raise InvalidGeometry("文件超过 50 MB 限制")
        digest, size = self.artifacts.put_bytes(data)
        ext = Path(filename).suffix.lower()
        media = {".pdf": "application/pdf", ".dxf": "application/dxf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(ext, "application/octet-stream")
        if kind in {"scan", "reference"} and not media.startswith("image/"):
            raise InvalidGeometry("扫描图和效果参考必须是 PNG 或 JPEG")
        artifact = Artifact(project_id=project_id, kind=kind, filename=Path(filename).name, sha256=digest, media_type=media, size_bytes=size)
        self.repo.put("artifact", artifact)
        return artifact

    def intake_dxf(self, project_id: str, artifact: Artifact) -> list[PartRevision]:
        if artifact.media_type != "application/dxf":
            raise InvalidGeometry("DXF 接收需要 .dxf 文件")
        try:
            doc = ezdxf.read(io.StringIO(self.artifacts.read(artifact.sha256).decode("utf-8", errors="strict")))
        except (DXFError, UnicodeError) as exc:
            raise InvalidGeometry(f"无法读取 DXF：{exc}") from exc
        parts: list[PartRevision] = []
        ordinal = 0
        # CAD 常把真实轮廓放在匿名块或多层嵌套块中；先应用插入变换展开，
        # 否则只看到一个 INSERT，会把有零件的图纸误判为空图。
        for entity in flatten_entities(doc.modelspace()):
            kind = entity.dxftype()
            layer = entity.dxf.layer
            if kind in {"ARC", "CIRCLE", "ELLIPSE", "SPLINE"}:
                ordinal += 1
                finding = Finding(rule_id=RULE_CURVE, severity="error", title="暂不支持曲线轮廓", detail=f"{kind} 位于图层 {layer}，需要人工处理，系统不会近似成直边。", evidence=[EvidenceRef(kind="entity", artifact_id=artifact.id, entity_ref=str(entity.dxf.handle))])
                part = PartRevision(project_id=project_id, source_document_id=artifact.id, code=f"U-{ordinal:03d}", name=f"待处理 {kind}", outline=[], input_digest=artifact.sha256, findings=[finding])
                self.repo.put("part", part)
                parts.append(part)
                continue
            if kind != "LWPOLYLINE" or layer.upper() not in {"OUTER", "PARTS", "0"}:
                continue
            ordinal += 1
            points_raw = list(entity.get_points("xyb"))
            findings: list[Finding] = []
            if any(abs(p[2]) > 1e-8 for p in points_raw):
                findings.append(Finding(rule_id=RULE_CURVE, severity="error", title="多段线含圆弧段", detail="首版只处理直边轮廓，未对 bulge 做折线近似。", evidence=[EvidenceRef(kind="entity", artifact_id=artifact.id, entity_ref=str(entity.dxf.handle))]))
            if not entity.closed:
                findings.append(Finding(rule_id=RULE_OPEN, severity="error", title="轮廓未闭合", detail="未闭合多段线未形成加工零件。", evidence=[EvidenceRef(kind="entity", artifact_id=artifact.id, entity_ref=str(entity.dxf.handle))]))
            outline: list[Point] = []
            if not findings:
                try:
                    outline = normalize([Point(x=mm(p[0]), y=mm(p[1])) for p in points_raw])
                    polygon(outline)
                except ValueError as exc:
                    findings.append(Finding(rule_id=RULE_AREA, severity="error", title="轮廓几何无效", detail=str(exc), evidence=[EvidenceRef(kind="entity", artifact_id=artifact.id, entity_ref=str(entity.dxf.handle))]))
            width = max((p.x for p in outline), default=0)
            height = max((p.y for p in outline), default=0)
            part = PartRevision(project_id=project_id, source_document_id=artifact.id, code=f"P-{ordinal:03d}", name=f"零件 {ordinal:03d} · {width/1000:.0f}×{height/1000:.0f}", outline=outline, input_digest=artifact.sha256, findings=findings)
            self.repo.put("part", part)
            parts.append(part)
        if not parts:
            raise InvalidGeometry("DXF 中没有找到 OUTER、PARTS 或 0 图层上的多段线")
        return parts

    def intake_pdf(self, project_id: str, artifact: Artifact) -> list[VisualObservation]:
        try:
            doc = fitz.open(stream=self.artifacts.read(artifact.sha256), filetype="pdf")
        except Exception as exc:
            raise InvalidGeometry(f"无法读取 PDF：{exc}") from exc
        observations: list[VisualObservation] = []
        for page_index, page in enumerate(doc):
            for block in page.get_text("blocks"):
                if len(block) < 5 or not isinstance(block[4], str) or not block[4].strip():
                    continue
                x0, y0, x1, y1 = [int(round(v)) for v in block[:4]]
                observations.append(VisualObservation(artifact_id=artifact.id, page=page_index + 1, region=[x0, y0, x1, y1], semantic="text_candidate", value=block[4].strip()[:2000], confidence=0.99, linked=False))
        for obs in observations:
            self.repo.put("observation", obs)
        return observations

    def decide_part_finding(self, part_id: str, finding_id: str, decision: Literal["confirmed", "dismissed", "resolved"], actor: str) -> PartRevision:
        part = self._part(part_id)
        match = next((f for f in part.findings if f.id == finding_id), None)
        if not match:
            raise NotFound("未找到审图问题")
        match.status = decision
        match.decided_by = actor
        self.repo.put("part", part)
        return part

    def confirm_part(self, part_id: str, actor: str) -> PartRevision:
        part = self._part(part_id)
        if part.status == ApprovalStatus.CONFIRMED:
            return part
        errors = [f for f in part.findings if f.severity == "error" and f.status != "resolved"]
        if errors or not part.outline:
            raise Conflict("存在未解决的错误，不能确认零件", details={"findings": [f.id for f in errors]})
        polygon(part.outline)
        part.status = ApprovalStatus.CONFIRMED
        part.confirmed_by = actor
        self.repo.put("part", part)
        return part

    def _part(self, part_id: str) -> PartRevision:
        part = self.repo.get("part", PartRevision, part_id)
        if not part:
            raise NotFound("未找到图纸零件")
        return part

