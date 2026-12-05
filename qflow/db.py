"""SQLite store — runs and node results.

Lives at ~/.local/share/quantflow/qflow.db. Mirrors the QuantSieve db.py
style: hand-rolled sqlite3, no ORM.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    flow_id TEXT NOT NULL,
    flow_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    spec_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT
);

CREATE TABLE IF NOT EXISTS node_results (
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    started_at TEXT,
    finished_at TEXT,
    exit_code INTEGER,
    log_path TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (run_id, node_id)
);
"""


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._c = sqlite3.connect(str(path), check_same_thread=False)
        self._lock = threading.Lock()  # parallel branches share the conn
        self._c.row_factory = sqlite3.Row
        self._c.execute("PRAGMA journal_mode=WAL")
        self._c.execute("PRAGMA foreign_keys=ON")
        self._c.executescript(_SCHEMA)

    def _x(self, q: str, a: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._c.execute(q, a)
            self._c.commit()
            return cur

    def _q(self, q: str, a: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._c.execute(q, a))

    def _one(self, q: str, a: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._c.execute(q, a).fetchone()

    # ------------------------------------------------------------ runs

    def add_run(self, run_id: str, flow_id: str, flow_name: str, spec: dict) -> None:
        self._x(
            "INSERT INTO runs (id, flow_id, flow_name, status, spec_json, created_at)"
            " VALUES (?, ?, ?, 'running', ?, ?)",
            (run_id, flow_id, flow_name, json.dumps(spec, ensure_ascii=False), _now()),
        )

    def finish_run(self, run_id: str, status: str, error: str | None = None) -> None:
        self._x(
            "UPDATE runs SET status = ?, finished_at = ?, error = ? WHERE id = ?",
            (status, _now(), error, run_id),
        )

    def get_run(self, run_id: str) -> dict | None:
        row = self._one("SELECT * FROM runs WHERE id = ?", (run_id,))
        return dict(row) if row else None

    def list_runs(self, limit: int = 50) -> list[dict]:
        return [
            dict(r)
            for r in self._q(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
            )
        ]

    # ------------------------------------------------------------ node results

    def node_status(self, run_id: str, node_id: str, status: str, **kw: Any) -> None:
        """Upsert a node result row; kw may set exit_code/log_path/detail."""
        existing = self._one(
            "SELECT run_id FROM node_results WHERE run_id = ? AND node_id = ?",
            (run_id, node_id),
        )
        sets, args = ["status = ?"], [status]
        if status == "running":
            sets.append("started_at = ?")
            args.append(_now())
        if status in ("done", "failed", "skipped"):
            sets.append("finished_at = ?")
            args.append(_now())
        for k in ("exit_code", "log_path"):
            if k in kw:
                sets.append(f"{k} = ?")
                args.append(kw[k])
        if "detail" in kw:
            sets.append("detail_json = ?")
            args.append(json.dumps(kw["detail"], ensure_ascii=False))
        if existing:
            args += [run_id, node_id]
            self._x(
                f"UPDATE node_results SET {', '.join(sets)} WHERE run_id = ? AND node_id = ?",
                tuple(args),
            )
        else:
            self._x(
                f"INSERT INTO node_results (run_id, node_id, status, started_at, finished_at, exit_code, log_path, detail_json)"
                f" VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    node_id,
                    status,
                    _now() if status == "running" else None,
                    _now() if status in ("done", "failed", "skipped") else None,
                    kw.get("exit_code"),
                    kw.get("log_path", ""),
                    json.dumps(kw.get("detail", {}), ensure_ascii=False),
                ),
            )

    def run_nodes(self, run_id: str) -> list[dict]:
        return [
            dict(r)
            for r in self._q(
                "SELECT * FROM node_results WHERE run_id = ? ORDER BY started_at",
                (run_id,),
            )
        ]
