from __future__ import annotations

from dataclasses import dataclass

from ..config import Settings
from ..infrastructure.ai_gateway import MultimodalGateway
from ..infrastructure.repository import ArtifactStore, Repository
from .assistant import AssistantService
from .delivery import DeliveryService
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

    @classmethod
    def create(cls, settings: Settings, gateway: MultimodalGateway | None = None) -> "Runtime":
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        repo = Repository(settings.data_dir / "naturestone.sqlite3")
        artifacts = ArtifactStore(settings.data_dir / "artifacts")
        review = ReviewService(repo, artifacts)
        slabs = SlabService(repo)
        planner = PlanningService(repo)
        delivery = DeliveryService(repo, artifacts, planner)
        assistant = AssistantService(repo, artifacts, gateway or MultimodalGateway(settings), planner)
        scan_cleanups = ScanCleanupService(repo, artifacts, settings.data_dir / "scan_cleanups")
        return cls(settings, repo, artifacts, review, slabs, planner, delivery, assistant, scan_cleanups)

    def close(self) -> None:
        self.repo.close()

