from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..config import Settings
from ..infrastructure.ai_gateway import MultimodalGateway
from ..infrastructure.codex_cli import LocalCodexRunner
from ..infrastructure.repository import ArtifactStore, Repository
from .assistant import AssistantService
from .delivery import DeliveryService
from .original_dxf import OriginalDxfService
from .planner import PlanningService
from .review import ReviewService
from .scan_cleanup import ScanCleanupService
from .slabs import SlabService


@dataclass
class Runtime:
    settings: Settings
    repo: Repository
    artifacts: ArtifactStore
    review: ReviewService
    slabs: SlabService
    planner: PlanningService
    delivery: DeliveryService
    assistant: AssistantService
    scan_cleanups: ScanCleanupService
    original_dxf: OriginalDxfService

    @classmethod
    def create(cls, settings: Settings, gateway: MultimodalGateway | None = None, codex_runner: object | None = None) -> "Runtime":
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        repo = Repository(settings.data_dir / "naturestone.sqlite3")
        artifacts = ArtifactStore(settings.data_dir / "artifacts")
        review = ReviewService(repo, artifacts)
        scan_cleanups = ScanCleanupService(repo, artifacts, settings.data_dir / "scan_cleanups")
        slabs = SlabService(repo, on_confirmed=scan_cleanups.archive_confirmed_slab)
        planner = PlanningService(repo)
        delivery = DeliveryService(repo, artifacts, planner)
        assistant = AssistantService(repo, artifacts, gateway or MultimodalGateway(settings), planner)
        project_root = Path(__file__).resolve().parents[3]
        original_dxf = OriginalDxfService(repo, artifacts, codex_runner or LocalCodexRunner(settings), settings.data_dir / "original_dxf_jobs", project_root)
        return cls(settings, repo, artifacts, review, slabs, planner, delivery, assistant, scan_cleanups, original_dxf)

    def close(self) -> None:
        self.repo.close()

