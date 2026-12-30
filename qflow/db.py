# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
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


_NODE_END = ("done", "failed", "skipped", "aborted")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    flow_id TEXT NOT NULL,
    flow_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    spec_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    trigger TEXT NOT NULL DEFAULT 'manual',
    trigger_payload TEXT,
    error TEXT,
    gpu_wh REAL,
    gpu_w_max REAL,
    cpu_wh REAL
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

CREATE INDEX IF NOT EXISTS runs_by_time ON runs (created_at, id);
CREATE INDEX IF NOT EXISTS runs_by_flow ON runs (flow_id, created_at);
"""


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._c = sqlite3.connect(str(path), check_same_thread=False)
        self._lock = threading.Lock()  # parallel branches share the conn
        self._c.row_factory = sqlite3.Row
        self._c.execute("PRAGMA journal_mode=WAL")
        # WAL + NORMAL: no fsync per node event; a power cut can lose the last
        # few rows, never corrupt the file
        self._c.execute("PRAGMA synchronous=NORMAL")
        self._c.execute("PRAGMA foreign_keys=ON")
        self._c.executescript(_SCHEMA)
        # forward-migrate older run tables (created_at was the only timestamp)
        have = {r[1] for r in self._q("PRAGMA table_info(runs)")}
        for col, decl in (("started_at", "TEXT"),
                          ("trigger", "TEXT NOT NULL DEFAULT 'manual'"),
                          ("trigger_payload", "TEXT"),
                          ("gpu_wh", "REAL"), ("gpu_w_max", "REAL"), ("cpu_wh", "REAL")):
            if col not in have:
                self._x(f"ALTER TABLE runs ADD COLUMN {col} {decl}")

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

    def add_run(self, run_id: str, flow_id: str, flow_name: str, spec: dict,
                status: str = "running", trigger: str = "manual",
                trigger_payload: str | None = None) -> None:
        self._x(
            "INSERT INTO runs (id, flow_id, flow_name, status, spec_json,"
            " created_at, started_at, trigger, trigger_payload)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, flow_id, flow_name, status,
             json.dumps(spec, ensure_ascii=False), _now(),
             _now() if status == "running" else None, trigger, trigger_payload),
        )

    def start_run(self, run_id: str) -> None:
        """queued → running."""
        self._x("UPDATE runs SET status = 'running', started_at = ? WHERE id = ?",
                (_now(), run_id))

    def finish_run(self, run_id: str, status: str, error: str | None = None) -> None:
        self._x(
            "UPDATE runs SET status = ?, finished_at = ?, error = ? WHERE id = ?",
            (status, _now(), error, run_id),
        )

    def set_energy(self, run_id: str, used: dict, w_max: float) -> None:
        """`used` as from Meter.used(); empty = nothing was measured."""
        if used:
            self._x("UPDATE runs SET gpu_wh = ?, cpu_wh = ?, gpu_w_max = ? WHERE id = ?",
                    (used["gpu_wh"], used.get("cpu_wh"), round(w_max), run_id))

    def energy_by_flow(self, since: str = "") -> list[dict]:
        """Measured runs created after `since`, added up per flow, biggest first.
        Tries of a single step count: they used the power too."""
        return [dict(r) for r in self._q(
            "SELECT flow_id, MAX(flow_name) AS flow_name, COUNT(*) AS runs, SUM(gpu_wh) AS gpu_wh,"
            " SUM(cpu_wh) AS cpu_wh,"
            " SUM((julianday(COALESCE(finished_at, strftime('%Y-%m-%dT%H:%M:%fZ','now')))"
            "      - julianday(COALESCE(started_at, created_at))) * 86400) AS seconds"
            " FROM runs WHERE gpu_wh IS NOT NULL AND created_at >= ?"
            " GROUP BY flow_id ORDER BY SUM(gpu_wh) + COALESCE(SUM(cpu_wh), 0) DESC", (since,))]

    def list_pending(self) -> list[dict]:
        """Queued runs, in FIFO order — for queue position + restart recovery."""
        return [dict(r) for r in self._q(
            "SELECT * FROM runs WHERE status = 'pending'"
            " ORDER BY created_at ASC, id ASC")]

    def sweep_stale(self) -> int:
        """Rows left 'running' by a dead daemon — nothing is executing them.
        Called at startup; pending rows are NOT touched (they restore)."""
        cur = self._x(
            "UPDATE runs SET status = 'aborted', finished_at = ?,"
            " error = 'daemon restarted while run was in-flight'"
            " WHERE status = 'running'", (_now(),))
        return cur.rowcount

    def get_run(self, run_id: str) -> dict | None:
        row = self._one("SELECT * FROM runs WHERE id = ?", (run_id,))
        return dict(row) if row else None

    # ORDER BY whitelist for sortable runs views — {d} is ASC/DESC (validated
    # server-side); secondary key keeps order stable while new rows insert
    _RUN_ORDERS = {
        "created":  "created_at {d}, id {d}",
        "name":     "flow_id COLLATE NOCASE {d}, created_at DESC, id DESC",
        "status":   "CASE status WHEN 'running' THEN 0 WHEN 'pending' THEN 1"
                    " WHEN 'failed' THEN 2 WHEN 'aborted' THEN 3"
                    " WHEN 'cancelled' THEN 4 ELSE 5 END {d}, created_at DESC, id DESC",
        "trigger":  "trigger COLLATE NOCASE {d}, created_at DESC, id DESC",
        # unfinished rows measure as still-elapsing (finished → now)
        "duration": "(julianday(COALESCE(finished_at,"
                    " strftime('%Y-%m-%dT%H:%M:%fZ','now')))"
                    " - julianday(COALESCE(started_at, created_at))) {d},"
                    " created_at DESC, id DESC",
        "started":  "COALESCE(started_at, created_at) {d}, created_at DESC, id DESC",
        "finished": "finished_at IS NULL {d}, finished_at {d}, created_at DESC, id DESC",
        "energy":   "gpu_wh IS NULL, gpu_wh + COALESCE(cpu_wh, 0) {d}, created_at DESC, id DESC",
    }

    def list_runs(self, limit: int = 50, before: tuple[str, str] | None = None,
                  sort: str = "created", direction: str = "desc") -> list[dict]:
        # keyset pagination — `before` is the (created_at, id) cursor of the
        # last row seen; stable while new runs insert at the top. Only valid
        # for the default ordering; other sorts fetch a single page.
        if before and sort == "created":
            rows = self._q(
                "SELECT * FROM runs"
                " WHERE created_at < ? OR (created_at = ? AND id < ?)"
                " ORDER BY created_at DESC, id DESC LIMIT ?",
                (before[0], before[0], before[1], limit),
            )
        else:
            d = "ASC" if direction == "asc" else "DESC"
            order = self._RUN_ORDERS.get(sort, self._RUN_ORDERS["created"]).format(d=d)
            rows = self._q(f"SELECT * FROM runs ORDER BY {order} LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def recent_by_flow(self, n: int = 12) -> dict[str, list[dict]]:
        """flow_id → its last n runs, oldest first — the cards' history strip."""
        rows = self._q(
            "SELECT id, flow_id, status, started_at, finished_at, created_at FROM ("
            " SELECT *, ROW_NUMBER() OVER ("
            "   PARTITION BY flow_id ORDER BY created_at DESC, id DESC) AS rn"
            " FROM runs WHERE trigger != 'step') WHERE rn <= ?"   # trying a step isn't a run
            " ORDER BY created_at ASC, id ASC", (n,))
        out: dict[str, list[dict]] = {}
        for r in rows:
            out.setdefault(r["flow_id"], []).append(dict(r))
        return out

    def last_done(self, flow_id: str, node_id: str) -> dict | None:
        """The newest run in which this step succeeded."""
        row = self._one(
            "SELECT r.id, r.created_at FROM node_results n JOIN runs r ON r.id = n.run_id"
            " WHERE r.flow_id = ? AND n.node_id = ? AND n.status = 'done'"
            " ORDER BY r.created_at DESC, r.id DESC LIMIT 1", (flow_id, node_id))
        return dict(row) if row else None

    def finished_before(self, iso: str) -> list[str]:
        """Ids of finished runs older than `iso` — prune candidates."""
        return [r["id"] for r in self._q(
            "SELECT id FROM runs WHERE finished_at IS NOT NULL AND finished_at < ?"
            " AND status NOT IN ('running', 'pending') ORDER BY finished_at", (iso,))]

    def delete_run(self, run_id: str) -> None:
        self._x("DELETE FROM runs WHERE id = ?", (run_id,))  # node rows cascade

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
        if status in _NODE_END:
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
                    _now() if status in _NODE_END else None,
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
