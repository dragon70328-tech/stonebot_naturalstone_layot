from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .application.runtime import Runtime
from .config import Settings
from .domain.errors import Forbidden, InvalidGeometry, NatureStoneError, NotFound
from .domain.models import (
    ActionProposal,
    Artifact,
    Calibration,
    EffectRequirement,
    EffectWeights,
    ExportBundle,
    LayoutPlan,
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


def create_app(settings: Settings | None = None, gateway: MultimodalGateway | None = None) -> FastAPI:
    cfg = settings or Settings.from_env()
    runtime = Runtime.create(cfg, gateway)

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
        return {"ai_configured": cfg.ai_enabled, "ai_model": cfg.ai_model if cfg.ai_enabled else None, "storage": "sqlite-local-artifacts", "formats": ["pdf", "dxf", "png", "jpg"], "geometry": "simple straight-edged exterior polygons, no holes or curves", "outputs": ["pdf", "dxf", "csv"]}

    @app.post("/api/projects")
    def create_project(body: ProjectInput, who: tuple[str, str] = Depends(require_editor)) -> Project:
        project = Project(name=body.name.strip(), description=body.description.strip(), created_by=who[0])
        runtime.repo.put("project", project)
        return project

    @app.get("/api/projects")
    def list_projects() -> list[Project]:
        return runtime.repo.list("project", Project)

    @app.get("/api/projects/{project_id}")
    def workspace(project_id: str) -> dict:
        project = _project(runtime, project_id)
        parts = runtime.repo.list("part", PartRevision, project_id=project_id)
        slabs = runtime.repo.list("slab", SlabRevision, project_id=project_id)
        effects = runtime.repo.list("effect", EffectRequirement, project_id=project_id)
        plans = runtime.repo.list("plan", LayoutPlan, project_id=project_id)
        observations = runtime.repo.list("observation", VisualObservation, project_id=project_id)
        exports = runtime.repo.list("export", ExportBundle, project_id=project_id)
        return {"project": project, "parts": parts, "slabs": slabs, "effects": effects, "plans": plans, "observations": observations, "exports": exports}

    @app.post("/api/projects/{project_id}/artifacts")
    async def upload_artifact(project_id: str, request: Request, kind: Literal["drawing", "scan", "reference"] = Query(...), filename: str = Query(..., max_length=200), who: tuple[str, str] = Depends(require_editor)) -> dict:
        _project(runtime, project_id)
        filename = Path(filename or "upload.bin").name
        data = await request.body()
        artifact = runtime.review.save_original(project_id, filename, data, kind)
        result: dict = {"artifact": artifact, "parts": [], "observations": []}
        if artifact.media_type == "application/dxf":
            result["parts"] = runtime.review.intake_dxf(project_id, artifact)
        elif artifact.media_type == "application/pdf":
            result["observations"] = runtime.review.intake_pdf(project_id, artifact)
        elif kind in {"scan", "reference"} and not artifact.media_type.startswith("image/"):
            raise InvalidGeometry("扫描图和效果参考必须是 PNG 或 JPEG")
        return result

    @app.post("/api/parts/{part_id}/confirm")
    def confirm_part(part_id: str, who: tuple[str, str] = Depends(require_reviewer)) -> PartRevision:
        return runtime.review.confirm_part(part_id, who[0])

    @app.post("/api/parts/{part_id}/findings/{finding_id}")
    def decide_finding(part_id: str, finding_id: str, body: DecisionInput, who: tuple[str, str] = Depends(require_reviewer)) -> PartRevision:
        return runtime.review.decide_part_finding(part_id, finding_id, body.decision, who[0])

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
        return runtime.assistant.send(thread_id, body.content, who[0])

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

