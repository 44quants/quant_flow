"""qflow — QuantFlow CLI.

    qflow validate <file.yaml>    check a flow spec
    qflow list                    flows in the store
    qflow run <id|file.yaml>      execute a flow in the foreground
    qflow runs                    recent run history
    qflow doctor                  check system deps (bwrap, opencode, ollama, GPU)
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import __version__, spec
from .config import CONF_DIR, DATA_DIR, DB_PATH, FLOWS_DIR, RUNS_DIR, load
from .db import DB
from .engine.executor import run_flow

app = typer.Typer(help="QuantFlow — intelligence in small doses.", no_args_is_help=True)
console = Console()
err_console = Console(stderr=True)

def _db() -> DB:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DB(DB_PATH)


def _resolve(ref: str) -> Path:
    p = spec.find_flow(ref, FLOWS_DIR)
    if not p:
        err_console.print(f"[red]flow '{ref}' not found[/] — give a path or an id from 'qflow list'")
        raise typer.Exit(2)
    return p


@app.command()
def validate(file: Path = typer.Argument(..., help="flow spec file")):
    """Validate a flow YAML — schema, edges, lint warnings."""
    r = spec.load(file)
    for w in r.warnings:
        err_console.print(f"[yellow]warn[/] {w}")
    for e in r.errors:
        err_console.print(f"[red]error[/] {e}")
    if r.ok and r.flow:
        n = len(r.flow.nodes)
        console.print(f"[green]✓[/] {r.flow.id} — {r.flow.name} · {n} node{'s' if n != 1 else ''}")
        return
    raise typer.Exit(1)


@app.command("list")
def list_flows():
    """List flows in ~/.local/share/quantflow/flows/."""
    if not FLOWS_DIR.is_dir():
        console.print(f"[dim]no flows dir yet ({FLOWS_DIR})[/]")
        return
    t = Table("id", "name", "nodes", "schedule", "file", box=None)
    found = False
    for f in sorted(FLOWS_DIR.glob("*.y*ml")):
        r = spec.load(f)
        if not r.flow:
            t.add_row("—", f"[red]invalid[/]", "—", "—", f.name)
            continue
        found = True
        fl = r.flow
        t.add_row(fl.id, fl.name, str(len(fl.nodes)), fl.schedule or "—", f.name)
    if not found and not list(FLOWS_DIR.glob("*.y*ml")):
        console.print(f"[dim]no flows in {FLOWS_DIR}[/]")
        return
    console.print(t)


@app.command()
def run(ref: str = typer.Argument(..., help="flow id from the store, or a path to a .yaml"),
        verbose: bool = typer.Option(False, "--verbose", "-v", help="stream node logs live")):
    """Execute a flow in the foreground (sequential nodes — M1)."""
    path = _resolve(ref)
    r = spec.load(path)
    for w in r.warnings:
        err_console.print(f"[yellow]warn[/] {w}")
    if not r.ok or not r.flow:
        for e in r.errors:
            err_console.print(f"[red]error[/] {e}")
        raise typer.Exit(1)
    flow = r.flow
    console.print(f"[bold]{flow.name}[/] [dim]({flow.id})[/] — {len(flow.nodes)} node(s)")

    def emit(ev: dict) -> None:
        t = ev["type"]
        if t == "node_start":
            console.print(f"  [cyan]▸ {ev['node']}[/] [dim]{ev['kind']}[/] running…")
        elif t == "node_end":
            if ev["status"] == "done":
                dur = ev.get("duration_s")
                console.print(f"  [green]✓ {ev['node']}[/]" + (f" [dim]{dur}s[/]" if dur is not None else ""))
            elif ev["status"] == "skipped":
                console.print(f"  [dim]– {ev['node']} skipped[/]")
            else:
                tag = "timeout" if ev.get("timeout") else f"exit={ev.get('exit_code')}"
                console.print(f"  [red]✗ {ev['node']}[/] {tag}")
        elif t == "log" and verbose:
            console.print(f"    [dim]{ev['line']}[/]")
        elif t == "warn":
            err_console.print(f"  [yellow]warn[/] {ev['node']}: {ev['msg']}")
        elif t == "run_done":
            if ev["status"] == "completed":
                console.print(f"[green]run {ev['run_id']} → completed[/]")
            else:
                err_console.print(f"[red]run {ev['run_id']} → failed[/] {ev.get('error', '')}")

    res = run_flow(flow, _db(), RUNS_DIR, CONF_DIR, emit=emit)
    if res["status"] != "completed":
        raise typer.Exit(1)


@app.command("runs")
def list_runs(limit: int = typer.Option(20, help="max rows")):
    """Recent run history."""
    rows = _db().list_runs(limit)
    if not rows:
        console.print("[dim]no runs yet[/]")
        return
    t = Table("run", "flow", "status", "started", "finished", box=None)
    for r in rows:
        color = {"completed": "green", "failed": "red", "running": "cyan"}.get(r["status"], "")
        t.add_row(r["id"], r["flow_id"], f"[{color}]{r['status']}[/]",
                  r["created_at"][:19], (r.get("finished_at") or "—")[:19])
    console.print(t)


@app.command()
def serve(port: int = typer.Option(0, help="override config port (default 8400)")):
    """Run the daemon: engine + scheduler + REST + canvas UI."""
    from .server import serve as _serve
    cfg = load()
    if port:
        cfg.port = port
    _serve(cfg)


@app.command()
def export(ref: str = typer.Argument(..., help="flow id or yaml path"),
           out: Path = typer.Option(None, "-o", help="output file (default stdout)")):
    """Compile a flow to a standalone bash script (best-effort parity)."""
    from .engine.export import to_bash
    path = _resolve(ref)
    r = spec.load(path)
    if not r.ok or not r.flow:
        for e in r.errors:
            err_console.print(f"[red]error[/] {e}")
        raise typer.Exit(1)
    code = to_bash(r.flow)
    if out:
        out.write_text(code)
        out.chmod(0o755)
        console.print(f"[green]✓[/] wrote {out}")
    else:
        print(code)


@app.command()
def stop(run_id: str = typer.Argument(..., help="run id to abort (daemon must be up)")):
    """Kill-switch a running run via the daemon API."""
    import httpx
    cfg = load()
    try:
        r = httpx.post(f"http://127.0.0.1:{cfg.port}/api/runs/{run_id}/stop", timeout=5)
        ok = r.json().get("ok")
        console.print(f"[{'green' if ok else 'red'}]{'stopped' if ok else 'not running'}[/] {run_id}")
    except Exception as e:
        err_console.print(f"[red]daemon unreachable[/] — {e}")
        raise typer.Exit(1)


@app.command()
def doctor():
    """Check system dependencies."""
    checks = [
        ("bubblewrap (bwrap)", "bwrap", "sandbox — REQUIRED for M2 isolation"),
        ("opencode", "opencode", "agent nodes"),
        ("ollama", "ollama", "model registry / agent backend"),
        ("nvidia-smi", "nvidia-smi", "VRAM auto-detect"),
        ("node", "node", "common script-node runtime"),
        ("git", "git", "common script-node tool"),
    ]
    t = Table("tool", "present", "needed for", box=None)
    for label, exe, why in checks:
        present = shutil.which(exe) is not None
        t.add_row(label, "[green]yes[/]" if present else "[yellow]missing[/]", why)
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5)
        if out.returncode == 0:
            tot = sum(int(x.strip()) for x in out.stdout.strip().splitlines() if x.strip())
            t.add_row("VRAM total", f"[green]{tot / 1024:.0f} GB[/]", "nvidia-smi")
    except Exception:
        pass
    console.print(t)


@app.command()
def version():
    """Show version."""
    console.print(f"quantflow {__version__}")
