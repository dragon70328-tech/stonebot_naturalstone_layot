from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    ai_base_url: str = ""
    ai_api_key: str = ""
    ai_model: str = ""
    ai_timeout_seconds: float = 45.0
    codex_command: str = ""
    codex_timeout_seconds: int = 600

    @property
    def ai_enabled(self) -> bool:
        return bool(self.ai_base_url and self.ai_api_key and self.ai_model)

    @property
    def codex_enabled(self) -> bool:
        return True

    @classmethod
    def from_env(cls) -> "Settings":
        default_data = Path(__file__).resolve().parents[2] / "data"
        return cls(
            data_dir=Path(os.getenv("NATURESTONE_DATA_DIR", str(default_data))),
            ai_base_url=os.getenv("NATURESTONE_AI_BASE_URL", "").rstrip("/"),
            ai_api_key=os.getenv("NATURESTONE_AI_API_KEY", ""),
            ai_model=os.getenv("NATURESTONE_AI_MODEL", ""),
            ai_timeout_seconds=float(os.getenv("NATURESTONE_AI_TIMEOUT", "45")),
            codex_command=os.getenv("NATURESTONE_CODEX_COMMAND", ""),
            codex_timeout_seconds=int(os.getenv("NATURESTONE_CODEX_TIMEOUT", "600")),
        )

