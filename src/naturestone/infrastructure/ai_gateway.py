from __future__ import annotations

import json
import re
from typing import Any

import httpx

from ..config import Settings
from ..domain.errors import AssistantUnavailable


class MultimodalGateway:
    """OpenAI-compatible vision/chat adapter.

    The gateway returns parsed JSON and usage only. It cannot write domain data.
    """

    def __init__(self, settings: Settings):
        self.settings = settings

    @property
    def enabled(self) -> bool:
        return self.settings.ai_enabled

    def complete_json(self, messages: list[dict[str, Any]], *, task: str) -> tuple[dict[str, Any], dict[str, Any]]:
        if not self.enabled:
            raise AssistantUnavailable("未配置多模态模型；请设置 NATURESTONE_AI_BASE_URL、API_KEY 与 MODEL")
        endpoint = self.settings.ai_base_url + "/chat/completions"
        payload = {
            "model": self.settings.ai_model,
            "messages": messages,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
        }
        try:
            response = httpx.post(endpoint, headers={"Authorization": f"Bearer {self.settings.ai_api_key}"}, json=payload, timeout=self.settings.ai_timeout_seconds)
            response.raise_for_status()
            body = response.json()
            content = body["choices"][0]["message"]["content"]
            parsed = self._parse(content)
            return parsed, {"usage": body.get("usage", {}), "task": task}
        except AssistantUnavailable:
            raise
        except Exception as exc:
            raise AssistantUnavailable(f"模型服务不可用：{type(exc).__name__}") from exc

    @staticmethod
    def _parse(content: Any) -> dict[str, Any]:
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        if not isinstance(content, str):
            raise ValueError("model response is not text")
        text = content.strip()
        fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.DOTALL)
        if fenced:
            text = fenced.group(1)
        value = json.loads(text)
        if not isinstance(value, dict):
            raise ValueError("model response must be a JSON object")
        return value

    def image_url(self, data: bytes, media_type: str) -> str:
        import base64

        return f"data:{media_type};base64,{base64.b64encode(data).decode('ascii')}"

