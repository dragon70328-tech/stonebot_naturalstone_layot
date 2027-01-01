from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from naturestone.application.runtime import Runtime
from naturestone.config import Settings
from naturestone.domain.errors import AssistantUnavailable, Conflict, Forbidden
from naturestone.domain.models import EffectRequirement, Project


class FakeGateway:
    enabled = True

    def __init__(self):
        self.settings = Settings(data_dir=Path("unused"), ai_base_url="http://fake", ai_api_key="fake", ai_model="vision-test")
        self.calls = []

    def image_url(self, data, media):
        return f"data:{media};base64,ZmFrZQ=="

    def complete_json(self, messages, *, task):
        self.calls.append(task)
        if task == "project_chat":
            return {"reply": "可以更偏重效果；草案需你确认。", "evidence": [{"kind": "calculation", "note": "当前项目快照"}], "proposal": {"kind": "update_effect_weights", "summary": "提高纹理与连续性权重", "payload": {"weights": {"color": 0.2, "vein": 0.4, "continuity": 0.3, "yield_focus": 0.1}}}}, {"usage": {"total_tokens": 20}}
        if task == "visual_observation":
            return {"observations": [{"semantic": "crack", "value": "疑似细裂", "region": [10, 10, 80, 30], "confidence": 0.72}]}, {"usage": {}}
        raise AssertionError(task)


def test_ai_can_only_propose_and_human_confirms(tmp_path):
    gateway = FakeGateway()
    rt = Runtime.create(Settings(data_dir=tmp_path), gateway=gateway)
    project = Project(name="AI项目")
    rt.repo.put("project", project)
    thread = rt.assistant.create_thread(project.id, "alice")
    result = rt.assistant.send(thread.id, "更重视连纹和效果", "alice")
    proposal = result["proposal"]
    assert proposal.status == "pending"
    assert rt.repo.list("effect", EffectRequirement, project_id=project.id) == []
    with pytest.raises(Forbidden):
        rt.assistant.confirm(proposal.id, "viewer", "viewer")
    applied = rt.assistant.confirm(proposal.id, "bob", "editor")
    assert applied.status == "confirmed"
    effect = rt.planner.get_effect(applied.applied_result["effect_id"])
    assert effect.confirmed_by == "bob"
    assert effect.weights.vein == 0.4
    with pytest.raises(Conflict):
        rt.assistant.confirm(proposal.id, "bob", "editor")
    rt.close()


def test_visual_result_is_candidate_and_unconfigured_model_fails_closed(tmp_path):
    gateway = FakeGateway()
    rt = Runtime.create(Settings(data_dir=tmp_path), gateway=gateway)
    project = Project(name="观察")
    rt.repo.put("project", project)
    art = rt.review.save_original(project.id, "slab.png", b"\x89PNG\r\n\x1a\nplaceholder", "scan")
    obs = rt.assistant.observe(project.id, art.id)
    assert len(obs) == 1
    assert obs[0].status == "candidate"
    assert obs[0].linked is False
    rt.close()
    offline = Runtime.create(Settings(data_dir=tmp_path))
    with pytest.raises(AssistantUnavailable):
        offline.assistant.observe(project.id, art.id)
    offline.close()


def test_visual_observation_converts_tiff_to_png_for_model(tmp_path):
    from PIL import Image

    gateway = FakeGateway()
    seen = {}

    def capture(data, media):
        seen["data"], seen["media"] = data, media
        return gateway_image_url(data, media)

    def gateway_image_url(data, media):
        import base64

        return f"data:{media};base64,{base64.b64encode(data).decode('ascii')}"

    gateway.image_url = capture
    rt = Runtime.create(Settings(data_dir=tmp_path), gateway=gateway)
    project = Project(name="TIFF 观察")
    rt.repo.put("project", project)
    buffer = io.BytesIO()
    Image.new("RGB", (96, 80), (128, 136, 144)).save(buffer, format="TIFF")
    art = rt.review.save_original(project.id, "slab.TIFF", buffer.getvalue(), "scan")
    assert art.media_type == "image/tiff"
    observations = rt.assistant.observe(project.id, art.id)
    assert len(observations) == 1 and observations[0].status == "candidate"
    assert seen["media"] == "image/png" and seen["data"].startswith(b"\x89PNG\r\n\x1a\n")
    rt.close()

