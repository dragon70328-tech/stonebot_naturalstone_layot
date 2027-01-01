from __future__ import annotations

import hashlib
import io

import ezdxf
from fastapi.testclient import TestClient

from naturestone.api import create_app
from naturestone.config import Settings
from naturestone.domain.models import Artifact, DrawingAuditReport, PartRevision


def crlf_binary_nested_dxf_bytes() -> bytes:
    """合法 CAD 风格图纸：CRLF、嵌套块参照和 310 二进制组同时存在。"""
    doc = ezdxf.new("R2018")
    cell = doc.blocks.new("CELL")
    cell.add_lwpolyline([(0, 0), (600, 0), (600, 600), (0, 600)], close=True, dxfattribs={"layer": "OUTER"})
    group = doc.blocks.new("GROUP")
    group.add_blockref("CELL", (0, 0))
    group.add_blockref("CELL", (700, 0))
    doc.modelspace().add_blockref("GROUP", (300, 300))
    metadata = doc.objects.add_xrecord("NATURESTONE_TEST")
    metadata.tags.append((310, b"\x01\x02\x03"))
    metadata.tags.append((310, b"\xde\xad\xbe\xef"))
    stream = io.StringIO()
    doc.write(stream)
    normalized = stream.getvalue().replace("\r\n", "\n").replace("\n", "\r\n")
    return normalized.encode("utf-8")


def test_crlf_binary_dxf_is_archived_unchanged_and_audited(tmp_path):
    raw = crlf_binary_nested_dxf_bytes()
    assert b"310\r\n" in raw
    expected_sha = hashlib.sha256(raw).hexdigest()
    app = create_app(Settings(data_dir=tmp_path))
    with TestClient(app) as client:
        project = client.post("/api/projects", json={"name": "DXF 嵌套块回归"}).json()
        response = client.post(
            f"/api/projects/{project['id']}/artifacts?kind=drawing&filename=nested.dxf",
            content=raw,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        artifact = body["artifact"]
        assert artifact["sha256"] == expected_sha and artifact["size_bytes"] == len(raw)
        assert app.state.runtime.artifacts.read(expected_sha) == raw
        assert hashlib.sha256((tmp_path / "artifacts" / expected_sha[:2] / expected_sha).read_bytes()).hexdigest() == expected_sha

        parts = body["parts"]
        report = body["audit_report"]
        assert len(parts) == 2 and len(report["issues"]) == 2
        assert report["artifact_id"] == artifact["id"]
        assert report["entity_counts"] == {"LWPOLYLINE": 2}
        assert report["flattened_entity_count"] == 2 and report["candidate_count"] == 2
        assert all(issue["rule_id"] == "numbering.missing-label" and issue["severity"] == "warning" for issue in report["issues"])
        for part in parts:
            assert part["status"] == "candidate" and len(part["outline"]) == 4
            assert not any(finding["severity"] == "error" for finding in part["findings"])
            assert client.post(f"/api/parts/{part['id']}/confirm").status_code == 200


def test_repeated_dxf_upload_reuses_artifact_and_candidates(tmp_path):
    raw = crlf_binary_nested_dxf_bytes()
    app = create_app(Settings(data_dir=tmp_path))
    with TestClient(app) as client:
        project = client.post("/api/projects", json={"name": "重复上传"}).json()
        url = f"/api/projects/{project['id']}/artifacts?kind=drawing&filename=nested.dxf"
        first = client.post(url, content=raw, headers={"Content-Type": "application/octet-stream"})
        assert first.status_code == 200, first.text
        second = client.post(url, content=raw, headers={"Content-Type": "application/octet-stream"})
        assert second.status_code == 200, second.text
        left, right = first.json(), second.json()
        assert right["artifact"]["id"] == left["artifact"]["id"]
        assert [part["id"] for part in right["parts"]] == [part["id"] for part in left["parts"]]
        assert right["audit_report"]["id"] == left["audit_report"]["id"]
        runtime = app.state.runtime
        assert len(runtime.repo.list("artifact", Artifact, project_id=project["id"])) == 1
        assert len(runtime.repo.list("part", PartRevision, project_id=project["id"])) == 2
        assert len(runtime.repo.list("audit_report", DrawingAuditReport, project_id=project["id"])) == 1


def test_corrupt_dxf_upload_leaves_no_index_parts_report_or_blob(tmp_path):
    app = create_app(Settings(data_dir=tmp_path))
    corrupt = b"0\r\nSECTION\r\n2\r\nENTITIES\r\n0\r\n"
    with TestClient(app) as client:
        project = client.post("/api/projects", json={"name": "损坏图纸"}).json()
        response = client.post(
            f"/api/projects/{project['id']}/artifacts?kind=drawing&filename=broken.dxf",
            content=corrupt,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert response.status_code == 422
        error = response.json()["error"]
        assert error["code"] == "invalid_geometry" and error["message"].startswith("无法读取 DXF：")
        runtime = app.state.runtime
        assert runtime.repo.list("artifact", Artifact, project_id=project["id"]) == []
        assert runtime.repo.list("part", PartRevision, project_id=project["id"]) == []
        assert runtime.repo.list("audit_report", DrawingAuditReport, project_id=project["id"]) == []
        assert [path for path in (tmp_path / "artifacts").rglob("*") if path.is_file()] == []
