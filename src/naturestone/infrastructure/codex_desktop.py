from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid


class CodexDesktopRegistry:
    """把 NatureStone 自建的 Codex 线程登记到桌面端的 NatureStone 项目。

    Codex CLI 的持久线程默认 project_id 为空；桌面端项目归属保存在其状态库中。
    本适配器只更新指定线程自身的 project_id/空标题，不改写 rollout 或会话内容，
    也不移动、归档、删除任何其他线程。遇到未知状态库结构时安静跳过。
    """

    def __init__(self, codex_home: Path | None = None):
        configured = os.environ.get("CODEX_HOME")
        self.home = Path(codex_home or configured or (Path.home() / ".codex"))

    def _state_db(self) -> Path | None:
        candidates: list[tuple[int, Path]] = []
        for path in self.home.glob("state_*.sqlite"):
            match = re.fullmatch(r"state_(\d+)\.sqlite", path.name)
            if match and path.is_file():
                candidates.append((int(match.group(1)), path))
        return max(candidates, default=(0, None), key=lambda item: item[0])[1]

    @staticmethod
    def _tables(con: sqlite3.Connection) -> set[str]:
        return {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def register_thread(self, thread_id: str, project_root: Path, title: str = "") -> bool:
        if not thread_id:
            return False
        db = self._state_db()
        if not db:
            return False
        root = str(project_root.resolve())
        now = int(time.time() * 1000)
        try:
            con = sqlite3.connect(str(db), timeout=5)
        except sqlite3.Error:
            return False
        try:
            required = {"projects", "project_roots", "threads"}
            if not required.issubset(self._tables(con)):
                return False
            columns = {row[1] for row in con.execute("PRAGMA table_info(threads)")}
            if not {"id", "project_id", "name"}.issubset(columns):
                return False
            con.execute("BEGIN IMMEDIATE")
            # 已被个人线程使用的旧目录项目不改名；仅当无任何线程使用时才把它命名为 NatureStone。
            project = con.execute(
                "SELECT p.id,p.name FROM projects p JOIN project_roots r ON r.project_id=p.id "
                "WHERE lower(r.path)=lower(?) AND p.name='NatureStone' ORDER BY p.position LIMIT 1",
                (root,),
            ).fetchone()
            if not project:
                legacy = con.execute(
                    "SELECT p.id,p.name FROM projects p JOIN project_roots r ON r.project_id=p.id "
                    "WHERE lower(r.path)=lower(?) ORDER BY p.position LIMIT 1",
                    (root,),
                ).fetchone()
                if legacy:
                    used = con.execute("SELECT COUNT(*) FROM threads WHERE project_id=?", (legacy[0],)).fetchone()[0]
                    if used == 0:
                        con.execute("UPDATE projects SET name='NatureStone',updated_at_ms=? WHERE id=?", (now, legacy[0]))
                        project = (legacy[0], "NatureStone")
            if project:
                project_id = project[0]
            else:
                project_id = str(uuid.uuid4())
                position = con.execute("SELECT COALESCE(MAX(position),-1)+1 FROM projects").fetchone()[0]
                con.execute(
                    "INSERT INTO projects(id,name,metadata,position,created_at_ms,updated_at_ms) VALUES(?,?,?,?,?,?)",
                    (project_id, "NatureStone", "{}", int(position), now, now),
                )
                con.execute("INSERT INTO project_roots(project_id,position,path) VALUES(?,?,?)", (project_id, 0, root))
            # 只允许绑定本函数刚取得的 thread_id；已有 project_id 的线程不迁移。
            cursor = con.execute(
                "UPDATE threads SET project_id=?,name=CASE WHEN name IS NULL OR name='' THEN ? ELSE name END "
                "WHERE id=? AND (project_id IS NULL OR project_id=?)",
                (project_id, title[:160], thread_id, project_id),
            )
            con.commit()
            registered = cursor.rowcount == 1
        except sqlite3.Error:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
            return False
        finally:
            con.close()
        if registered:
            self._register_renderer(thread_id, root, project_id, title, now)
        return registered

    def _register_renderer(self, thread_id: str, root: str, state_project_id: str, title: str, now: int) -> bool:
        """同步桌面渲染层的项目名称和线程侧栏归属；未知结构安静跳过。"""
        db = self.home / ".codex-global-state.sqlite"
        if not db.is_file():
            return False
        try:
            con = sqlite3.connect(str(db), timeout=5)
        except sqlite3.Error:
            return False
        try:
            if "settings" not in self._tables(con):
                return False

            def read(scope: str, key: str, default):
                row = con.execute("SELECT value FROM settings WHERE scope=? AND key=?", (scope, key)).fetchone()
                return json.loads(row[0]) if row else default

            def write(scope: str, key: str, value) -> None:
                raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                cursor = con.execute("UPDATE settings SET value=? WHERE scope=? AND key=?", (raw, scope, key))
                if cursor.rowcount == 0:
                    con.execute("INSERT INTO settings(scope,key,value) VALUES(?,?,?)", (scope, key, raw))

            con.execute("BEGIN IMMEDIATE")
            host = f"local:{self.home.resolve()}"
            mapping_key = "app-server-project-id-by-legacy-project-id-by-host"
            mapping = read("global", mapping_key, {})
            host_map = mapping.get(host, {})
            legacy_id = next((legacy for legacy, app_id in host_map.items() if app_id == state_project_id), None)
            projects = read("global", "local-projects", {})
            created = False
            if not legacy_id:
                legacy_id = str(uuid.uuid4())
                projects[legacy_id] = {"id": legacy_id, "name": "NatureStone", "rootPaths": [root], "createdAt": now, "updatedAt": now}
                host_map[legacy_id] = state_project_id
                mapping[host] = host_map
                write("global", mapping_key, mapping)
                order = read("global", "project-order", [])
                if legacy_id not in order:
                    order.append(legacy_id)
                    write("global", "project-order", order)
                owner_scope = "electron-owner-atoms:signed-out"
                unified = read(owner_scope, "unified-sidebar-project-order-v1", [])
                marker = "codex:project:" + legacy_id
                if marker not in unified:
                    unified.append(marker)
                    write(owner_scope, "unified-sidebar-project-order-v1", unified)
                created = True
            project = projects.setdefault(legacy_id, {"id": legacy_id, "name": "NatureStone", "rootPaths": [root], "createdAt": now, "updatedAt": now})
            if project.get("name") != "NatureStone":
                project["name"] = "NatureStone"
            if root not in project.setdefault("rootPaths", []):
                project["rootPaths"].append(root)
            if created or project.get("updatedAt") != now:
                project["updatedAt"] = now
                write("global", "local-projects", projects)
            assignments = read("global", "thread-project-assignments", {})
            if thread_id not in assignments:
                assignments[thread_id] = {"projectKind": "local", "projectId": legacy_id}
                write("global", "thread-project-assignments", assignments)
            hosts = read("global", "thread-project-membership-host-ids", {})
            if thread_id not in hosts:
                hosts[thread_id] = "local"
                write("global", "thread-project-membership-host-ids", hosts)
            con.commit()
            return True
        except (sqlite3.Error, ValueError, TypeError, AttributeError):
            try:
                con.rollback()
            except sqlite3.Error:
                pass
            return False
        finally:
            con.close()
