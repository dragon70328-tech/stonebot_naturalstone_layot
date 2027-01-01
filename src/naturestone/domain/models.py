from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
import math
from typing import Annotated, Any, Literal, Union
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


class DrawingAuditReport(Record):
    """一次 DXF 审图的版本化摘要；问题明细同时保留在各零件 Finding 和全局 issues 中。"""

    id: str = Field(default_factory=lambda: new_id("aud"))
    project_id: str
    artifact_id: str
    profile_id: str
    profile_version: str
    entity_counts: dict[str, int] = Field(default_factory=dict)
    flattened_entity_count: int = 0
    candidate_count: int | None = None
    findings: dict[str, int] = Field(default_factory=dict)
    issues: list[dict[str, Any]] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)


# ---- 曲线/孔洞几何契约 v1 ----
# 坐标继续使用整数微米；角度与旋转使用整数毫度，避免浮点角度在版本回读时漂移。
# 本契约在面积、旋转、碰撞、锯缝和 DXF 保真读写全部接通前只用于建模和校验，不解除直边人工确认门。
CURVE_CLOSE_TOLERANCE_UM = 2


def _rounded_point(x: float, y: float) -> tuple[int, int]:
    return int(round(x)), int(round(y))


class LineSegment(Record):
    kind: Literal["line"] = "line"
    start: Point
    end: Point

    @model_validator(mode="after")
    def non_degenerate(self):
        if self.start == self.end:
            raise ValueError("直线段起止点不能相同")
        return self

    def endpoints(self) -> tuple[tuple[int, int], tuple[int, int]]:
        return (self.start.x, self.start.y), (self.end.x, self.end.y)


class ArcSegment(Record):
    kind: Literal["arc"] = "arc"
    center: Point
    radius_um: int = Field(gt=0)
    start_angle_mdeg: int
    sweep_angle_mdeg: int

    @model_validator(mode="after")
    def valid_sweep(self):
        if self.sweep_angle_mdeg == 0 or abs(self.sweep_angle_mdeg) > 360_000:
            raise ValueError("圆弧扫掠角必须非零且绝对值不超过 360°")
        return self

    def endpoints_mm(self) -> tuple[tuple[float, float], tuple[float, float]]:
        start = math.radians(self.start_angle_mdeg / 1000.0)
        end = math.radians((self.start_angle_mdeg + self.sweep_angle_mdeg) / 1000.0)
        center = (self.center.x, self.center.y)
        return (center[0] + self.radius_um * math.cos(start), center[1] + self.radius_um * math.sin(start)), (center[0] + self.radius_um * math.cos(end), center[1] + self.radius_um * math.sin(end))


class EllipseArcSegment(Record):
    kind: Literal["ellipse_arc"] = "ellipse_arc"
    center: Point
    radius_x_um: int = Field(gt=0)
    radius_y_um: int = Field(gt=0)
    rotation_mdeg: int = 0
    start_param_mdeg: int
    sweep_param_mdeg: int

    @model_validator(mode="after")
    def valid_sweep(self):
        if self.sweep_param_mdeg == 0 or abs(self.sweep_param_mdeg) > 360_000:
            raise ValueError("椭圆弧扫掠参数必须非零且绝对值不超过 360°")
        return self

    def endpoints_mm(self) -> tuple[tuple[float, float], tuple[float, float]]:
        rotation = math.radians(self.rotation_mdeg / 1000.0)
        cos_r, sin_r = math.cos(rotation), math.sin(rotation)
        def point(param_mdeg: int) -> tuple[float, float]:
            t = math.radians(param_mdeg / 1000.0)
            local_x, local_y = self.radius_x_um * math.cos(t), self.radius_y_um * math.sin(t)
            return self.center.x + local_x * cos_r - local_y * sin_r, self.center.y + local_x * sin_r + local_y * cos_r
        return point(self.start_param_mdeg), point(self.start_param_mdeg + self.sweep_param_mdeg)


class SplineSegment(Record):
    """v1 支持夹持（clamped）NURBS 样条；控制点与节点向量全部显式保存。"""

    kind: Literal["spline"] = "spline"
    degree: int = Field(ge=1, le=7)
    control_points: list[Point] = Field(min_length=2)
    knots: list[float]
    weights: list[float] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_nurbs(self):
        count = len(self.control_points)
        if count < self.degree + 1:
            raise ValueError("样条控制点数必须至少为阶数加一")
        if len(self.knots) != count + self.degree + 1:
            raise ValueError("样条节点数必须等于控制点数 + 阶数 + 1")
        if any(b < a for a, b in zip(self.knots, self.knots[1:])) or self.knots[-1] <= self.knots[0]:
            raise ValueError("样条节点必须非递减且首尾不相同")
        if any(abs(value - self.knots[0]) > 1e-12 for value in self.knots[:self.degree + 1]) or any(abs(value - self.knots[-1]) > 1e-12 for value in self.knots[-(self.degree + 1):]):
            raise ValueError("样条 v1 仅支持首尾节点重复 p+1 次的夹持 NURBS")
        if self.weights and (len(self.weights) != count or any(weight <= 0 for weight in self.weights)):
            raise ValueError("样条权重必须与同数量控制点一一对应且全部为正")
        return self

    def endpoints_mm(self) -> tuple[tuple[float, float], tuple[float, float]]:
        return (float(self.control_points[0].x), float(self.control_points[0].y)), (float(self.control_points[-1].x), float(self.control_points[-1].y))


CurveSegment = Annotated[Union[LineSegment, ArcSegment, EllipseArcSegment, SplineSegment], Field(discriminator="kind")]


class CurveLoop(Record):
    segments: list[CurveSegment] = Field(min_length=1)

    @model_validator(mode="after")
    def closed_continuous(self):
        endpoints: list[tuple[tuple[int, int], tuple[int, int]]] = []
        for segment in self.segments:
            if isinstance(segment, LineSegment):
                start, end = segment.endpoints()
            else:
                raw_start, raw_end = segment.endpoints_mm()
                start, end = _rounded_point(*raw_start), _rounded_point(*raw_end)
            endpoints.append((start, end))
        for index, (_, end) in enumerate(endpoints):
            next_start = endpoints[(index + 1) % len(endpoints)][0]
            if math.dist(end, next_start) > CURVE_CLOSE_TOLERANCE_UM:
                raise ValueError(f"曲线环第 {index + 1} 段终点与下一段起点不连续")
        return self


class CurvedPartGeometry(Record):
    outer: CurveLoop
    holes: list[CurveLoop] = Field(default_factory=list)
    schema_version: Literal["curve-geometry-v1"] = "curve-geometry-v1"


class PartRevision(Record):
    id: str = Field(default_factory=lambda: new_id("part"))
    project_id: str
    source_document_id: str
    code: str
    name: str
    revision: int = 1
    outline: list[Point]
    curved_geometry: CurvedPartGeometry | None = None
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
    measured_width_um: int | None = None
    measured_height_um: int | None = None
    corrected_by: str | None = None
    corrected_at: datetime | None = None
    correction_note: str = ""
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
    kind: Literal["drawing", "scan", "reference", "dxf", "original_dxf", "pdf", "csv", "model-input"]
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
    kind: Literal["chat", "drawing_analysis", "original_dxf_pending", "original_dxf_ready", "original_dxf_confirmed", "original_dxf_reply"] = "chat"
    metadata: dict[str, Any] = Field(default_factory=dict)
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


class OriginalDxfJob(Record):
    """一张原始图纸在项目助理中的原位 DXF 生成任务。"""

    id: str = Field(default_factory=lambda: new_id("dxj"))
    project_id: str
    artifact_id: str
    conversation_id: str
    suggested_filename: str
    status: Literal["ready", "generating", "generated", "review", "confirmed", "failed"] = "ready"
    current_revision: int = 0
    confirmed_revision: int | None = None
    confirmed_by: str | None = None
    confirmed_at: datetime | None = None
    codex_thread_id: str = ""
    last_error: str = ""
    created_by: str = "local"
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class OriginalDxfRevision(Record):
    """本地 Codex 生成的不可覆盖原位 DXF 版本；交付状态由浏览器实际写入后回报。"""

    id: str = Field(default_factory=lambda: new_id("dxv"))
    project_id: str
    job_id: str
    revision: int = Field(ge=1)
    artifact_id: str
    sha256: str
    filename: str
    size_bytes: int = Field(ge=1)
    assistant_note: str = ""
    codex_thread_id: str = ""
    status: Literal["generated", "delivered", "confirmed", "superseded"] = "generated"
    delivered_name: str = ""
    delivered_at: datetime | None = None
    created_at: datetime = Field(default_factory=utcnow)

