from __future__ import annotations

import hashlib
from types import SimpleNamespace

import ezdxf
from fastapi.testclient import TestClient

from conftest import dxf_bytes
from naturestone.api import create_app
from naturestone.config import Settings
from naturestone.domain.models import Artifact, OriginalDxfRevision
from naturestone.infrastructure.codex_cli import CodexRunResult


class FakeCodexRunner:
    available = True

    def __init__(self, *, fail_without_output: bool = False):
        self.calls: list[dict] = []
        self.fail_without_output = fail_without_output

    def run(self, workdir, prompt, *, thread_id="", project_root=None, session_name=""):
        self.calls.append({"workdir": str(workdir), "prompt": prompt, "thread_id": thread_id, "project_root": str(project_root), "session_name": session_name})
        output = workdir / "output" / "original_position.dxf"
        if self.fail_without_output:
            return CodexRunResult(message="本次没有写出文件", thread_id="fake-thread")
        if output.exists():
            doc = ezdxf.readfile(output)
            text = next(iter(doc.modelspace().query("TEXT")))
            text.dxf.height += 5
            note = "已按反馈调大编号文字高度。"
        else:
            doc = ezdxf.new("R2018")
            doc.units = ezdxf.units.MM
            msp = doc.modelspace()
            msp.add_lwpolyline([(0, 0), (600, 0), (600, 400), (0, 400)], close=True, dxfattribs={"layer": "OUTER"})
            msp.add_text("Calacatta-01", dxfattribs={"layer": "NUMBERS", "height": 24}).set_placement((300, 200))
            note = "已生成原位编号 DXF 并在工作区回读通过。"
        temporary = output.with_name("save.tmp.dxf")
        doc.saveas(temporary)
        temporary.replace(output)
        return CodexRunResult(message=note, thread_id=thread_id or "fake-thread")


# 由测试注入临时目录，避免把业务数据写入真实项目。
def test_original_dxf_conversation_delivery_revision_and_final_confirmation(tmp_path):
    raw = dxf_bytes()
    runner = FakeCodexRunner()
    app = create_app(Settings(data_dir=tmp_path), codex_runner=runner)
    with TestClient(app) as client:
        assert client.get("/api/capabilities").json()["local_codex_available"] is True
        project = client.post("/api/projects", json={"name": "原位 DXF"}).json()
        thread = client.post(f"/api/projects/{project['id']}/conversations").json()["conversation"]
        response = client.post(
            f"/api/projects/{project['id']}/artifacts?kind=drawing&filename=原图.dxf&thread_id={thread['id']}",
            content=raw,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert response.status_code == 200, response.text
        uploaded = response.json()
        artifact, job = uploaded["artifact"], uploaded["original_dxf_job"]
        assert job["status"] == "ready" and job["conversation_id"] == thread["id"]
        assert len(uploaded["parts"]) == 2 and all(part["status"] == "candidate" for part in uploaded["parts"])
        messages = client.get(f"/api/conversations/{thread['id']}/messages").json()
        assert len(messages) == 1 and messages[0]["kind"] == "drawing_analysis"
        assert "识别到 2 个审图候选" in messages[0]["content"] and messages[0]["metadata"]["job_id"] == job["id"]
        assert app.state.runtime.artifacts.read(artifact["sha256"]) == raw

        generated = client.post(f"/api/original-dxf/jobs/{job['id']}/generate")
        assert generated.status_code == 200, generated.text
        body = generated.json()
        revision = body["revision"]
        assert body["requires_delivery"] is True and body["job"]["status"] == "generated"
        assert revision["revision"] == 1 and revision["status"] == "generated" and len(runner.calls) == 1
        assert body["job"]["codex_thread_id"] == "fake-thread"
        assert runner.calls[0]["thread_id"] == "" and runner.calls[0]["project_root"].endswith("stonebot_naturestone_layout")
        assert runner.calls[0]["session_name"] == "原图.dxf · 原位 DXF"
        first_bytes = client.get(f"/api/original-dxf/revisions/{revision['id']}/download").content
        assert first_bytes.startswith(b"  0")
        temp_first = tmp_path / "check_v1.dxf"
        temp_first.write_bytes(first_bytes)
        assert ezdxf.readfile(temp_first).dxfversion == "AC1032"
        assert hashlib.sha256(first_bytes).hexdigest() == revision["sha256"]
        assert app.state.runtime.artifacts.read(artifact["sha256"]) == raw

        delivered = client.post(f"/api/original-dxf/revisions/{revision['id']}/delivered", json={"filename": "用户原位.dxf"})
        assert delivered.status_code == 200, delivered.text
        assert delivered.json()["job"]["status"] == "review" and delivered.json()["revision"]["status"] == "delivered"
        assert delivered.json()["message"]["kind"] == "original_dxf_ready" and "用户原位.dxf" in delivered.json()["message"]["content"]

        feedback = client.post(f"/api/conversations/{thread['id']}/messages", json={"content": "请把编号文字高度调大一些"})
        assert feedback.status_code == 200, feedback.text
        revised = feedback.json()
        assert len(runner.calls) == 2 and revised["requires_delivery"] is True
        assert runner.calls[1]["thread_id"] == "fake-thread" and revised["original_dxf_job"]["codex_thread_id"] == "fake-thread"
        revision2 = revised["original_dxf_revision"]
        assert revision2["revision"] == 2 and revision2["sha256"] != revision["sha256"]
        second_bytes = client.get(f"/api/original-dxf/revisions/{revision2['id']}/download").content
        assert second_bytes != first_bytes
        delivered2 = client.post(f"/api/original-dxf/revisions/{revision2['id']}/delivered", json={"filename": "用户原位.dxf"})
        assert delivered2.status_code == 200 and delivered2.json()["job"]["status"] == "review"

        confirmation = client.post(f"/api/conversations/{thread['id']}/messages", json={"content": "确认"})
        assert confirmation.status_code == 200, confirmation.text
        confirmed = confirmation.json()
        assert confirmed["requires_delivery"] is False and confirmed["message"]["kind"] == "original_dxf_confirmed"
        assert confirmed["original_dxf_job"]["status"] == "confirmed" and confirmed["original_dxf_job"]["confirmed_revision"] == 2
        assert len(runner.calls) == 2
        revisions = app.state.runtime.original_dxf.revisions(project["id"])
        assert [(item.revision, item.status) for item in revisions] == [(1, "superseded"), (2, "confirmed")]
        assert client.post(f"/api/original-dxf/jobs/{job['id']}/generate").status_code == 409
        assert app.state.runtime.artifacts.read(artifact["sha256"]) == raw


def test_original_dxf_codex_failure_leaves_no_revision_or_output_artifact(tmp_path):
    runner = FakeCodexRunner(fail_without_output=True)
    app = create_app(Settings(data_dir=tmp_path), codex_runner=runner)
    with TestClient(app) as client:
        project = client.post("/api/projects", json={"name": "失败保护"}).json()
        uploaded = client.post(f"/api/projects/{project['id']}/artifacts?kind=drawing&filename=原图.dxf", content=dxf_bytes(), headers={"Content-Type": "application/octet-stream"}).json()
        job = uploaded["original_dxf_job"]
        failed = client.post(f"/api/original-dxf/jobs/{job['id']}/generate")
        assert failed.status_code == 503
        assert "没有生成" in failed.json()["error"]["message"]
        current = app.state.runtime.original_dxf._job(job["id"])
        assert current.status == "failed" and current.current_revision == 0 and current.last_error
        assert app.state.runtime.original_dxf.revisions(project["id"]) == []
        outputs = [item for item in app.state.runtime.repo.list("artifact", Artifact, project_id=project["id"]) if item.kind == "original_dxf"]
        assert outputs == []


def test_final_confirmation_requires_explicit_short_reply():
    from naturestone.application.original_dxf import is_final_confirmation

    assert is_final_confirmation("确认")
    assert is_final_confirmation("  最终确认。 ")
    assert not is_final_confirmation("确认一下，但先把编号改大")
    assert not is_final_confirmation("还没确认，请继续修改")


def test_local_codex_runner_creates_persistent_project_session_and_resumes_only_recorded_thread(tmp_path, monkeypatch):
    from naturestone.infrastructure.codex_cli import LocalCodexRunner
    from naturestone.infrastructure.codex_desktop import CodexDesktopRegistry

    project_root = tmp_path / "NatureStone"
    project_root.mkdir()
    workdir = tmp_path / "jobs" / "dxj_1"
    runner = LocalCodexRunner(Settings(data_dir=tmp_path, codex_timeout_seconds=30), desktop_registry=CodexDesktopRegistry(tmp_path / "empty_codex_home"))
    monkeypatch.setattr(runner, "command", lambda: ["codex"])
    monkeypatch.setenv("CODEX_THREAD_ID", "parent-desktop-session-must-not-leak")
    seen = []

    def fake_run(args, **kwargs):
        reply = args[args.index("-o") + 1]
        from pathlib import Path

        Path(reply).write_text("任务完成", encoding="utf-8")
        seen.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout='{"type":"thread.started","thread_id":"11111111-2222-3333-4444-555555555555"}\n{"type":"turn.completed","usage":{"output_tokens":2}}\n', stderr="")

    monkeypatch.setattr("naturestone.infrastructure.codex_cli.subprocess.run", fake_run)
    created = runner.run(workdir, "首次生成", project_root=project_root)
    args, kwargs = seen[-1]
    assert created.thread_id == "11111111-2222-3333-4444-555555555555" and created.message == "任务完成"
    assert args[:2] == ["codex", "exec"] and "--ephemeral" not in args and "--ignore-user-config" not in args
    assert args[args.index("-C") + 1] == str(project_root.resolve()) and kwargs["cwd"] == str(project_root.resolve())
    assert "CODEX_THREAD_ID" not in kwargs["env"] and kwargs["input"] == "首次生成"

    resumed = runner.run(workdir, "按意见修改", thread_id=created.thread_id, project_root=project_root)
    args2, kwargs2 = seen[-1]
    assert resumed.thread_id == created.thread_id
    assert args2[:4] == ["codex", "exec", "resume", created.thread_id]
    assert "--ephemeral" not in args2 and "--ignore-user-config" not in args2 and "-C" not in args2
    assert kwargs2["cwd"] == str(project_root.resolve())


def _desktop_state_db(home, *, assigned_project=False):
    import sqlite3

    home.mkdir(parents=True, exist_ok=True)
    db = home / "state_5.sqlite"
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE projects(id TEXT PRIMARY KEY,name TEXT NOT NULL,metadata TEXT NOT NULL DEFAULT '{}',position INTEGER NOT NULL,created_at_ms INTEGER NOT NULL,updated_at_ms INTEGER NOT NULL);"
        "CREATE TABLE project_roots(project_id TEXT NOT NULL,position INTEGER NOT NULL,path TEXT NOT NULL,PRIMARY KEY(project_id,position));"
        "CREATE TABLE threads(id TEXT PRIMARY KEY,project_id TEXT,name TEXT);"
    )
    con.execute("INSERT INTO projects VALUES('legacy','stonebot_naturestone_layout','{}',0,1,1)")
    con.execute("INSERT INTO project_roots VALUES('legacy',0,?)",(str((home.parent / "NatureStone").resolve()),))
    con.execute("INSERT INTO threads VALUES('naturestone-own-thread',NULL,NULL)")
    if assigned_project:
        con.execute("INSERT INTO threads VALUES('personal-thread','legacy','我的个人会话')")
    con.commit(); con.close()
    return db


def test_desktop_registry_renames_only_unused_naturestone_folder_project_and_assigns_own_thread(tmp_path):
    from naturestone.infrastructure.codex_desktop import CodexDesktopRegistry

    home = tmp_path / "codex_home"
    root = home.parent / "NatureStone"; root.mkdir()
    db = _desktop_state_db(home, assigned_project=False)
    registry = CodexDesktopRegistry(home)
    assert registry.register_thread("naturestone-own-thread", root, "鱼肚白 · 原位 DXF")
    import sqlite3

    con = sqlite3.connect(db)
    assert con.execute("SELECT name FROM projects WHERE id='legacy'").fetchone() == ("NatureStone",)
    assert con.execute("SELECT project_id,name FROM threads WHERE id='naturestone-own-thread'").fetchone() == ("legacy", "鱼肚白 · 原位 DXF")
    con.close()


def test_desktop_registry_keeps_used_personal_project_and_adds_separate_naturestone_project(tmp_path):
    from naturestone.infrastructure.codex_desktop import CodexDesktopRegistry

    home = tmp_path / "codex_home"
    root = home.parent / "NatureStone"; root.mkdir()
    db = _desktop_state_db(home, assigned_project=True)
    registry = CodexDesktopRegistry(home)
    assert registry.register_thread("naturestone-own-thread", root, "原位 DXF")
    import sqlite3

    con = sqlite3.connect(db)
    assert con.execute("SELECT name FROM projects WHERE id='legacy'").fetchone() == ("stonebot_naturestone_layout",)
    assert con.execute("SELECT project_id,name FROM threads WHERE id='personal-thread'").fetchone() == ("legacy", "我的个人会话")
    own = con.execute("SELECT p.name,r.path,t.name FROM threads t JOIN projects p ON p.id=t.project_id JOIN project_roots r ON r.project_id=p.id WHERE t.id='naturestone-own-thread'").fetchone()
    assert own == ("NatureStone", str(root.resolve()), "原位 DXF")
    con.close()


def test_desktop_registry_updates_renderer_project_name_and_only_own_thread_sidebar_mapping(tmp_path):
    from naturestone.infrastructure.codex_desktop import CodexDesktopRegistry
    import sqlite3
    import json

    home = tmp_path / "codex_home"
    root = home.parent / "NatureStone"; root.mkdir()
    _desktop_state_db(home, assigned_project=False)
    legacy = "3a28ae08-08ff-4441-8ffe-91798f32443e"
    state_project_id = "01a2abeb-548b-7951-b9cb-180578fc0d29"
    # 合成桌面前端设置库，不触碰真实用户状态。
    ui = sqlite3.connect(home / ".codex-global-state.sqlite")
    ui.execute("CREATE TABLE settings(scope TEXT,key TEXT,value TEXT,PRIMARY KEY(scope,key))")
    def put(scope, key, value):
        ui.execute("INSERT INTO settings VALUES(?,?,?)", (scope, key, json.dumps(value, ensure_ascii=False)))
    host = f"local:{home.resolve()}"
    put("global", "local-projects", {legacy: {"id": legacy, "name": "stonebot_naturestone_layout", "rootPaths": [str(root.resolve())], "createdAt": 1, "updatedAt": 1}})
    put("global", "app-server-project-id-by-legacy-project-id-by-host", {host: {legacy: state_project_id}})
    put("global", "project-order", [legacy])
    put("electron-owner-atoms:signed-out", "unified-sidebar-project-order-v1", ["codex:project:" + legacy])
    put("global", "thread-project-assignments", {"personal-thread": {"projectKind": "local", "projectId": legacy}})
    put("global", "thread-project-membership-host-ids", {"personal-thread": "local"})
    ui.commit(); ui.close()
    # 让状态库项目行使用固定的 app-server 项目 ID，与常见桌面映射一致。
    state = sqlite3.connect(home / "state_5.sqlite")
    state.execute("UPDATE projects SET id=? WHERE id='legacy'", (state_project_id,))
    state.execute("UPDATE project_roots SET project_id=? WHERE project_id='legacy'", (state_project_id,))
    state.commit(); state.close()

    assert CodexDesktopRegistry(home).register_thread("naturestone-own-thread", root, "鱼肚白 · 原位 DXF")
    ui = sqlite3.connect(home / ".codex-global-state.sqlite")
    def get(key):
        return json.loads(ui.execute("SELECT value FROM settings WHERE scope='global' AND key=?", (key,)).fetchone()[0])
    assert get("local-projects")[legacy]["name"] == "NatureStone"
    assignments = get("thread-project-assignments")
    assert assignments["naturestone-own-thread"] == {"projectKind": "local", "projectId": legacy}
    assert assignments["personal-thread"] == {"projectKind": "local", "projectId": legacy}
    assert len(assignments) == 2
    hosts = get("thread-project-membership-host-ids")
    assert hosts["naturestone-own-thread"] == "local" and hosts["personal-thread"] == "local"
    ui.close()
