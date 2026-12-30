# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Files steps leave for each other — what is there, and lending it out.

A step can be run on its own (`qflow run <flow> --step <name>`, "try this
step" in the editor). It then gets the files the steps before it left behind
the last time they worked, so a flow can be built one step at a time without
running all of it after every change.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from ..db import DB
from ..spec import Flow

_OWN = {"logs", "artifacts", "status.json", "trigger.json", ".tools"}
MAX_LISTED = 40


def last_files(flow: Flow, db: DB, runs_dir: Path) -> dict[str, dict]:
    """step → {run, at, files: [{path, size}]} from its last successful run."""
    out = {}
    for nid, n in flow.nodes.items():
        hit = None if n.kind in ("fork", "join", "notify") else db.last_done(flow.id, nid)
        if not hit:
            continue
        root = runs_dir / hit["id"] / "artifacts" / nid
        files = sorted(p for p in root.rglob("*") if p.is_file())[:MAX_LISTED]
        out[nid] = {"run": hit["id"], "at": hit["created_at"], "files": [
            {"path": str(p.relative_to(root)), "size": p.stat().st_size} for p in files]}
    return out


def lend(flow: Flow, step: str, db: DB, runs_dir: Path,
         run_dir: Path) -> tuple[dict[str, str], list[str]]:
    """Copy what the steps before `step` left into this run.

    Copies, not links: the step may write to them, and history must not
    change. Returns ({step: run it came from}, [steps that never finished]).
    """
    took: dict[str, dict] = {}
    missing = []
    for nid in flow.before(step):
        if flow.nodes[nid].kind == "notify":
            continue
        hit = db.last_done(flow.id, nid)
        if hit and (runs_dir / hit["id"]).is_dir():
            took[nid] = hit
        else:
            missing.append(nid)
    # files kept at the top of the run dir have no owner: newest run wins
    for run in sorted({h["id"]: h["created_at"] for h in took.values()}.items(),
                      key=lambda kv: kv[1]):
        for p in (runs_dir / run[0]).iterdir():
            if p.name not in _OWN and not p.name.endswith(".tmp"):
                _copy(p, run_dir / p.name)
    for nid, hit in took.items():
        src = runs_dir / hit["id"] / "artifacts" / nid
        if src.is_dir():
            _copy(src, run_dir / "artifacts" / nid)
    return {nid: h["id"] for nid, h in took.items()}, missing


def _copy(src: Path, dest: Path) -> None:
    if src.is_dir() and not src.is_symlink():
        shutil.copytree(src, dest, symlinks=True, dirs_exist_ok=True)
    elif src.is_file():
        shutil.copy2(src, dest)
