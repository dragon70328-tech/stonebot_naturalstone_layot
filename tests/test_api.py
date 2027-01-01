from __future__ import annotations

from fastapi.testclient import TestClient

from conftest import dxf_bytes
from naturestone.api import create_app
from naturestone.config import Settings
from naturestone.domain.scan_cleanup import ColorDifferenceJudgment, ScanCleanupRecord


def test_api_full_workflow(tmp_path):
    app = create_app(Settings(data_dir=tmp_path))
    with TestClient(app) as client:
        caps = client.get("/api/capabilities").json()
        assert caps["ai_configured"] is False
        project = client.post("/api/projects", json={"name": "API 项目"}).json()
        response = client.post(f"/api/projects/{project['id']}/artifacts?kind=drawing&filename=parts.dxf", content=dxf_bytes(), headers={"Content-Type": "application/octet-stream"})
        assert response.status_code == 200, response.text
        parts = response.json()["parts"]
        assert len(parts) == 2
        assert response.json()["audit_report"]["profile_id"] == "naturestone-straight-outline"
        assert len(client.get(f"/api/projects/{project['id']}").json()["audit_reports"]) == 1
        for part in parts:
            assert client.post(f"/api/parts/{part['id']}/confirm").status_code == 200
        slab = client.post(f"/api/projects/{project['id']}/slabs", json={"label": "A01", "width_mm": 1800, "height_mm": 900, "calibration": {"method": "fiducial", "pixels_per_mm_x": 2, "pixels_per_mm_y": 2}, "surface": {"mean_lab": [62, 3, 5], "vein_angle_deg": 20, "vein_strength": 0.8, "source": "manual"}}).json()
        assert client.post(f"/api/slabs/{slab['id']}/confirm").status_code == 200
        # 本测试聚焦 API 纵向流程；确认清理档案的完整图像流程由 test_scan_cleanup 验证。
        runtime = app.state.runtime
        slab_record = runtime.slabs.get(slab["id"])
        cleanup = ScanCleanupRecord(project_id=project["id"], label="A01", original_filename="fixture.png", original_sha256="fixture", original_media_type="image/png", width_px=64, height_px=64, status="confirmed", slab_revision_id=slab_record.id, color_difference_judgment=ColorDifferenceJudgment(status="not_color_difference", reviewed_by="reviewer"))
        runtime.repo.put("scan_cleanup", cleanup, project_id=project["id"])
        slab_record.scan_cleanup_id = cleanup.id
        runtime.repo.put("slab", slab_record, project_id=project["id"])
        plan = client.post(f"/api/projects/{project['id']}/plans", json={"strategy": "balanced"}).json()
        assert plan["metrics"]["used_slabs"] == 1
        result = client.post(f"/api/plans/{plan['id']}/finalize").json()
        bundle = result["bundle"]
        for key, signature in [("pdf_artifact_id", b"%PDF-"), ("csv_artifact_id", b"\xef\xbb\xbf")]:
            download = client.get(f"/api/artifacts/{bundle[key]}/download")
            assert download.status_code == 200
            assert download.content.startswith(signature)
        dxf = client.get(f"/api/artifacts/{bundle['dxf_artifact_id']}/download")
        assert b"PLACEMENTS" in dxf.content


def test_read_only_role_cannot_confirm_part(tmp_path):
    app = create_app(Settings(data_dir=tmp_path))
    with TestClient(app) as client:
        project = client.post("/api/projects", json={"name": "权限"}).json()
        r = client.post(f"/api/projects/{project['id']}/artifacts?kind=drawing&filename=parts.dxf", content=dxf_bytes(), headers={"Content-Type": "application/octet-stream"})
        part = r.json()["parts"][0]
        denied = client.post(f"/api/parts/{part['id']}/confirm", headers={"X-User-Role": "viewer"})
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "forbidden"


def test_project_name_is_required_and_can_be_changed(tmp_path):
    app = create_app(Settings(data_dir=tmp_path))
    with TestClient(app) as client:
        created = client.post("/api/projects", json={"name": "  悦府顶层 · 公共区域  ", "description": "首批交付"})
        assert created.status_code == 200, created.text
        project = created.json()
        assert project["name"] == "悦府顶层 · 公共区域"
        assert project["revision"] == 1

        assert client.post("/api/projects", json={"name": "   "}).status_code == 422

        updated = client.patch(f"/api/projects/{project['id']}", json={"name": "  悦府二期 · 整层选板  ", "description": " 已核对实测大板 "})
        assert updated.status_code == 200, updated.text
        changed = updated.json()
        assert changed["id"] == project["id"]
        assert changed["name"] == "悦府二期 · 整层选板"
        assert changed["description"] == "已核对实测大板"
        assert changed["revision"] == 2
        assert changed["created_by"] == project["created_by"]

        listed = client.get("/api/projects").json()
        assert [item["name"] for item in listed] == ["悦府二期 · 整层选板"]
        assert client.get(f"/api/projects/{project['id']}").json()["project"]["name"] == "悦府二期 · 整层选板"

        # 只改名称时保留原说明。
        renamed = client.patch(f"/api/projects/{project['id']}", json={"name": "悦府三期 · 公共区域"})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["description"] == "已核对实测大板"
        assert renamed.json()["revision"] == 3

        assert client.patch(f"/api/projects/{project['id']}", json={"name": "   "}).status_code == 422
        assert client.patch("/api/projects/prj_missing", json={"name": "不存在"}).status_code == 404
        denied = client.patch(f"/api/projects/{project['id']}", json={"name": "只读改名"}, headers={"X-User-Role": "viewer"})
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "forbidden"

