from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", use_enum_values=True)


class ApprovalStatus(str, Enum):
    DRAFT = "draft"
    CANDIDATE = "candidate"
    CONFIRMED = "confirmed"
    SUPERSEDED = "superseded"


class RotationMode(str, Enum):
    FIXED = "fixed"
    HALF_TURN = "half_turn"
    QUARTER_TURN = "quarter_turn"


class Point(Record):
    x: int
    y: int


class Project(Record):
    id: str = Field(default_factory=lambda: new_id("prj"))
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    created_by: str = "local"
    created_at: datetime = Field(default_factory=utcnow)
    revision: int = 1


class EvidenceRef(Record):
    kind: Literal["document", "scan", "entity", "calculation", "plan", "slab"]
    artifact_id: str | None = None
    page: int | None = None
    region: list[int] | None = None
    entity_ref: str | None = None
    note: str = ""


class Finding(Record):
    id: str = Field(default_factory=lambda: new_id("fnd"))
    rule_id: str
    severity: Literal["info", "warning", "error"]
    title: str
    detail: str
    evidence: list[EvidenceRef] = Field(default_factory=list)
    status: Literal["proposed", "confirmed", "dismissed", "resolved"] = "proposed"
    decided_by: str | None = None


class PartRevision(Record):
    id: str = Field(default_factory=lambda: new_id("part"))
    project_id: str
    source_document_id: str
    code: str
    name: str
    revision: int = 1
    outline: list[Point]
    thickness_um: int = 20_000
    material_group: str = ""
    rotation_mode: RotationMode = RotationMode.QUARTER_TURN
    status: ApprovalStatus = ApprovalStatus.CANDIDATE
    findings: list[Finding] = Field(default_factory=list)
    input_digest: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    confirmed_by: str | None = None


class Calibration(Record):
    pixels_per_mm_x: float = Field(default=1.0, gt=0)
    pixels_per_mm_y: float = Field(default=1.0, gt=0)
    origin_px: list[float] = Field(default_factory=lambda: [0.0, 0.0])
    method: Literal["fiducial", "known_length", "manual", "uncalibrated"] = "uncalibrated"
    residual_px: float | None = Field(default=None, ge=0)

    @property
    def usable(self) -> bool:
        return self.method != "uncalibrated"


class Restriction(Record):
    id: str = Field(default_factory=lambda: new_id("rgn"))
    kind: Literal["crack", "hole", "discoloration", "edge_damage"]
    outline: list[Point]
    status: ApprovalStatus = ApprovalStatus.CANDIDATE
    note: str = ""
    evidence: EvidenceRef | None = None


class SurfaceFeatures(Record):
    mean_lab: list[float] = Field(default_factory=lambda: [50.0, 0.0, 0.0], min_length=3, max_length=3)
    vein_angle_deg: float = 0.0
    vein_strength: float = Field(default=0.5, ge=0, le=1)
    color_variation: float = Field(default=0.2, ge=0)
    source: Literal["measured", "manual", "estimated"] = "manual"


class SlabRevision(Record):
    id: str = Field(default_factory=lambda: new_id("slv"))
    project_id: str
    slab_id: str
    revision: int = 1
    label: str
    outline: list[Point]
    restrictions: list[Restriction] = Field(default_factory=list)
    calibration: Calibration = Field(default_factory=Calibration)
    scan_artifact_id: str | None = None
    # 新排板流程只接受由已确认扫描清理资料生成的版本；历史手工演示数据此字段为空。
    scan_cleanup_id: str | None = None
    surface: SurfaceFeatures = Field(default_factory=SurfaceFeatures)
    status: ApprovalStatus = ApprovalStatus.DRAFT
    confirmed_by: str | None = None
    input_digest: str = ""
    created_at: datetime = Field(default_factory=utcnow)


class EdgeRef(Record):
    part_id: str
    edge_index: int = Field(ge=0)


class PairingConstraint(Record):
    id: str = Field(default_factory=lambda: new_id("pair"))
    kind: Literal["continuous", "bookmatch", "flow"]
    left: EdgeRef
    right: EdgeRef
    hard: bool = False
    weight: float = Field(default=1.0, gt=0, le=5)


class EffectWeights(Record):
    color: float = Field(default=0.35, ge=0, le=1)
    vein: float = Field(default=0.25, ge=0, le=1)
    continuity: float = Field(default=0.25, ge=0, le=1)
    yield_focus: float = Field(default=0.15, ge=0, le=1)

    @model_validator(mode="after")
    def has_weight(self) -> "EffectWeights":
        if sum([self.color, self.vein, self.continuity, self.yield_focus]) <= 0:
            raise ValueError("至少需要一项效果或出材权重")
        return self


class EffectRequirement(Record):
    id: str = Field(default_factory=lambda: new_id("fx"))
    project_id: str
    name: str
    reference_artifact_id: str | None = None
    all_same_direction: bool = False
    max_color_delta_e: float | None = Field(default=None, gt=0)
    pairings: list[PairingConstraint] = Field(default_factory=list)
    weights: EffectWeights = Field(default_factory=EffectWeights)
    notes: list[str] = Field(default_factory=list)
    status: ApprovalStatus = ApprovalStatus.CANDIDATE
    confirmed_by: str | None = None
    revision: int = 1


class Placement(Record):
    part_id: str
    slab_id: str
    rotation_deg: Literal[0, 90, 180, 270] = 0
    dx_um: int = 0
    dy_um: int = 0
    locked: bool = False


class ScoreBreakdown(Record):
    color: float = Field(ge=0, le=1)
    vein: float = Field(ge=0, le=1)
    continuity: float = Field(ge=0, le=1)
    yield_score: float = Field(ge=0, le=1)
    overall: float = Field(ge=0, le=1)


class Metrics(Record):
    part_area_mm2: float
    slab_area_mm2: float
    usable_area_mm2: float
    gross_yield: float
    usable_yield: float
    estimated_kerf_mm2: float
    tail_mm2: float
    used_slabs: int


class LayoutPlan(Record):
    id: str = Field(default_factory=lambda: new_id("plan"))
    project_id: str
    input_digest: str
    strategy: Literal["yield", "balanced", "effect"]
    placements: list[Placement] = Field(default_factory=list)
    metrics: Metrics | None = None
    scores: ScoreBreakdown | None = None
    effect_requirement_id: str | None = None
    effect_requirement_revision: int | None = None
    status: Literal["candidate", "final", "superseded", "invalid"] = "candidate"
    version: int = 1
    validation: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)
    finalized_by: str | None = None
    finalized_at: datetime | None = None
    export_digest: str | None = None


class Artifact(Record):
    id: str = Field(default_factory=lambda: new_id("art"))
    project_id: str
    kind: Literal["drawing", "scan", "reference", "dxf", "pdf", "csv", "model-input"]
    filename: str
    sha256: str
    media_type: str
    size_bytes: int
    created_at: datetime = Field(default_factory=utcnow)


class ExportBundle(Record):
    id: str = Field(default_factory=lambda: new_id("exp"))
    project_id: str
    plan_id: str
    plan_version: int
    pdf_artifact_id: str
    dxf_artifact_id: str
    csv_artifact_id: str
    bundle_digest: str
    created_at: datetime = Field(default_factory=utcnow)


class VisualObservation(Record):
    id: str = Field(default_factory=lambda: new_id("obs"))
    artifact_id: str
    page: int | None = None
    region: list[int] | None = None
    entity_ref: str | None = None
    semantic: str
    value: str = ""
    locator: list[Point] = Field(default_factory=list)
    confidence: float = Field(ge=0, le=1)
    linked: bool = False
    status: ApprovalStatus = ApprovalStatus.CANDIDATE
    model_run_id: str | None = None


class Conversation(Record):
    id: str = Field(default_factory=lambda: new_id("thr"))
    project_id: str
    title: str = "项目助手"
    created_by: str
    created_at: datetime = Field(default_factory=utcnow)


class Message(Record):
    id: str = Field(default_factory=lambda: new_id("msg"))
    conversation_id: str
    role: Literal["user", "assistant", "system"]
    content: str
    evidence: list[EvidenceRef] = Field(default_factory=list)
    model_run_id: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class ActionProposal(Record):
    id: str = Field(default_factory=lambda: new_id("act"))
    project_id: str
    conversation_id: str | None = None
    kind: Literal["update_effect_weights", "set_all_same_direction", "add_pairing", "generate_plans"]
    summary: str
    payload: dict[str, Any]
    expected: dict[str, Any] = Field(default_factory=dict)
    status: Literal["pending", "confirmed", "rejected", "expired"] = "pending"
    created_by: str = "assistant"
    confirmed_by: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    decided_at: datetime | None = None
    applied_result: dict[str, Any] | None = None


class ModelRun(Record):
    id: str = Field(default_factory=lambda: new_id("run"))
    project_id: str
    conversation_id: str | None = None
    provider: str
    model: str
    prompt_version: str = "assistant-v1"
    input_digest: str
    status: Literal["completed", "failed"]
    error: str = ""
    usage: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utcnow)

