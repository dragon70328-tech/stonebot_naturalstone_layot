from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from .application.runtime import Runtime
from .config import Settings
from .domain.errors import Conflict, Forbidden, InvalidGeometry, NatureStoneError, NotFound
from .domain.models import (
    ActionProposal,
    Artifact,
    Calibration,
    DrawingAuditReport,
    EffectRequirement,
    EffectWeights,
    ExportBundle,
    LayoutPlan,
    OriginalDxfJob,
    OriginalDxfRevision,
    PartRevision,
    Project,
    Restriction,
    SlabRevision,
    SurfaceFeatures,
    VisualObservation,
)
from .infrastructure.ai_gateway import MultimodalGateway


class ProjectInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = ""

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("项目名称不能为空")
        return name


class ProjectUpdateInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=300)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("项目名称不能为空")
        return name


class SlabInput(BaseModel):
    label: str
    width_mm: float
    height_mm: float
    outline_mm: list[tuple[float, float]] | None = None
    scan_artifact_id: str | None = None
    calibration: Calibration | None = None
    surface: SurfaceFeatures | None = None


class RegionInput(BaseModel):
    kind: Literal["crack", "hole", "discoloration", "edge_damage"]
    outline_mm: list[tuple[float, float]]
    note: str = ""


class DecisionInput(BaseModel):
    decision: Literal["confirmed", "dismissed", "resolved"]


class PlanInput(BaseModel):
    strategy: Literal["yield", "balanced", "effect"] = "balanced"
    effect_id: str | None = None


class MoveInput(BaseModel):
    slab_id: str | None = None
    dx_um: int | None = None
    dy_um: int | None = None
    rotation_deg: Literal[0, 90, 180, 270] | None = None
    locked: bool | None = None


class SlabMeasuredInput(BaseModel):
    width_mm: float = Field(ge=50, le=10000)
    height_mm: float = Field(ge=50, le=10000)
    mean_lab: list[float] = Field(min_length=3, max_length=3)
    vein_angle_deg: float = Field(ge=-180, le=180)
    vein_strength: float = Field(ge=0, le=1)
    color_variation: float = Field(ge=0, le=1)
    note: str = Field(default="", max_length=300)


class SlabSaveImageInput(BaseModel):
    directory: str = Field(min_length=1, max_length=500)
    filename: str = Field(min_length=1, max_length=180)


class EffectInput(BaseModel):
    name: str = "手动效果要求"
    weights: EffectWeights = Field(default_factory=EffectWeights)
    all_same_direction: bool = False
    max_color_delta_e: float | None = Field(default=None, gt=0)
    notes: list[str] = []


class MessageInput(BaseModel):
    content: str = Field(min_length=1, max_length=4000)


class VisionInput(BaseModel):
    artifact_id: str
    page: int = Field(default=1, ge=1)


class CleanupRecognizeInput(BaseModel):
    threshold: int = Field(default=128, ge=1, le=254)
    simplify_px: float = Field(default=0.25, ge=0, le=10)
    pixels_per_tick: float = Field(default=10.5144, gt=0)
    origin_x_px: float = 36.69881994
    origin_y_px: float = 1241.6519432
    mm_per_px_x: float | None = Field(default=None, gt=0)
    mm_per_px_y: float | None = Field(default=None, gt=0)
    roi: tuple[int, int, int, int] | None = None
    seed: tuple[int, int] | None = None
    sensitivity: float = Field(default=1.0, ge=0.2, le=3.0)


class CleanupStrokeInput(BaseModel):
    kind: Literal["crack", "hole", "discoloration", "edge_damage"]
    width_px: int = Field(default=12, ge=2, le=200)
    points: list[tuple[float, float]] = Field(min_length=1, max_length=20_000)
    note: str = Field(default="", max_length=200)


class CleanupDefectsInput(BaseModel):
    strokes: list[CleanupStrokeInput] = Field(default_factory=list, max_length=500)


class CleanupLabInput(BaseModel):
    sensitivity: float = Field(default=1.0, ge=0.2, le=3.0)


class CleanupColorJudgmentInput(BaseModel):
    decision: Literal["not_color_difference", "color_difference"]
    note: str = Field(default="", max_length=300)


class CleanupResetInput(BaseModel):
    confirm: bool = False


class OriginalDxfDeliveredInput(BaseModel):
    filename: str = Field(min_length=1, max_length=180)


def actor(x_user_id: str = Header(default="local"), x_user_role: str = Header(default="admin")) -> tuple[str, str]:
    if x_user_role not in {"admin", "editor", "reviewer", "viewer"}:
        raise Forbidden("未知角色")
    return x_user_id, x_user_role


def require_editor(who: tuple[str, str] = Depends(actor)) -> tuple[str, str]:
    if who[1] not in {"admin", "editor"}:
        raise Forbidden("需要排板人员或管理员权限")
    return who


def require_reviewer(who: tuple[str, str] = Depends(actor)) -> tuple[str, str]:
    if who[1] not in {"admin", "editor", "reviewer"}:
        raise Forbidden("需要审图人员或更高权限")
    return who


def create_app(settings: Settings | None = None, gateway: MultimodalGateway | None = None, codex_runner: object | None = None) -> FastAPI:
    cfg = settings or Settings.from_env()
    runtime = Runtime.create(cfg, gateway, codex_runner)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        runtime.close()

    app = FastAPI(title="NatureStone API", version="0.1.0", description="天然石材审图、效果排板与受控 AI 协作", lifespan=lifespan)
    app.state.runtime = runtime

    @app.exception_handler(NatureStoneError)
    async def handle_domain(_: Request, exc: NatureStoneError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}})

    @app.get("/api/health")
    def health() -> dict:
        return {"status": "ok", "version": "0.1.0"}

    @app.get("/api/capabilities")
    def capabilities() -> dict:
        return {"ai_configured": cfg.ai_enabled, "ai_model": cfg.ai_model if cfg.ai_enabled else None, "local_codex_available": runtime.original_dxf.available, "storage": "sqlite-local-artifacts", "formats": ["pdf", "dxf", "png", "jpg", "jpeg", "tiff"], "geometry": "simple straight-edged exterior polygons, no holes or curves", "outputs": ["pdf", "dxf", "csv"]}

    @app.post("/api/projects")
    def create_project(body: ProjectInput, who: tuple[str, str] = Depends(require_editor)) -> Project:
        project = Project(name=body.name.strip(), description=body.description.strip(), created_by=who[0])
        runtime.repo.put("project", project)
        return project

    @app.get("/api/projects")
    def list_projects() -> list[Project]:
        return runtime.repo.list("project", Project)

    @app.patch("/api/projects/{project_id}")
    def update_project(project_id: str, body: ProjectUpdateInput, who: tuple[str, str] = Depends(require_editor)) -> Project:
        project = _project(runtime, project_id)
        project.name = body.name
        if body.description is not None:
            project.description = body.description.strip()
        project.revision += 1
        runtime.repo.put("project", project)
        return project

    @app.get("/api/projects/{project_id}")
    def workspace(project_id: str) -> dict:
        project = _project(runtime, project_id)
        parts = runtime.repo.list("part", PartRevision, project_id=project_id)
        slabs = runtime.repo.list("slab", SlabRevision, project_id=project_id)
        effects = runtime.repo.list("effect", EffectRequirement, project_id=project_id)
        plans = runtime.repo.list("plan", LayoutPlan, project_id=project_id)
        observations = runtime.repo.list("observation", VisualObservation, project_id=project_id)
        exports = runtime.repo.list("export", ExportBundle, project_id=project_id)
        scan_cleanups = runtime.scan_cleanups.list(project_id)
        audit_reports = runtime.repo.list("audit_report", DrawingAuditReport, project_id=project_id)
        original_dxf_jobs = runtime.original_dxf.jobs(project_id)
        original_dxf_revisions = runtime.original_dxf.revisions(project_id)
        return {"project": project, "parts": parts, "slabs": slabs, "effects": effects, "plans": plans, "observations": observations, "exports": exports, "scan_cleanups": scan_cleanups, "audit_reports": audit_reports, "original_dxf_jobs": original_dxf_jobs, "original_dxf_revisions": original_dxf_revisions}

    @app.get("/api/projects/{project_id}/scan-cleanups")
    def list_scan_cleanups(project_id: str) -> list:
        _project(runtime, project_id)
        return runtime.scan_cleanups.list(project_id)

    @app.post("/api/projects/{project_id}/scan-cleanups")
    async def create_scan_cleanup(project_id: str, request: Request, filename: str = Query(..., max_length=200), label: str = Query(default="", max_length=80), who: tuple[str, str] = Depends(require_editor)) -> dict:
        _project(runtime, project_id)
        data = await request.body()
        record = runtime.scan_cleanups.create(project_id, filename, data, label=label, actor=who[0])
        return {"cleanup": record}

    @app.get("/api/scan-cleanups/{cleanup_id}")
    def get_scan_cleanup(cleanup_id: str) -> dict:
        return runtime.scan_cleanups.get(cleanup_id).model_dump(mode="json")

    @app.post("/api/scan-cleanups/{cleanup_id}/recognize")
    def recognize_scan_cleanup(cleanup_id: str, body: CleanupRecognizeInput, who: tuple[str, str] = Depends(require_editor)) -> dict:
        return runtime.scan_cleanups.recognize(cleanup_id, actor=who[0], **body.model_dump()).model_dump(mode="json")

    @app.post("/api/scan-cleanups/{cleanup_id}/lab/analyze")
    def analyze_scan_lab(cleanup_id: str, body: CleanupLabInput, who: tuple[str, str] = Depends(require_editor)) -> dict:
        return runtime.scan_cleanups.analyze_lab(cleanup_id, sensitivity=body.sensitivity, actor=who[0]).model_dump(mode="json")

    @app.post("/api/scan-cleanups/{cleanup_id}/lab/confirm")
    def confirm_scan_lab(cleanup_id: str, who: tuple[str, str] = Depends(require_editor)) -> dict:
        return runtime.scan_cleanups.confirm_lab(cleanup_id, actor=who[0]).model_dump(mode="json")

    @app.post("/api/scan-cleanups/{cleanup_id}/color-judgment")
    def judge_scan_color_difference(cleanup_id: str, body: CleanupColorJudgmentInput, who: tuple[str, str] = Depends(require_editor)) -> dict:
        return runtime.scan_cleanups.judge_color_difference(cleanup_id, body.decision, actor=who[0], note=body.note).model_dump(mode="json")

    @app.put("/api/scan-cleanups/{cleanup_id}/defects")
    def save_scan_defects(cleanup_id: str, body: CleanupDefectsInput, who: tuple[str, str] = Depends(require_editor)) -> dict:
        return runtime.scan_cleanups.save_defects(cleanup_id, [item.model_dump() for item in body.strokes], actor=who[0]).model_dump(mode="json")

    @app.post("/api/scan-cleanups/{cleanup_id}/confirm")
    def confirm_scan_cleanup(cleanup_id: str, who: tuple[str, str] = Depends(require_editor)) -> dict:
        return runtime.scan_cleanups.confirm(cleanup_id, actor=who[0]).model_dump(mode="json")

    @app.get("/api/scan-cleanups/{cleanup_id}/layers/{layer}")
    def download_scan_layer(cleanup_id: str, layer: str) -> Response:
        record = runtime.scan_cleanups.get(cleanup_id)
        relative = record.layers.get(layer)
        if layer == "final_effect_base" and record.status == "confirmed" and record.archive_base_sha256 and record.slab_revision_id:
            return Response(content=runtime.scan_cleanups.render_archive_png(record.slab_revision_id), media_type="image/png", headers={"Cache-Control": "no-store"})
        path, media = runtime.scan_cleanups.layer_path(cleanup_id, layer)
        return FileResponse(path, media_type=media, headers={"Cache-Control": "no-store"})

    @app.post("/api/scan-cleanups/{cleanup_id}/reopen")
    def reopen_scan_cleanup(cleanup_id: str, who: tuple[str, str] = Depends(require_editor)) -> dict:
        return runtime.scan_cleanups.reopen_archived(cleanup_id, actor=who[0]).model_dump(mode="json")

    @app.post("/api/projects/{project_id}/scan-cleanups/reset")
    def reset_project_scan_cleanups(project_id: str, body: CleanupResetInput, who: tuple[str, str] = Depends(require_editor)) -> dict:
        _project(runtime, project_id)
        if not body.confirm:
            raise Conflict("清空全部扫描判定需要明确确认")
        return runtime.scan_cleanups.reset_project_cleanups(project_id, actor=who[0])

    @app.post("/api/projects/{project_id}/artifacts")
    async def upload_artifact(project_id: str, request: Request, kind: Literal["drawing", "scan", "reference"] = Query(...), filename: str = Query(..., max_length=200), thread_id: str | None = Query(default=None), who: tuple[str, str] = Depends(require_editor)) -> dict:
        _project(runtime, project_id)
        filename = Path(filename or "upload.bin").name
        data = await request.body()
        if kind == "drawing" and Path(filename).suffix.lower() == ".dxf":
            artifact, parts, report = runtime.review.upload_dxf(project_id, filename, data)
            job = runtime.original_dxf.ensure_job(project_id, artifact, report, parts, who[0], thread_id)
            return {"artifact": artifact, "parts": parts, "observations": [], "audit_report": report, "original_dxf_job": job}
        artifact = runtime.review.save_original(project_id, filename, data, kind)
        result: dict = {"artifact": artifact, "parts": [], "observations": []}
        if artifact.media_type == "application/dxf":
            result["parts"] = runtime.review.intake_dxf(project_id, artifact)
            result["audit_report"] = next((report for report in reversed(runtime.repo.list("audit_report", DrawingAuditReport, project_id=project_id)) if report.artifact_id == artifact.id), None)
        elif artifact.media_type == "application/pdf":
            result["observations"] = runtime.review.intake_pdf(project_id, artifact)
        elif kind in {"scan", "reference"} and not artifact.media_type.startswith("image/"):
            raise InvalidGeometry("扫描图和效果参考必须是 JPEG、PNG 或 TIFF")
        return result

    @app.post("/api/parts/{part_id}/confirm")
    def confirm_part(part_id: str, who: tuple[str, str] = Depends(require_reviewer)) -> PartRevision:
        return runtime.review.confirm_part(part_id, who[0])

    @app.post("/api/parts/{part_id}/findings/{finding_id}")
    def decide_finding(part_id: str, finding_id: str, body: DecisionInput, who: tuple[str, str] = Depends(require_reviewer)) -> PartRevision:
        return runtime.review.decide_part_finding(part_id, finding_id, body.decision, who[0])

    @app.post("/api/audit-reports/{report_id}/issues/{issue_index}/decision")
    def decide_audit_issue(report_id: str, issue_index: int, body: DecisionInput, who: tuple[str, str] = Depends(require_reviewer)) -> DrawingAuditReport:
        return runtime.review.decide_audit_issue(report_id, issue_index, body.decision, who[0])

    @app.post("/api/projects/{project_id}/slabs")
    def create_slab(project_id: str, body: SlabInput, who: tuple[str, str] = Depends(require_editor)) -> SlabRevision:
        _project(runtime, project_id)
        return runtime.slabs.create_draft(project_id, body.label.strip() or "未命名大板", body.width_mm, body.height_mm, outline_mm=body.outline_mm, scan_artifact_id=body.scan_artifact_id, calibration=body.calibration, surface=body.surface)

    @app.post("/api/slabs/{slab_id}/restrictions")
    def add_restriction(slab_id: str, body: RegionInput, who: tuple[str, str] = Depends(require_editor)) -> Restriction:
        return runtime.slabs.add_restriction(slab_id, body.kind, body.outline_mm, body.note)

    @app.post("/api/slabs/{slab_id}/restrictions/{region_id}/confirm")
    def confirm_region(slab_id: str, region_id: str, who: tuple[str, str] = Depends(require_reviewer)) -> Restriction:
        return runtime.slabs.confirm_restriction(slab_id, region_id, who[0])

    @app.post("/api/slabs/{slab_id}/calibration")
    def calibrate(slab_id: str, body: Calibration, who: tuple[str, str] = Depends(require_editor)) -> SlabRevision:
        return runtime.slabs.set_calibration(slab_id, body)

    @app.post("/api/slabs/{slab_id}/confirm")
    def confirm_slab(slab_id: str, who: tuple[str, str] = Depends(require_editor)) -> SlabRevision:
        return runtime.slabs.confirm(slab_id, who[0])

    @app.post("/api/slabs/{slab_id}/measured")
    def correct_slab_measured(slab_id: str, body: SlabMeasuredInput, who: tuple[str, str] = Depends(require_editor)) -> SlabRevision:
        slab = runtime.slabs.correct_measured(slab_id, width_mm=body.width_mm, height_mm=body.height_mm, mean_lab=body.mean_lab, vein_angle_deg=body.vein_angle_deg, vein_strength=body.vein_strength, color_variation=body.color_variation, actor=who[0], note=body.note)
        if slab.scan_cleanup_id:
            runtime.scan_cleanups.refresh_archive_display(slab.id)
        return runtime.slabs.get(slab.id)

    @app.get("/api/slabs/{slab_id}/archive-image")
    def slab_archive_image(slab_id: str) -> Response:
        slab = runtime.slabs.get(slab_id)
        if not slab.scan_cleanup_id:
            raise NotFound("未找到扫描实测大板")
        return Response(content=runtime.scan_cleanups.render_archive_png(slab.id), media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.post("/api/slabs/{slab_id}/save-image")
    def save_slab_image(slab_id: str, body: SlabSaveImageInput, who: tuple[str, str] = Depends(require_editor)) -> dict:
        slab = runtime.slabs.get(slab_id)
        path = runtime.scan_cleanups.export_archive_image(slab.id, body.directory, body.filename)
        return {"saved_to": str(path), "filename": path.name}

    @app.post("/api/projects/{project_id}/effects")
    def create_effect(project_id: str, body: EffectInput, who: tuple[str, str] = Depends(require_editor)) -> EffectRequirement:
        _project(runtime, project_id)
        effect = EffectRequirement(project_id=project_id, name=body.name, weights=body.weights, all_same_direction=body.all_same_direction, max_color_delta_e=body.max_color_delta_e, notes=body.notes)
        runtime.repo.put("effect", effect)
        return effect

    @app.post("/api/effects/{effect_id}/confirm")
    def confirm_effect(effect_id: str, who: tuple[str, str] = Depends(require_editor)) -> EffectRequirement:
        return runtime.planner.confirm_effect(effect_id, who[0])

    @app.post("/api/projects/{project_id}/plans")
    def generate_plan(project_id: str, body: PlanInput, who: tuple[str, str] = Depends(require_editor)) -> LayoutPlan:
        _project(runtime, project_id)
        return runtime.planner.generate(project_id, body.strategy, body.effect_id, who[0])

    @app.get("/api/plans/{plan_id}")
    def get_plan(plan_id: str) -> LayoutPlan:
        return runtime.planner.get_plan(plan_id)

    @app.post("/api/plans/{plan_id}/placements/{part_id}")
    def move_placement(plan_id: str, part_id: str, body: MoveInput, who: tuple[str, str] = Depends(require_editor)) -> LayoutPlan:
        return runtime.planner.move(plan_id, part_id, slab_id=body.slab_id, dx_um=body.dx_um, dy_um=body.dy_um, rotation_deg=body.rotation_deg, locked=body.locked)

    @app.post("/api/plans/{plan_id}/finalize")
    def finalize(plan_id: str, who: tuple[str, str] = Depends(require_editor)) -> dict:
        plan, bundle = runtime.delivery.finalize(plan_id, who[0])
        return {"plan": plan, "bundle": bundle}

    @app.get("/api/artifacts/{artifact_id}/download")
    def download(artifact_id: str) -> Response:
        artifact = runtime.repo.get("artifact", Artifact, artifact_id)
        if not artifact:
            raise NotFound("未找到导出文件")
        data = runtime.artifacts.read(artifact.sha256)
        return Response(data, media_type=artifact.media_type, headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(artifact.filename)})

    @app.post("/api/projects/{project_id}/vision")
    def observe(project_id: str, body: VisionInput, who: tuple[str, str] = Depends(require_editor)) -> dict:
        observations = runtime.assistant.observe(project_id, body.artifact_id, body.page)
        return {"observations": observations, "status": "candidate_only"}

    @app.post("/api/projects/{project_id}/conversations")
    def create_conversation(project_id: str, who: tuple[str, str] = Depends(actor)) -> dict:
        return {"conversation": runtime.assistant.create_thread(project_id, who[0])}

    @app.get("/api/conversations/{thread_id}/messages")
    def conversation_messages(thread_id: str) -> list:
        return runtime.assistant.messages(thread_id)

    @app.post("/api/conversations/{thread_id}/messages")
    def send_message(thread_id: str, body: MessageInput, who: tuple[str, str] = Depends(actor)) -> dict:
        handled = runtime.original_dxf.handle_chat(thread_id, body.content, who[0])
        if handled is not None:
            return handled
        return runtime.assistant.send(thread_id, body.content, who[0])

    @app.post("/api/original-dxf/jobs/{job_id}/generate")
    def generate_original_dxf(job_id: str, who: tuple[str, str] = Depends(require_editor)) -> dict:
        return runtime.original_dxf.generate(job_id, who[0])

    @app.get("/api/original-dxf/revisions/{revision_id}/download")
    def download_original_dxf_revision(revision_id: str) -> Response:
        revision, data = runtime.original_dxf.revision_bytes(revision_id)
        return Response(content=data, media_type="application/dxf", headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(revision.filename), "Cache-Control": "no-store"})

    @app.post("/api/original-dxf/revisions/{revision_id}/delivered")
    def original_dxf_delivered(revision_id: str, body: OriginalDxfDeliveredInput, who: tuple[str, str] = Depends(require_editor)) -> dict:
        return runtime.original_dxf.mark_delivered(revision_id, body.filename, who[0])

    @app.post("/api/proposals/{proposal_id}/confirm")
    def confirm_proposal(proposal_id: str, who: tuple[str, str] = Depends(actor)) -> ActionProposal:
        return runtime.assistant.confirm(proposal_id, who[0], who[1])

    @app.post("/api/proposals/{proposal_id}/reject")
    def reject_proposal(proposal_id: str, who: tuple[str, str] = Depends(actor)) -> ActionProposal:
        return runtime.assistant.reject(proposal_id, who[0])

    web_dir = Path(__file__).resolve().parents[2] / "web"
    if web_dir.exists():
        app.mount("/", StaticFiles(directory=str(web_dir), html=True), name="web")
    return app


def _project(runtime: Runtime, project_id: str) -> Project:
    project = runtime.repo.get("project", Project, project_id)
    if not project:
        raise NotFound("未找到项目")
    return project


app = create_app()

