from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Generic, Iterable, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


class Repository:
    """Small durable aggregate store.

    The service layer depends on this protocol. PostgreSQL and object storage
    adapters can replace it for horizontal deployment without changing domain
    rules. SQLite keeps the local runtime and tests self-contained.
    """

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS records (
                kind TEXT NOT NULL, id TEXT NOT NULL, project_id TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1, payload TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(kind,id)
            )"""
        )
        self._db.execute("CREATE INDEX IF NOT EXISTS ix_records_project ON records(project_id,kind)")
        self._db.commit()

    def put(self, kind: str, model: BaseModel, *, project_id: str | None = None) -> None:
        self.put_many([(kind, model, project_id)])

    def put_many(self, records: Iterable[tuple[str, BaseModel, str | None]]) -> None:
        """在同一次提交中写入一组记录，避免图纸登记、零件和审图报告只落下一部分。"""
        rows: list[tuple[str, str, str, int, str]] = []
        for kind, model, project_id in records:
            data = model.model_dump(mode="json")
            pid = project_id or data.get("project_id") or data.get("id", "")
            revision = int(data.get("revision", data.get("version", 1)))
            rows.append((kind, data["id"], pid, revision, json.dumps(data, ensure_ascii=False)))
        if not rows:
            return
        with self._lock, self._db:
            self._db.executemany(
                "INSERT INTO records(kind,id,project_id,revision,payload) VALUES(?,?,?,?,?) "
                "ON CONFLICT(kind,id) DO UPDATE SET project_id=excluded.project_id,"
                "revision=excluded.revision,payload=excluded.payload",
                rows,
            )

    def get(self, kind: str, model: type[T], record_id: str) -> T | None:
        with self._lock:
            row = self._db.execute("SELECT payload FROM records WHERE kind=? AND id=?", (kind, record_id)).fetchone()
        return model.model_validate_json(row[0]) if row else None

    def list(self, kind: str, model: type[T], *, project_id: str | None = None) -> list[T]:
        sql, args = "SELECT payload FROM records WHERE kind=?", [kind]
        if project_id is not None:
            sql += " AND project_id=?"
            args.append(project_id)
        sql += " ORDER BY created_at,id"
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [model.model_validate_json(r[0]) for r in rows]

    def delete(self, kind: str, record_id: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM records WHERE kind=? AND id=?", (kind, record_id))

    def close(self) -> None:
        with self._lock:
            self._db.close()


class ArtifactStore:
    """Content-addressed immutable file storage with a replaceable interface."""

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def path_for(self, digest: str) -> Path:
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("invalid content digest")
        return self.root / digest[:2] / digest

    def put_bytes(self, data: bytes) -> tuple[str, int]:
        import hashlib

        digest = hashlib.sha256(data).hexdigest()
        path = self.path_for(digest)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(path)
        return digest, len(data)

    def read(self, digest: str) -> bytes:
        return self.path_for(digest).read_bytes()

