from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import numpy as np
from PIL import Image
import pytest

from naturestone.application.scan_cleanup import analyze_lab_tones, rgb_to_lab
from naturestone.domain.errors import Conflict


def synthetic_scan() -> tuple[bytes, np.ndarray]:
    rgb = np.full((1280, 1919, 3), (8, 9, 10), dtype=np.uint8)
    rgb[80:1120, 120:1800] = (210, 200, 190)
    buffer = io.BytesIO()
    Image.fromarray(rgb, "RGB").save(buffer, format="PNG", optimize=True)
    return buffer.getvalue(), rgb


def prepare_cleanup(runtime, project):
    data, rgb = synthetic_scan()
    record = runtime.scan_cleanups.create(project.id, "189_合成扫描.png", data, actor="cleaner", pixels_per_tick=10.0, origin_x_px=100.0, origin_y_px=1200.0)
    return record, data, rgb


def test_rgb_to_lab_reference_values_and_lab_tone_layers_are_separate():
    known = rgb_to_lab(np.array([[255, 255, 255], [0, 0, 0], [128, 128, 128]], dtype=np.uint8))
    assert np.allclose(known[0], [100, 0, 0], atol=0.02)
    assert np.allclose(known[1], [0, 0, 0], atol=0.02)
    assert abs(float(known[2, 0]) - 53.585) < 0.05
    rgb = np.empty((180, 260, 3), dtype=np.uint8)
    rgb[:] = (190, 185, 180)
    rgb[30:145, 20:90] = (235, 229, 222)      # 偏亮
    rgb[35:150, 180:245] = (116, 111, 108)    # 偏暗
    rgb[65:130, 105:140] = (225, 175, 132)    # 偏暖
    rgb[20:55, 105:165] = (149, 202, 191)     # 偏冷
    original = rgb.copy()
    result = analyze_lab_tones(rgb, np.full((180, 260), 255, dtype=np.uint8), mm_per_px=(2.0, 2.0))
    assert np.array_equal(rgb, original), "Lab 分析不得改写原始 RGB"
    assert result.overlay.shape == (180, 260, 4) and result.overlay.dtype == np.uint8
    assert result.labels.shape == (180, 260)
    classes = result.summary["classes"]
    assert all(classes[key]["pixels"] > 0 for key in ("lighter", "darker", "warmer", "cooler"))
    # 每种半透明颜色只存在独立 RGBA 复核图层，半透明度不是 255。
    for value in range(1, 5):
        selected = result.labels == value
        assert selected.any()
        assert np.all(result.overlay[selected, 3] < 255)
        assert np.all(result.overlay[selected, 3] == result.summary["classes"][("lighter", "darker", "warmer", "cooler")[value - 1]]["overlay_alpha"])
    assert np.all(result.overlay[result.labels == 0] == 0)
    assert result.summary["overlay_baked_into_base"] is False
    assert result.summary["channels_used"] == ["L*", "a*", "b*"]


def test_cleanup_workspace_preserves_original_and_hides_lab_overlay_after_review(runtime, project):
    record, original_bytes, original_rgb = prepare_cleanup(runtime, project)
    directory = runtime.scan_cleanups.root / record.id
    assert record.status == "contour_ready"
    assert record.width_px == 1919 and record.height_px == 1280
    assert record.original_sha256 == hashlib.sha256(original_bytes).hexdigest()
    assert (directory / record.layers["original"]).read_bytes() == original_bytes
    assert 3300 < record.measurement["width_mm"] < 3400
    assert 2000 < record.measurement["height_mm"] < 2100
    assert record.usable_area_m2 and record.usable_area_m2 < record.measurement["area_m2"]
    assert len(record.outline_px) > 3 and len(record.outline_mm) == len(record.outline_px)
    assert record.lab_review.status == "candidate" and record.lab_review.overlay_visible is True
    for key in ("original", "contour_overlay", "contour_mask", "usable_mask", "final_effect_base", "lab_overlay", "lab_labels"):
        path, _ = runtime.scan_cleanups.layer_path(record.id, key)
        with Image.open(path) as image:
            assert image.size == (1919, 1280)
    with pytest.raises(Conflict, match="Lab"):
        runtime.scan_cleanups.confirm(record.id, actor="reviewer")
    reviewed = runtime.scan_cleanups.confirm_lab(record.id, actor="reviewer")
    assert reviewed.lab_review.status == "confirmed"
    assert reviewed.lab_review.overlay_visible is False
    assert reviewed.lab_review.reviewed_by == "reviewer"
    # 复核图层仍留档供审计，但最终底图不含任何半透明色；RGB 与扫描像素一致。
    assert (directory / reviewed.layers["lab_overlay"]).is_file()
    with Image.open(directory / reviewed.layers["final_effect_base"]) as base:
        actual = np.asarray(base)
        assert base.mode == "RGBA"
        assert np.array_equal(actual[..., :3], original_rgb)
        assert np.all(actual[:70, :, 3] == 0)


def test_manual_colored_defects_are_persisted_and_become_confirmed_slab_restrictions(runtime, project):
    record, _, _ = prepare_cleanup(runtime, project)
    runtime.scan_cleanups.confirm_lab(record.id, actor="reviewer")
    strokes = [
        {"kind": "crack", "width_px": 16, "points": [[300, 200], [360, 230], [420, 250]], "note": "贯穿细裂"},
        {"kind": "hole", "width_px": 18, "points": [[700, 600]], "note": "小孔"},
    ]
    annotated = runtime.scan_cleanups.save_defects(record.id, strokes, actor="cleaner")
    assert [d.kind for d in annotated.defects] == ["crack", "hole"]
    assert [d.color_hex for d in annotated.defects] == ["#EF4444", "#84CC16"]
    assert annotated.defects[0].points[0] == [300.0, 200.0]
    directory = runtime.scan_cleanups.root / record.id
    for key in ("defect_overlay", "defect_mask", "defect_crack_mask", "defect_hole_mask"):
        path, _ = runtime.scan_cleanups.layer_path(record.id, key)
        with Image.open(path) as image:
            assert image.size == (1919, 1280)
    with Image.open(directory / annotated.layers["defect_mask"]) as mask:
        values = np.asarray(mask)
        assert values[215, 330] == 255
        assert values[600, 700] == 255
        assert values[900, 1000] == 0
    final = runtime.scan_cleanups.confirm(record.id, actor="reviewer")
    assert final.status == "confirmed" and final.lab_review.overlay_visible is False
    assert final.slab_revision_id
    slab = runtime.slabs.get(final.slab_revision_id)
    assert slab.status == "confirmed" and slab.scan_cleanup_id == record.id
    assert len(slab.restrictions) == 2
    assert {region.kind for region in slab.restrictions} == {"crack", "hole"}
    assert all(region.status == "confirmed" and len(region.outline) >= 3 for region in slab.restrictions)
    manifest = json.loads((directory / "cleanup_manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == "naturestone.scan-cleanup.v1"
    assert manifest["record"]["status"] == "confirmed"
    avoidance = json.loads((directory / "avoidance_mm.json").read_text(encoding="utf-8"))
    assert len(avoidance["zones"]) == 2
    assert (directory / "cleanup_manifest.json").stat().st_size > 1000
    with pytest.raises(Conflict):
        runtime.scan_cleanups.save_defects(record.id, strokes[:1], actor="cleaner")


def test_cleanup_api_is_a_separate_project_endpoint(tmp_path):
    from fastapi.testclient import TestClient
    from naturestone.api import create_app
    from naturestone.config import Settings

    data, _ = synthetic_scan()
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        project = client.post("/api/projects", json={"name": "清理分项"}).json()
        uploaded = client.post(f"/api/projects/{project['id']}/scan-cleanups", params={"filename": "slab.png", "label": "A01"}, content=data, headers={"Content-Type": "application/octet-stream"})
        assert uploaded.status_code == 200, uploaded.text
        cleanup = uploaded.json()["cleanup"]
        assert cleanup["lab_review"]["status"] == "candidate"
        workspace = client.get(f"/api/projects/{project['id']}").json()
        assert len(workspace["scan_cleanups"]) == 1 and workspace["slabs"] == []
        layer = client.get(f"/api/scan-cleanups/{cleanup['id']}/layers/lab_overlay")
        assert layer.status_code == 200 and layer.content.startswith(b"\x89PNG")
        reopened = client.post(f"/api/scan-cleanups/{cleanup['id']}/recognize", json={"pixels_per_tick": 10.0, "origin_x_px": 100.0, "origin_y_px": 1200.0})
        assert reopened.status_code == 200 and reopened.json()["width_px"] == 1919
        accepted = client.post(f"/api/scan-cleanups/{cleanup['id']}/lab/confirm")
        assert accepted.status_code == 200 and accepted.json()["lab_review"]["overlay_visible"] is False
        saved = client.put(f"/api/scan-cleanups/{cleanup['id']}/defects", json={"strokes": [{"kind": "edge_damage", "width_px": 10, "points": [[150, 100], [170, 100]]}]})
        assert saved.status_code == 200, saved.text
        done = client.post(f"/api/scan-cleanups/{cleanup['id']}/confirm")
        assert done.status_code == 200, done.text
        assert done.json()["status"] == "confirmed"
        workspace = client.get(f"/api/projects/{project['id']}").json()
        assert len(workspace["slabs"]) == 1 and workspace["slabs"][0]["scan_cleanup_id"] == cleanup["id"]
