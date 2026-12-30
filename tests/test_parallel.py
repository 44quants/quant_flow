#!/usr/bin/env python3
# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Parallel fork execution tests — `parallel: true` on a declared-branches
fork runs its chains in threads.

Covers: timing overlap, sequential fallback, per-chain failure isolation,
on_fail=continue, kill-switch reaping, the runtime free-VRAM gate, the join
barrier, skipped-node events, and spec validation of `parallel` misuse.

Run: uv run python tests/test_parallel.py
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from qflow import spec  # noqa: E402
from qflow.db import DB  # noqa: E402
from qflow.engine import executor, vram  # noqa: E402

FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok  {name}")
    else:
        print(f" FAIL {name} — {detail}")
        FAILURES.append(f"{name}: {detail}")


def run(yaml_text: str, handle: executor.RunHandle | None = None):
    """Run a flow to completion in a temp sandbox; return (result, events)."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "conf").mkdir()
        fp = tmp / "f.yaml"
        fp.write_text("id: t-par\n" + yaml_text)
        r = spec.load(fp)
        assert r.flow is not None, f"spec errors: {r.errors}"
        db = DB(tmp / "t.db")
        evts: list[tuple[float, dict]] = []
        t0 = time.time()
        res = executor.run_flow(
            r.flow, db, tmp / "runs", tmp / "conf",
            emit=lambda e: evts.append((time.time() - t0, e)),
            handle=handle)
        return res, evts


def ends(evts, nid):
    return [e for _, e in evts if e["type"] == "node_end" and e["node"] == nid]


def status(evts, nid):
    es = ends(evts, nid)
    return es[-1].get("status") if es else None


def t_at(evts, typ, nid):
    return next((t for t, e in evts if e["type"] == typ and e["node"] == nid), None)


# ---------------------------------------------------------------- timing

def t_overlap():
    yaml = """nodes:
- {id: f, kind: fork, branches: [[a1], [b1]], parallel: true}
- {id: a1, kind: script, run: "sleep 0.8; echo A"}
- {id: b1, kind: script, run: "sleep 0.8; echo B"}
- {id: j, kind: join}
edges: [[f, j]]
"""
    res, evts = run(yaml)
    check("parallel: run completed", res["status"] == "completed", res["status"])
    dur = res["finished"] - res["started"]
    check("parallel: wall time < 1.5s (two 0.8s sleeps overlap)", dur < 1.5,
          f"{dur:.2f}s")
    check("parallel: b1 started before a1 ended",
          (t_at(evts, "node_start", "b1") or 9) < (t_at(evts, "node_end", "a1") or 0))
    check("parallel: fork logged ∥ line",
          any(e["type"] == "log" and e["node"] == "f"
              and "∥" in (e.get("line") or "") for _, e in evts))


def t_sequential_default():
    yaml = """nodes:
- {id: f, kind: fork, branches: [[a1], [b1]]}
- {id: a1, kind: script, run: "sleep 0.6; echo A"}
- {id: b1, kind: script, run: "sleep 0.6; echo B"}
- {id: j, kind: join}
edges: [[f, j]]
"""
    res, evts = run(yaml)
    dur = res["finished"] - res["started"]
    check("sequential fork: completed", res["status"] == "completed", res["status"])
    check("sequential fork: serialized (≥1.1s)", dur >= 1.1, f"{dur:.2f}s")
    check("sequential fork: a1 ended before b1 started",
          (t_at(evts, "node_end", "a1") or 9) < (t_at(evts, "node_start", "b1") or 0))


# ------------------------------------------------------------ failures

def t_chain_isolation():
    yaml = """nodes:
- {id: f, kind: fork, branches: [[a1, a2], [b1, b2]], parallel: true}
- {id: a1, kind: script, run: "exit 1"}
- {id: a2, kind: script, run: "echo never"}
- {id: b1, kind: script, run: "sleep 0.3; echo b1"}
- {id: b2, kind: script, run: "echo b2"}
- {id: j, kind: join}
edges: [[f, j]]
"""
    res, evts = run(yaml)
    check("isolation: run failed", res["status"] == "failed", res["status"])
    check("isolation: a1 failed", status(evts, "a1") == "failed")
    check("isolation: a2 skipped (chain aborted)",
          status(evts, "a2") == "skipped", status(evts, "a2"))
    check("isolation: sibling chain unaffected — b1,b2 done",
          status(evts, "b1") == "done" and status(evts, "b2") == "done")
    check("isolation: fork failed", status(evts, "f") == "failed")


def t_onfail_continue_in_chain():
    yaml = """nodes:
- {id: f, kind: fork, branches: [[c1, c2], [d1]], parallel: true}
- {id: c1, kind: script, run: "exit 3", on_fail: continue}
- {id: c2, kind: script, run: "echo c2"}
- {id: d1, kind: script, run: "echo d1"}
- {id: j, kind: join}
edges: [[f, j]]
"""
    res, evts = run(yaml)
    check("continue: run completed despite c1 failure",
          res["status"] == "completed", res["status"])
    check("continue: c2 ran after c1 failed", status(evts, "c2") == "done")
    check("continue: fork done (failure absorbed)", status(evts, "f") == "done")


def t_kill_switch():
    yaml = """nodes:
- {id: f, kind: fork, branches: [[s1, s3], [s2]], parallel: true}
- {id: s1, kind: script, run: "sleep 30"}
- {id: s2, kind: script, run: "sleep 30"}
- {id: s3, kind: script, run: "echo s3"}
- {id: j, kind: join}
edges: [[f, j]]
"""
    handle = executor.RunHandle("t")
    out: dict = {}

    def _go():
        out["res"], out["evts"] = run(yaml, handle=handle)

    th = threading.Thread(target=_go)
    t0 = time.time()
    th.start()
    time.sleep(0.6)
    handle.request_stop()
    th.join(timeout=15)
    check("kill: run thread finished promptly",
          not th.is_alive() and time.time() - t0 < 12)
    res, evts = out["res"], out["evts"]
    check("kill: run aborted", res["status"] == "aborted", res["status"])
    check("kill: in-flight nodes aborted",
          status(evts, "s1") == "aborted" and status(evts, "s2") == "aborted")
    check("kill: later chain node skipped", status(evts, "s3") == "skipped")


# -------------------------------------------------------------- vram gate

def _patched(vram_kwargs):
    saved = (vram.fork_need_gb, vram.free_gb)
    vram.fork_need_gb = lambda *a, **k: vram_kwargs["need"]
    vram.free_gb = lambda *a, **k: vram_kwargs["free"]
    return saved


def _restore(saved):
    vram.fork_need_gb, vram.free_gb = saved


def t_vram_gate_fail():
    yaml = """on_vram: fail
nodes:
- {id: f, kind: fork, branches: [[m1], [m2]], parallel: true}
- {id: m1, kind: script, run: "echo m1"}
- {id: m2, kind: script, run: "echo m2"}
- {id: j, kind: join}
edges: [[f, j]]
"""
    saved = _patched({"need": 100.0, "free": 2.0})
    try:
        res, evts = run(yaml)
    finally:
        _restore(saved)
    check("vram-fail: run failed", res["status"] == "failed", res["status"])
    check("vram-fail: fork failed", status(evts, "f") == "failed")
    check("vram-fail: branch nodes skipped, never started",
          status(evts, "m1") == "skipped" and status(evts, "m2") == "skipped"
          and t_at(evts, "node_start", "m1") is None)
    check("vram-fail: warn emitted",
          any(e["type"] == "warn" and "free" in (e.get("msg") or "")
              for _, e in evts))


def t_vram_gate_warn_proceeds():
    yaml = """on_vram: warn
nodes:
- {id: f, kind: fork, branches: [[m1], [m2]], parallel: true}
- {id: m1, kind: script, run: "echo m1"}
- {id: m2, kind: script, run: "echo m2"}
- {id: j, kind: join}
edges: [[f, j]]
"""
    saved = _patched({"need": 100.0, "free": 2.0})
    try:
        res, evts = run(yaml)
    finally:
        _restore(saved)
    check("vram-warn: run completed despite over-budget fork",
          res["status"] == "completed", res["status"])
    check("vram-warn: warn emitted",
          any(e["type"] == "warn" and "free" in (e.get("msg") or "")
              for _, e in evts))
    check("vram-warn: branches ran",
          status(evts, "m1") == "done" and status(evts, "m2") == "done")


# ------------------------------------------------------------- barrier

def t_join_barrier():
    yaml = """nodes:
- {id: f, kind: fork, branches: [[long], [short]], parallel: true}
- {id: long, kind: script, run: "sleep 1.0; echo long"}
- {id: short, kind: script, run: "echo short"}
- {id: j, kind: join}
- {id: tail, kind: script, run: "echo tail"}
edges: [[f, j], [j, tail]]
"""
    res, evts = run(yaml)
    check("barrier: completed", res["status"] == "completed", res["status"])
    tail_s = t_at(evts, "node_start", "tail")
    long_e = t_at(evts, "node_end", "long")
    short_e = t_at(evts, "node_end", "short")
    check("barrier: tail started only after BOTH chains ended",
          bool(tail_s and long_e and short_e and tail_s > long_e > short_e),
          f"tail={tail_s} long={long_e} short={short_e}")


# ---------------------------------------------------------- validation

def t_spec_warnings():
    with tempfile.TemporaryDirectory() as td:
        fp = Path(td) / "f.yaml"
        fp.write_text("""id: t-spec
nodes:
- {id: s, kind: script, run: "echo x", parallel: true}
- {id: f, kind: fork, parallel: true}
- {id: a, kind: script, run: "echo a"}
- {id: b, kind: script, run: "echo b"}
- {id: j, kind: join}
edges: [[f, a], [f, b], [a, j], [b, j]]
""")
        r = spec.load(fp)
        ws = " | ".join(r.warnings)
        check("spec: 'parallel' on script node warns", "fork-only" in ws, ws)
        check("spec: parallel on edge-fan-out fork warns",
              "edge fan-out" in ws, ws)


if __name__ == "__main__":
    for fn in [t_overlap, t_sequential_default, t_chain_isolation,
               t_onfail_continue_in_chain, t_kill_switch,
               t_vram_gate_fail, t_vram_gate_warn_proceeds,
               t_join_barrier, t_spec_warnings]:
        print(f"— {fn.__name__}")
        fn()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILURE(S)")
        sys.exit(1)
    print("all parallel-fork tests passed")
