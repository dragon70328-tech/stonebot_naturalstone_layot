from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import numpy as np
from PIL import Image
import pytest

from naturestone.application.scan_cleanup import analyze_lab_tones, rgb_to_lab
from naturestone.domain.errors import Conflict, InvalidGeometry


def synthetic_scan() -> tuple[bytes, np.ndarray]:
    rgb = np.full((1280, 1919, 3), (8, 9, 10), dtype=np.uint8)
    rgb[80:1120, 120:1800] = (210, 200, 190)
    buffer = io.BytesIO()
    Image.fromarray(rgb, "RGB").save(buffer, format="PNG", optimize=True)
    return buffer.getvalue(), rgb


def test_scan_upload_accepts_jpg_jpeg_png_and_tiff_originals(runtime, project, monkeypatch):
    # 此用例只验证格式入口、原件保真与媒体类型；实际识别在下方 TIFF 全链路用例中验证。
    monkeypatch.setattr(type(runtime.scan_cleanups), "recognize", lambda self, cleanup_id, **kwargs: self.get(cleanup_id))
    image = Image.new("RGB", (96, 80), (146, 152, 158))
    cases = [
        ("板块.jpg", "JPEG", "image/jpeg", ".jpg"),
        ("板块.JPEG", "JPEG", "image/jpeg", ".jpg"),
        ("板块.PNG", "PNG", "image/png", ".png"),
        ("板块.tif", "TIFF", "image/tiff", ".tif"),
        ("板块.TIFF", "TIFF", "image/tiff", ".tiff"),
    ]
    for filename, image_format, media_type, stored_suffix in cases:
        buffer = io.BytesIO()
        image.save(buffer, format=image_format)
        original = buffer.getvalue()
        record = runtime.scan_cleanups.create(project.id, filename, original, actor="tester", label="验收板")
        assert record.original_filename == filename
        assert record.original_media_type == media_type
        assert Path(record.layers["original"]).suffix == stored_suffix
        path, served_media = runtime.scan_cleanups.layer_path(record.id, "original")
        assert served_media == media_type and path.read_bytes() == original
        assert hashlib.sha256(path.read_bytes()).hexdigest() == record.original_sha256


def test_tiff_scan_runs_full_recognition_and_produces_browser_png_layers(runtime, project):
    png_data, rgb = synthetic_scan()
    assert png_data.startswith(b"\x89PNG\r\n\x1a\n")
    buffer = io.BytesIO()
    Image.fromarray(rgb, "RGB").save(buffer, format="TIFF", compression="tiff_lzw")
    original = buffer.getvalue()
    assert original.startswith((b"II*\x00", b"MM\x00*"))

    record = runtime.scan_cleanups.create(project.id, "鱼肚白_200.TIFF", original, actor="tester", pixels_per_tick=10.0, origin_x_px=100.0, origin_y_px=1200.0)

    assert record.status == "contour_ready" and record.lab_review.status == "candidate"
    assert record.original_media_type == "image/tiff" and record.layers["original"].endswith(".tiff")
    original_path, original_media = runtime.scan_cleanups.layer_path(record.id, "original")
    assert original_media == "image/tiff" and original_path.read_bytes() == original
    for key in ("contour_overlay", "contour_mask", "usable_mask", "final_effect_base", "lab_overlay"):
        path, media = runtime.scan_cleanups.layer_path(record.id, key)
        assert media == "image/png"
        with Image.open(path) as derived:
            assert derived.size == (1919, 1280) and derived.format == "PNG"
    with Image.open(runtime.scan_cleanups.layer_path(record.id, "final_effect_base")[0]) as base:
        assert base.mode == "RGBA"

    # TIFF 档案同样可以完成人工门、归档和重新打开；恢复出的仍是原 TIFF 字节。
    runtime.scan_cleanups.confirm_lab(record.id, actor="reviewer")
    runtime.scan_cleanups.judge_color_difference(record.id, "not_color_difference", actor="reviewer")
    confirmed = runtime.scan_cleanups.confirm(record.id, actor="reviewer")
    assert confirmed.status == "confirmed" and confirmed.slab_revision_id
    runtime.slabs.confirm(confirmed.slab_revision_id, "reviewer")
    archived = runtime.scan_cleanups.get(record.id)
    assert archived.archive_image_path is None and archived.layers == {}
    assert runtime.scan_cleanups.render_archive_png(confirmed.slab_revision_id).startswith(b"\x89PNG\r\n\x1a\n")
    reopened = runtime.scan_cleanups.reopen_archived(record.id, actor="reviewer")
    assert reopened.status == "contour_ready" and reopened.original_media_type == "image/tiff"
    assert reopened.layers["original"].endswith(".tiff")
    restored_path, restored_media = runtime.scan_cleanups.layer_path(reopened.id, "original")
    assert restored_media == "image/tiff" and restored_path.read_bytes() == original


def test_multiframe_tiff_is_rejected_explicitly(runtime, project):
    first = Image.new("RGB", (96, 80), (120, 130, 140))
    second = Image.new("RGB", (96, 80), (170, 160, 150))
    buffer = io.BytesIO()
    first.save(buffer, format="TIFF", save_all=True, append_images=[second])
    with pytest.raises(InvalidGeometry, match="单页"):
        runtime.scan_cleanups.create(project.id, "多页扫描.tiff", buffer.getvalue(), actor="tester")
    assert runtime.scan_cleanups.list(project.id) == []


def test_measurement_notes_never_overlap_outline_bbox():
    from naturestone.application.scan_measure import _draw_measurement_notes

    title = "200 · 天然大板轮廓测量"
    details = ["外接尺寸 3300 × 2264 mm   板面净面积 7.1762 m²", "橙线内侧为可切割区：轮廓向内 5 mm · 可用面积 7.1190 m²"]
    # 200号板顶部只有约44 px，必须转入轮廓外右侧暗带。
    tight_top = Image.new("RGB", (1919, 1280), (220, 220, 220))
    tight_outline = [(43.5, 44.5), (1778.5, 44.5), (1778.5, 1234.5), (43.5, 1234.5)]
    tight_layout = _draw_measurement_notes(tight_top, title=title, details=details, outline_px=tight_outline)
    assert tight_layout["placement"] == "right"
    left, top, right, bottom = tight_layout["panel_bbox"]
    assert left > 1778.5 and right <= 1919 and 0 <= top < bottom <= 1280

    # 顶部暗边足够时保持在轮廓上方横排，同样不能压到外接框。
    roomy_top = Image.new("RGB", (1919, 1280), (220, 220, 220))
    roomy_outline = [(39.5, 177.5), (1877.5, 177.5), (1877.5, 1238.5), (39.5, 1238.5)]
    roomy_layout = _draw_measurement_notes(roomy_top, title=title, details=details, outline_px=roomy_outline)
    assert roomy_layout["placement"] == "top"
    left, top, right, bottom = roomy_layout["panel_bbox"]
    assert bottom <= 177.5 and 0 <= left < right <= 1919


def test_unlabeled_slab_archives_on_demand_without_uncategorized_folder(runtime, project):
    data, _ = synthetic_scan()
    record = runtime.scan_cleanups.create(project.id, "扫描板_200.png", data, actor="tester", label="200", pixels_per_tick=10.0, origin_x_px=100.0, origin_y_px=1200.0)
    runtime.scan_cleanups.confirm_lab(record.id, actor="reviewer")
    runtime.scan_cleanups.judge_color_difference(record.id, "not_color_difference", actor="reviewer")
    confirmed = runtime.scan_cleanups.confirm(record.id, actor="reviewer")
    assert confirmed.archive_base_sha256
    approved = runtime.slabs.confirm(confirmed.slab_revision_id, "reviewer")
    archived = runtime.scan_cleanups.get(record.id)
    assert archived.archive_base_sha256 and archived.archive_image_path is None and archived.layers == {}
    uncategorized = runtime.scan_cleanups.root.parent / "cleanups" / "未分类"
    assert not uncategorized.exists()
    draft_png = runtime.scan_cleanups.render_archive_png(approved.id)
    assert draft_png.startswith(b"\x89PNG\r\n\x1a\n")
    assert runtime.scan_cleanups.refresh_archive_display(approved.id) is None
    assert not uncategorized.exists()
    reopened = runtime.scan_cleanups.reopen_archived(record.id, actor="reviewer")
    assert reopened.status == "contour_ready" and reopened.archive_base_sha256


def test_lab_tolerance_groups_follow_delta_e2_and_depth_band(runtime):
    from naturestone.domain.models import Project
    from naturestone.domain.scan_cleanup import ScanCleanupRecord

    project = Project(name="容差校准", created_by="tester")
    runtime.repo.put("project", project)
    measured = {
        "189": [94.2776, -0.1557, 1.0499], "195": [95.8149, 0.7870, -1.4278],
        "196": [95.3617, -0.3182, 1.9615], "197": [95.2931, -0.3235, 1.9402],
        "198": [92.9087, -0.0183, 1.0865], "199": [92.9164, -0.0183, 1.0866],
        "200": [92.3782, -0.2789, 0.9877],
    }
    records = {}
    for label, lab in measured.items():
        record = ScanCleanupRecord(project_id=project.id, label=label, original_filename=label + ".jpg", original_sha256="fixture-" + label, original_media_type="image/jpeg", width_px=1919, height_px=1280, status="contour_ready", lab_review={"status": "candidate", "summary": {"baseline_lab_median": lab}})
        runtime.repo.put("scan_cleanup", record, project_id=project.id); records[label] = record
    grouped = {item.label: item.base_color_tolerance for item in runtime.scan_cleanups.recompute_color_tolerance(project.id)}
    # ΔE*≤2：195与其余六张不相容，单独一组；六张全部在共同组中心容差内。
    assert grouped["195"].group_size == 1
    assert grouped["195"].group_label.endswith("A")
    assert all(grouped[key].group_size == 6 and grouped[key].group_id == grouped["189"].group_id for key in ("189", "196", "197", "198", "199", "200"))
    assert grouped["189"].group_label.endswith("B")
    assert all(grouped[key].distance_to_center_delta_e <= 2.0 for key in ("189", "196", "197", "198", "199", "200"))
    assert abs(grouped["195"].nearest_other_group_delta_e - 3.537) < 0.02
    assert grouped["195"].nearest_other_group_delta_e > 2.0
    # ΔL*3～4为深浅过渡带；195相对最近六张组中心ΔL*<3，区别主要是色偏。
    assert grouped["195"].depth_relation == "near_depth"
    assert grouped["200"].depth_relation == "transition_depth_3_to_4"
    assert abs(grouped["200"].nearest_other_group_delta_l) > 3.0
    assert all(item.base_shade is None for item in runtime.scan_cleanups.list(project.id))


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
    rgb[:] = (198, 193, 188)
    # 两片宽阔的底色深浅变化，内部保留足够面积供连续底色面估计。
    rgb[52:168, 22:92] = (226, 221, 216)      # 整片底色偏浅
    rgb[52:168, 176:242] = (163, 158, 153)    # 整片底色偏深
    # 一条狭窄的深灰石纹穿过底色；它是纹理，不是色差。
    rgb[48:51, 18:245] = (92, 92, 94)
    rgb[49, 18:245] = (88, 88, 90)
    original = rgb.copy()
    result = analyze_lab_tones(rgb, np.full((180, 260), 255, dtype=np.uint8), mm_per_px=(2.0, 2.0))
    assert np.array_equal(rgb, original), "Lab 分析不得改写原始 RGB"
    assert result.overlay.shape == (180, 260, 4) and result.overlay.dtype == np.uint8
    assert result.labels.shape == (180, 260)
    assert result.texture_mask.shape == (180, 260) and result.texture_mask.dtype == np.uint8
    classes = result.summary["classes"]
    assert set(classes) == {"lighter", "darker"}
    assert classes["lighter"]["pixels"] > 2000 and classes["darker"]["pixels"] > 2000
    assert result.summary["base_separation"]["texture_pixels"] > 200
    # 穿过两片底色的狭窄石纹被单独识别为纹理，整条带均不得被着成底色色差。
    assert np.all(result.labels[49, 22:240] == 0)
    assert np.all(result.texture_mask[49, 22:240] == 255)
    assert result.summary["algorithm_version"] == "lab-base-tone-v2-texture-separated"
    # 每种半透明颜色只存在独立 RGBA 复核图层，半透明度不是 255。
    for value in (1, 2):
        selected = result.labels == value
        assert selected.any()
        assert np.all(result.overlay[selected, 3] < 255)
        assert np.all(result.overlay[selected, 3] == result.summary["classes"][("lighter", "darker")[value - 1]]["overlay_alpha"])
    assert np.all(result.overlay[result.labels == 0] == 0)
    assert result.summary["overlay_baked_into_base"] is False
    assert result.summary["channels_used"] == ["L*", "a*", "b*"]
    assert result.summary["channel_roles"]["L*"].startswith("恢复底色")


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
    assert record.base_shade is None
    assert record.base_color_tolerance is not None
    assert record.base_color_tolerance.group_size == 1
    assert record.base_color_tolerance.metric == "CIE76_DELTA_E_AB"
    measured_surface = record.lab_review.summary["surface_features"]
    assert measured_surface["source"] == "measured"
    assert measured_surface["mean_lab"] == record.lab_review.summary["baseline_lab_median"]
    assert -90.0 <= measured_surface["vein_angle_deg"] < 90.0
    assert 0.0 <= measured_surface["vein_strength"] <= 1.0
    assert 0.0 <= measured_surface["color_variation"] <= 1.0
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
    # Lab 人工确认还不等于整板定稿：必须另行回答单板是否算色差板。
    with pytest.raises(Conflict, match="单板判定"):
        runtime.scan_cleanups.confirm(record.id, actor="reviewer")
    judged = runtime.scan_cleanups.judge_color_difference(record.id, "not_color_difference", actor="reviewer", note="板内底色自然变化可接受")
    assert judged.color_difference_judgment.status == "not_color_difference"
    assert judged.color_difference_judgment.reviewed_by == "reviewer"
    assert judged.color_difference_judgment.reviewed_at is not None
    assert judged.color_difference_judgment.note == "板内底色自然变化可接受"
    # 复核图层仍留档供审计，但最终底图不含任何半透明色；RGB 与扫描像素一致。
    assert (directory / reviewed.layers["lab_overlay"]).is_file()
    with Image.open(directory / reviewed.layers["final_effect_base"]) as base:
        actual = np.asarray(base)
        assert base.mode == "RGBA"
        assert np.array_equal(actual[..., :3], original_rgb)
        assert np.all(actual[:70, :, 3] == 0)


def test_manual_colored_defects_are_persisted_and_become_confirmed_slab_restrictions(runtime, project):
    record, _, _ = prepare_cleanup(runtime, project)
    record.label = "189 · 鱼肚白"
    record = runtime.scan_cleanups._save(record)
    runtime.scan_cleanups.confirm_lab(record.id, actor="reviewer")
    runtime.scan_cleanups.judge_color_difference(record.id, "color_difference", actor="reviewer", note="板内底色不均，单独归类")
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
    assert final.color_difference_judgment.status == "color_difference"
    assert final.slab_revision_id
    slab = runtime.slabs.get(final.slab_revision_id)
    # 清理确认后系统自动建立实测大板草稿，人工在“天然大板建档”只做审核。
    assert slab.status == "draft" and slab.confirmed_by is None and slab.scan_cleanup_id == record.id
    assert slab.surface.source == "measured"
    measured = final.lab_review.summary["surface_features"]
    assert slab.surface.mean_lab == measured["mean_lab"]
    assert slab.surface.vein_angle_deg == measured["vein_angle_deg"]
    assert slab.surface.vein_strength == measured["vein_strength"]
    assert slab.surface.color_variation == measured["color_variation"]
    assert len(slab.restrictions) == 2
    assert {region.kind for region in slab.restrictions} == {"crack", "hole"}
    assert all(region.status == "confirmed" and len(region.outline) >= 3 for region in slab.restrictions)
    manifest = json.loads((directory / "cleanup_manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == "naturestone.scan-cleanup.v2"
    assert manifest["record"]["status"] == "confirmed"
    assert manifest["record"]["color_difference_judgment"]["status"] == "color_difference"
    assert manifest["record"]["base_color_tolerance"]["group_id"] == final.base_color_tolerance.group_id
    assert manifest["record"]["base_color_tolerance"]["accept_delta_e"] == 2.0
    avoidance = json.loads((directory / "avoidance_mm.json").read_text(encoding="utf-8"))
    assert len(avoidance["zones"]) == 2
    assert (directory / "cleanup_manifest.json").stat().st_size > 1000
    reviewed_slab = runtime.slabs.confirm(slab.id, "archive-reviewer")
    assert reviewed_slab.status == "confirmed" and reviewed_slab.confirmed_by == "archive-reviewer"
    # 审核通过后过程目录整体删除，只剩按材质/容差组/板号命名的最终RGBA图片。
    archived = runtime.scan_cleanups.get(record.id)
    assert archived.layers.keys() == {"final_effect_base"}
    archived_path = Path(archived.layers["final_effect_base"])
    assert archived_path.is_file() and archived_path.parent.name == "A组"
    with Image.open(archived_path) as image:
        assert image.mode == "RGBA" and image.size == (1919, 1280)
    assert not directory.exists()
    with pytest.raises(Conflict):
        runtime.scan_cleanups.save_defects(record.id, strokes[:1], actor="cleaner")


def test_cleanup_api_is_a_separate_project_endpoint(tmp_path):
    from fastapi.testclient import TestClient
    from naturestone.api import create_app
    from naturestone.config import Settings

    data, _ = synthetic_scan()
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        project = client.post("/api/projects", json={"name": "清理分项"}).json()
        uploaded = client.post(f"/api/projects/{project['id']}/scan-cleanups", params={"filename": "slab.png", "label": "A01 · 鱼肚白"}, content=data, headers={"Content-Type": "application/octet-stream"})
        assert uploaded.status_code == 200, uploaded.text
        cleanup = uploaded.json()["cleanup"]
        assert cleanup["lab_review"]["status"] == "candidate"
        workspace = client.get(f"/api/projects/{project['id']}").json()
        assert len(workspace["scan_cleanups"]) == 1 and workspace["slabs"] == []
        layer = client.get(f"/api/scan-cleanups/{cleanup['id']}/layers/lab_overlay")
        assert layer.status_code == 200 and layer.content.startswith(b"\x89PNG")
        reopened = client.post(f"/api/scan-cleanups/{cleanup['id']}/recognize", json={"pixels_per_tick": 10.0, "origin_x_px": 100.0, "origin_y_px": 1200.0})
        assert reopened.status_code == 200 and reopened.json()["width_px"] == 1919
        tolerance = reopened.json()["base_color_tolerance"]
        assert tolerance["accept_delta_e"] == 2.0 and tolerance["group_size"] == 1
        assert tolerance["distance_to_center_delta_e"] <= 2.0
        accepted = client.post(f"/api/scan-cleanups/{cleanup['id']}/lab/confirm")
        assert accepted.status_code == 200 and accepted.json()["lab_review"]["overlay_visible"] is False
        judged = client.post(f"/api/scan-cleanups/{cleanup['id']}/color-judgment", json={"decision": "not_color_difference", "note": "人工确认板内底色可接受"})
        assert judged.status_code == 200, judged.text
        assert judged.json()["color_difference_judgment"]["status"] == "not_color_difference"
        assert judged.json()["color_difference_judgment"]["reviewed_by"] == "local"
        saved = client.put(f"/api/scan-cleanups/{cleanup['id']}/defects", json={"strokes": [{"kind": "edge_damage", "width_px": 10, "points": [[150, 100], [170, 100]]}]})
        assert saved.status_code == 200, saved.text
        done = client.post(f"/api/scan-cleanups/{cleanup['id']}/confirm")
        assert done.status_code == 200, done.text
        assert done.json()["status"] == "confirmed"
        assert done.json()["archive_base_sha256"]
        workspace = client.get(f"/api/projects/{project['id']}").json()
        assert len(workspace["slabs"]) == 1 and workspace["slabs"][0]["scan_cleanup_id"] == cleanup["id"]
        assert workspace["slabs"][0]["status"] == "draft"
        # 整板清理确认后、建档审核前即可进入归档窗口并生成带标注 PNG。
        draft_archive = client.get(f"/api/slabs/{workspace['slabs'][0]['id']}/archive-image")
        assert draft_archive.status_code == 200 and draft_archive.content.startswith(b"\x89PNG\r\n\x1a\n")
        measured = workspace["slabs"][0]["surface"]
        assert measured["source"] == "measured"
        assert measured["mean_lab"] == done.json()["lab_review"]["summary"]["surface_features"]["mean_lab"]
        approved = client.post(f"/api/slabs/{workspace['slabs'][0]['id']}/confirm")
        assert approved.status_code == 200 and approved.json()["status"] == "confirmed"
        archived = next(r for r in client.get(f"/api/projects/{project['id']}").json()["scan_cleanups"] if r["id"] == cleanup["id"])
        assert archived["layers"].keys() == {"final_effect_base"}
        archived_image = Path(archived["layers"]["final_effect_base"])
        assert archived_image.is_file() and archived_image.parent.name == "A组"
        image_download = client.get(f"/api/slabs/{approved.json()['id']}/archive-image")
        assert image_download.status_code == 200 and image_download.headers["content-type"].startswith("image/png")
        assert image_download.content == archived_image.read_bytes()
        assert not (tmp_path / "scan_cleanups" / cleanup["id"]).exists()
        # 实测参数可人工校正；归档展示图用无标注底图重绘，新尺寸写入图头。
        surface = approved.json()["surface"]; before_edit = archived_image.read_bytes()
        corrected = client.post(f"/api/slabs/{approved.json()['id']}/measured", json={"width_mm": 1800.0, "height_mm": 1200.0, "mean_lab": [93.5, -0.1, 1.1], "vein_angle_deg": 25.5, "vein_strength": 0.6, "color_variation": 0.12, "note": "复尺校正"})
        assert corrected.status_code == 200, corrected.text
        revised = corrected.json()
        assert revised["status"] == "confirmed" and revised["measured_width_um"] == 1800000 and revised["measured_height_um"] == 1200000
        assert revised["corrected_by"] == "local" and revised["correction_note"] == "复尺校正"
        assert revised["surface"]["vein_angle_deg"] == 25.5 and revised["surface"]["source"] == "measured"
        assert archived_image.read_bytes() != before_edit
        # 保存按键允许自建文件夹、指定文件名与保存位置。
        target_dir = tmp_path / "用户自建归档" / "新文件夹"
        saved_image = client.post(f"/api/slabs/{approved.json()['id']}/save-image", json={"directory": str(target_dir), "filename": "189_现场复核版"})
        assert saved_image.status_code == 200, saved_image.text
        exported = Path(saved_image.json()["saved_to"])
        assert exported == (target_dir / "189_现场复核版.png").resolve() and exported.read_bytes() == archived_image.read_bytes()
        # 浏览器保存读取最新归档 PNG 时只按需渲染，内容和归档一致。
        latest = client.get(f"/api/slabs/{approved.json()['id']}/archive-image")
        assert latest.status_code == 200 and latest.content == archived_image.read_bytes()
        # 已归档图片可以重新打开：恢复可编辑层、保留已有笔画、重置人工结论和大板审核。
        reopened = client.post(f"/api/scan-cleanups/{cleanup['id']}/reopen")
        assert reopened.status_code == 200, reopened.text
        again = reopened.json()
        assert again["status"] == "contour_ready" and again["lab_review"]["status"] == "candidate" and again["lab_review"]["overlay_visible"] is True
        assert again["color_difference_judgment"]["status"] == "unjudged" and again["slab_revision_id"] is None
        assert len(again["defects"]) == 1 and again["defects"][0]["kind"] == "edge_damage"
        assert {"original", "contour_overlay", "final_effect_base", "contour_mask", "usable_mask"}.issubset(again["layers"])
        assert archived_image.is_file()  # 重新确认前旧归档图仍保留；但大板已退出排板库存
        assert client.get(f"/api/projects/{project['id']}").json()["slabs"] == []
        # 再次人工确认并审核，覆盖原归档图。
        assert client.post(f"/api/scan-cleanups/{cleanup['id']}/lab/confirm").status_code == 200
        assert client.post(f"/api/scan-cleanups/{cleanup['id']}/color-judgment", json={"decision": "not_color_difference"}).status_code == 200
        reconfirmed = client.post(f"/api/scan-cleanups/{cleanup['id']}/confirm"); assert reconfirmed.status_code == 200, reconfirmed.text
        new_slab_id = reconfirmed.json()["slab_revision_id"]
        assert client.post(f"/api/slabs/{new_slab_id}/confirm").status_code == 200
        # 用户删除自动归档目录后，保存导出、界面取图和参数校正都不能在后台重建该目录。
        archived_image.unlink(); archived_image.parent.rmdir()
        side_effect_free = client.get(f"/api/slabs/{new_slab_id}/archive-image")
        assert side_effect_free.status_code == 200 and side_effect_free.content.startswith(b"\x89PNG\r\n\x1a\n")
        dynamic_layer = client.get(f"/api/scan-cleanups/{cleanup['id']}/layers/final_effect_base")
        assert dynamic_layer.status_code == 200 and dynamic_layer.content == side_effect_free.content
        corrected_again = client.post(f"/api/slabs/{new_slab_id}/measured", json={"width_mm": 1800.0, "height_mm": 1200.0, "mean_lab": [93.5, -0.1, 1.1], "vein_angle_deg": 25.5, "vein_strength": 0.6, "color_variation": 0.12, "note": "再次校正"})
        assert corrected_again.status_code == 200
        assert not archived_image.exists() and not archived_image.parent.exists()
        # 一键清空必须明确确认；确认后删除本项目的判定、瑕疵、归档图、大板及方案。
        refused = client.post(f"/api/projects/{project['id']}/scan-cleanups/reset", json={"confirm": False})
        assert refused.status_code == 409
        cleared = client.post(f"/api/projects/{project['id']}/scan-cleanups/reset", json={"confirm": True})
        assert cleared.status_code == 200 and cleared.json()["cleared_boards"] == 1 and cleared.json()["removed_slabs"] == 1
        workspace = client.get(f"/api/projects/{project['id']}").json()
        assert workspace["scan_cleanups"] == [] and workspace["slabs"] == []
        assert not archived_image.exists() and not (tmp_path / "scan_cleanups" / cleanup["id"]).exists()
