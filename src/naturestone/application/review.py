from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Literal

import ezdxf
import pymupdf as fitz
from ezdxf import DXFError

from ..domain.errors import Conflict, InvalidGeometry, NotFound
from ..domain.geometry import mm, normalize, polygon
from ..domain.curve_ops import curved_geometry_polygon
from ..domain.models import (
    ApprovalStatus,
    Artifact,
    DrawingAuditReport,
    EvidenceRef,
    Finding,
    PartRevision,
    Point,
    VisualObservation,
    utcnow,
)
from ..infrastructure.repository import ArtifactStore, Repository
from .drawing_review import (
    DEFAULT_PROFILE,
    RULE_AREA,
    RULE_CURVE,
    RULE_OPEN,
    DrawingAuditProfile,
    audit_entities,
)
from .dxf_audit import flatten_entities


class ReviewService:
    def __init__(self, repo: Repository, artifacts: ArtifactStore):
        self.repo = repo
        self.artifacts = artifacts

    @staticmethod
    def _original_metadata(filename: str, data: bytes, kind: Literal["drawing", "scan", "reference"]) -> tuple[str, str]:
        if len(data) > 50 * 1024 * 1024:
            raise InvalidGeometry("文件超过 50 MB 限制")
        filename = Path(filename or "upload.bin").name
        ext = Path(filename).suffix.lower()
        media = {".pdf": "application/pdf", ".dxf": "application/dxf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".tif": "image/tiff", ".tiff": "image/tiff"}.get(ext, "application/octet-stream")
        if kind in {"scan", "reference"} and not media.startswith("image/"):
            raise InvalidGeometry("扫描图和效果参考必须是 JPEG、PNG 或 TIFF")
        return filename, media

    def save_original(self, project_id: str, filename: str, data: bytes, kind: Literal["drawing", "scan", "reference"]) -> Artifact:
        filename, media = self._original_metadata(filename, data, kind)
        digest, size = self.artifacts.put_bytes(data)
        artifact = Artifact(project_id=project_id, kind=kind, filename=filename, sha256=digest, media_type=media, size_bytes=size)
        self.repo.put("artifact", artifact)
        return artifact

    def _parse_dxf(self, project_id: str, artifact: Artifact, *, profile: DrawingAuditProfile | None = None) -> tuple[list[PartRevision], DrawingAuditReport]:
        if artifact.media_type != "application/dxf":
            raise InvalidGeometry("DXF 接收需要 .dxf 文件")
        # 内容寻址原件保持只读。readfile 自动识别编码并统一换行，避免 CRLF 残留
        # 在 310 等二进制组值的末尾，导致合法图纸被 unhexlify 误判。
        try:
            doc = ezdxf.readfile(self.artifacts.path_for(artifact.sha256))
        except (DXFError, UnicodeError, OSError) as exc:
            raise InvalidGeometry(f"无法读取 DXF：{exc}") from exc
        # CAD 常把真实轮廓放在匿名块或多层嵌套块中；先应用插入变换展开，
        # 否则只看到一个 INSERT，会把有零件的图纸误判为空图。
        try:
            flattened = flatten_entities(doc.modelspace())
        except ValueError as exc:
            raise InvalidGeometry(f"无法展开图纸块参照：{exc}") from exc
        parts, report = audit_entities(flattened, project_id=project_id, artifact_id=artifact.id, input_digest=artifact.sha256, profile=profile or DEFAULT_PROFILE)
        if not parts:
            raise InvalidGeometry("DXF 中没有找到 OUTER、PARTS 或 0 图层上的多段线")
        return parts, report

    def intake_dxf(self, project_id: str, artifact: Artifact, *, profile: DrawingAuditProfile | None = None) -> list[PartRevision]:
        parts, report = self._parse_dxf(project_id, artifact, profile=profile)
        records = [("part", part, project_id) for part in parts]
        records.append(("audit_report", report, project_id))
        self.repo.put_many(records)
        return parts

    def _discard_unreferenced_blob(self, digest: str) -> None:
        if any(item.sha256 == digest for item in self.repo.list("artifact", Artifact)):
            return
        path = self.artifacts.path_for(digest)
        try:
            path.unlink(missing_ok=True)
            path.parent.rmdir()
        except OSError:
            pass

    def upload_dxf(self, project_id: str, filename: str, data: bytes, *, profile: DrawingAuditProfile | None = None) -> tuple[Artifact, list[PartRevision], DrawingAuditReport]:
        """接收 DXF；仅在解析成功后登记原件、零件和审图报告。

        同一项目再次上传字节完全相同的图纸时返回已有结果，不累加候选。
        """
        filename, media = self._original_metadata(filename, data, "drawing")
        if media != "application/dxf":
            raise InvalidGeometry("DXF 上传需要 .dxf 文件")
        digest = hashlib.sha256(data).hexdigest()
        existing = [item for item in self.repo.list("artifact", Artifact, project_id=project_id) if item.kind == "drawing" and item.sha256 == digest]
        if existing:
            artifact = existing[0]
            parts = sorted((part for part in self.repo.list("part", PartRevision, project_id=project_id) if part.source_document_id == artifact.id), key=lambda part: (part.code, part.id))
            reports = [report for report in self.repo.list("audit_report", DrawingAuditReport, project_id=project_id) if report.artifact_id == artifact.id]
            if parts and reports:
                return artifact, parts, reports[-1]
            # 兼容旧版本失败上传留下的孤立索引：只补齐缺失的派生记录。
            parsed_parts, parsed_report = self._parse_dxf(project_id, artifact, profile=profile)
            pending = []
            if not parts:
                parts = sorted(parsed_parts, key=lambda part: (part.code, part.id))
                pending.extend(("part", part, project_id) for part in parts)
            report = reports[-1] if reports else parsed_report
            if not reports:
                pending.append(("audit_report", report, project_id))
            self.repo.put_many(pending)
            return artifact, parts, report

        blob = self.artifacts.path_for(digest)
        blob_existed = blob.exists()
        self.artifacts.put_bytes(data)
        artifact = Artifact(project_id=project_id, kind="drawing", filename=filename, sha256=digest, media_type=media, size_bytes=len(data))
        try:
            parts, report = self._parse_dxf(project_id, artifact, profile=profile)
            parts = sorted(parts, key=lambda part: (part.code, part.id))
            records = [("artifact", artifact, project_id)]
            records.extend(("part", part, project_id) for part in parts)
            records.append(("audit_report", report, project_id))
            self.repo.put_many(records)
        except Exception:
            if not blob_existed:
                self._discard_unreferenced_blob(digest)
            raise
        return artifact, parts, report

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

    def decide_audit_issue(self, report_id: str, issue_index: int, decision: Literal["confirmed", "dismissed", "resolved"], actor: str) -> DrawingAuditReport:
        report = self.repo.get("audit_report", DrawingAuditReport, report_id)
        if not report:
            raise NotFound("未找到审图报告")
        if issue_index < 0 or issue_index >= len(report.issues):
            raise NotFound("未找到图纸级审图问题")
        issue = dict(report.issues[issue_index])
        issue.update({"status": decision, "decided_by": actor, "decided_at": utcnow().isoformat()})
        report.issues[issue_index] = issue
        self.repo.put("audit_report", report, project_id=report.project_id)
        return report

    def confirm_part(self, part_id: str, actor: str) -> PartRevision:
        part = self._part(part_id)
        if part.status == ApprovalStatus.CONFIRMED:
            return part
        reports = [report for report in self.repo.list("audit_report", DrawingAuditReport, project_id=part.project_id) if report.artifact_id == part.source_document_id]
        drawing_errors = [issue for issue in (reports[-1].issues if reports else []) if issue.get("severity") == "error" and issue.get("status", "proposed") not in {"resolved", "dismissed"}]
        if drawing_errors:
            raise Conflict("图纸级审图存在未解决错误，不能确认零件", details={"issues": [issue.get("rule_id") for issue in drawing_errors]})
        errors = [f for f in part.findings if f.severity == "error" and f.status != "resolved"]
        if errors or not (part.outline or part.curved_geometry):
            raise Conflict("存在未解决的错误，不能确认零件", details={"findings": [f.id for f in errors]})
        if part.outline:
            polygon(part.outline)
        else:
            try:
                curved_geometry_polygon(part.curved_geometry, chord_tolerance_um=10.0)
            except ValueError as exc:
                raise Conflict(f"曲线零件几何无效：{exc}") from exc
        part.status = ApprovalStatus.CONFIRMED
        part.confirmed_by = actor
        self.repo.put("part", part)
        return part

    def _part(self, part_id: str) -> PartRevision:
        part = self.repo.get("part", PartRevision, part_id)
        if not part:
            raise NotFound("未找到图纸零件")
        return part

