# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""qflow — QuantFlow CLI.

    qflow list                    flows in the store
    qflow validate <id|file>      check a flow spec
    qflow new <id>                scaffold a flow in the store
    qflow tree <id>               outline: steps in order, files they leave
    qflow steps                   ready-made steps for `qflow add`
    qflow add <id> <step>         add a step (--after, --before, --beside)
    qflow set <id> <step> k=v     change a step (or the flow, without a step)
    qflow move|drop|copy <id> <step>   rearrange; the line stays connected
    qflow wire|unwire <id> a b    connect two steps by hand
    qflow when <id> --daily 07:00 what starts the flow
    qflow notify <id> desktop     who hears about it
    qflow edit <id>               open a flow spec in $EDITOR
    qflow install <file.yaml>     validate + install into the store
    qflow rm <id>                 delete a flow
    qflow run <id|file.yaml>      execute a flow in the foreground
    qflow run <id> --step <name>  try one step on the files earlier steps left
    qflow runs                    recent run history
    qflow show <run_id>           run detail: per-node status + durations
    qflow logs <run_id> <node>    print a node's log
    qflow stop <run_id>           abort a running run (daemon must be up)
    qflow cancel <run_id>         drop a queued (pending) run (daemon must be up)
    qflow schedules               flows with a cron + next fire
    qflow triggers                every flow trigger (cron/file/flow/webhook)
    qflow models                  what agents can run on: ollama, Basalt, llama.cpp…
    qflow energy                  what the runs cost, per flow (--price 0.30)
    qflow pull <model>            pull a model via ollama
    qflow export <id|file>        compile a flow to standalone bash
    qflow token                   print the daemon auth token + login URL
    qflow doctor                  check system deps (bwrap, opencode, ollama, GPU)
    qflow prune --days 30         delete old runs (history, logs, artifacts)
    qflow service install         run the daemon under systemd (user unit)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from . import __version__, advice, energy, spec
from .config import CONF_DIR, ensure_token, load, rotate_token
from . import preflight
from .db import DB
from .engine.executor import RunHandle, run_flow
from .engine.notify import load_secrets
from .servers import Registry, ServerError

app = typer.Typer(help="QuantFlow · Local Agent Orchestration.", no_args_is_help=True)
console = Console()
err_console = Console(stderr=True)

_ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07")


def _version(on: bool) -> None:
    if on:
        print(f"quantflow {__version__}")
        raise typer.Exit()


@app.callback()
def _main(_: bool = typer.Option(False, "--version", callback=_version,
                                 is_eager=True, help="show version and exit")) -> None:
    """QuantFlow · Local Agent Orchestration."""


def _db() -> DB:
    return DB(load().db_path)


def _servers(cfg) -> Registry:
    return Registry(CONF_DIR / "config.toml", cfg.servers_from,
                    secrets=lambda: load_secrets(CONF_DIR))


def _used(run: dict, conf: dict) -> str:
    """'142 Wh · 0.17 zł', or — for a run nobody measured."""
    a = run.get("started_at") or run["created_at"]
    b = run.get("finished_at") or datetime.now(timezone.utc).isoformat()
    s = (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()
    e = energy.bill(run, s, conf)
    return " · ".join(filter(None, (energy.fmt_wh(e["wh"]), energy.fmt_cost(e["cost"], conf)))) \
        if e else "—"


def _flows_dir() -> Path:
    """Store dir — config.toml `flows_dir` wins, default is the const."""
    return load().flows_dir


def _resolve(ref: str) -> Path:
    p = spec.find_flow(ref, _flows_dir())
    if not p:
        err_console.print(f"[red]flow '{ref}' not found[/] — give a path or an id from 'qflow list'")
        raise typer.Exit(2)
    return p


def _status_color(status: str) -> str:
    return {"completed": "green", "done": "green", "failed": "red",
            "running": "cyan", "skipped": "dim", "aborted": "yellow",
            "pending": "magenta", "cancelled": "dim"}.get(status, "")


def _api_headers() -> dict:
    """Daemon auth — token file, QFLOW_TOKEN env wins."""
    tok = os.environ.get("QFLOW_TOKEN") or ensure_token(CONF_DIR)
    return {"Authorization": f"Bearer {tok}"}


@app.command()
def validate(ref: str = typer.Argument(..., help="flow id or spec file path")):
    """Check a flow: schema, wiring, and mistakes that are legal but not meant."""
    path = _resolve(ref)
    r = spec.load(path)
    print_problems(ref, path.read_text())
    if r.ok and r.flow:
        n = len(r.flow.nodes)
        console.print(f"[green]✓[/] {r.flow.id} — {r.flow.name} · {n} node{'s' if n != 1 else ''}")
        return
    raise typer.Exit(1)


def print_problems(ref: str, text: str, only: str | None = None) -> None:
    """Problems with the command that fixes each; `only` = just this step's."""
    for p in advice.check(text, set(load_secrets(CONF_DIR))):
        if only and p["node"] != only and p["level"] != "error":
            continue
        color = "red" if p["level"] == "error" else "yellow"
        where = f"[bold]{p['node']}[/]: " if p["node"] else ""
        err_console.print(f"[{color}]{p['level']}[/] {where}{escape(p['msg'])}", soft_wrap=True)
        if p.get("fix"):
            err_console.print(f"     [dim]{p['fix']['label']}:[/] "
                              f"{escape(advice.as_command(ref, p['fix']['op']))}", soft_wrap=True)


def _all_flow_files() -> list[Path]:
    """Every flow file in the store."""
    return spec.flow_files(_flows_dir())


@app.command("list")
def list_flows():
    """List flows in the store (same set as the UI)."""
    files = _all_flow_files()
    if not files:
        console.print(f"[dim]no flows in {_flows_dir()}[/]")
        return
    t = Table("id", "name", "nodes", "schedule", "file", box=None)
    for f in files:
        r = spec.load(f)
        if not r.flow:
            t.add_row("—", "[red]invalid[/]", "—", "—", f.name)
            continue
        fl = r.flow
        t.add_row(fl.id, fl.name, str(len(fl.nodes)), fl.schedule or "—", f.name)
    console.print(t)


@app.command()
def run(ref: str = typer.Argument(..., help="flow id from the store, or a path to a .yaml"),
        verbose: bool = typer.Option(False, "--verbose", "-v", help="stream node logs live"),
        step: str = typer.Option("", "--step", "-s", help="run only this step, with the files "
                                 "the steps before it left behind last time")):
    """Execute a flow in the foreground (sequential nodes)."""
    path = _resolve(ref)
    r = spec.load(path)
    for w in r.warnings:
        err_console.print(f"[yellow]warn[/] {w}")
    if not r.ok or not r.flow:
        for e in r.errors:
            err_console.print(f"[red]error[/] {e}")
        raise typer.Exit(1)
    flow = r.flow
    if step and (step not in flow.nodes or flow.nodes[step].kind in ("fork", "join")):
        err_console.print(f"[red]no step '{escape(step)}'[/] — see 'qflow tree {ref}'")
        raise typer.Exit(2)
    verbose = verbose or bool(step)     # trying a step means wanting to see it
    console.print(f"[bold]{flow.name}[/] [dim]({flow.id})[/] — "
                  + (f"only {step}" if step else f"{len(flow.nodes)} node(s)"))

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
            console.print(f"    [dim]{escape(ev['line'])}[/]")
        elif t == "warn":
            err_console.print(f"  [yellow]warn[/] {ev['node']}: {escape(ev['msg'])}")
        elif t == "run_done":
            if ev["status"] == "completed":
                console.print(f"[green]run {ev['run_id']} → completed[/]")
            else:
                err_console.print(f"[red]run {ev['run_id']} → {ev['status']}[/] {escape(ev.get('error') or '')}")

    # Ctrl+C = the kill-switch: reap the node, record the run as aborted.
    # On a thread, because reaping waits and takes locks the main one may hold.
    handle = RunHandle("")

    def interrupt(*_: object) -> None:
        err_console.print("[yellow]stopping…[/]")
        threading.Thread(target=handle.request_stop, daemon=True).start()
    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)

    cfg = load()
    res = run_flow(flow, _db(), cfg.runs_dir, CONF_DIR, emit=emit, handle=handle,
                   ollama_url=cfg.ollama_url, overhead=cfg.vram_overhead,
                   step=step or None, servers=_servers(cfg))
    done = _db().get_run(res["run_id"]) or {}
    if done.get("gpu_wh") is not None:
        console.print(f"  [dim]used {_used(done, energy.settings(cfg.home))}[/]")
    if step:
        root = Path(res["run_dir"]) / "artifacts" / step
        for f in sorted(p for p in root.rglob("*") if p.is_file())[:20]:
            console.print(f"  [dim]left[/] {f}", soft_wrap=True)
    else:
        from .engine import notify
        notify.run_done(flow, res, CONF_DIR, emit)
    if res["status"] != "completed":
        raise typer.Exit(1)


@app.command("runs")
def list_runs(limit: int = typer.Option(20, help="max rows")):
    """Recent run history."""
    rows, conf = _db().list_runs(limit), energy.settings(load().home)
    if not rows:
        console.print("[dim]no runs yet[/]")
        return
    t = Table("run", "flow", "status", "trigger", "started", "took", "energy", box=None)
    for r in rows:
        if r.get("trigger") == "step":
            r["trigger"] = f"only {json.loads(r.get('trigger_payload') or '{}').get('step', '?')}"
        t.add_row(r["id"], r["flow_id"],
                  f"[{_status_color(r['status'])}]{r['status']}[/]",
                  r.get("trigger") or "manual",
                  _local(r["created_at"]),
                  _dur(r.get("started_at") or r["created_at"], r.get("finished_at")),
                  _used(r, conf))
    console.print(t)


def _local(iso: str | None) -> str:
    """Stored UTC timestamp → 'YYYY-MM-DD HH:MM:SS' on this machine's clock."""
    if not iso:
        return "—"
    return f"{datetime.fromisoformat(iso).astimezone():%Y-%m-%d %H:%M:%S}"


def _dur(a: str | None, b: str | None) -> str:
    """'34s' / '12.3m' between two ISO timestamps."""
    if not a or not b:
        return "—"
    try:
        s = (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()
    except ValueError:
        return "—"
    return f"{s / 60:.1f}m" if s >= 90 else f"{s:.0f}s"


@app.command()
def show(run_id: str = typer.Argument(..., help="run id (prefix ok if unique)")):
    """Run detail — status plus per-node results."""
    db = _db()
    run = db.get_run(run_id)
    if not run:  # tolerate a unique prefix like the UI's short ids
        cands = [r for r in db.list_runs(500) if r["id"].startswith(run_id)]
        if len(cands) == 1:
            run = db.get_run(cands[0]["id"])
    if not run:
        err_console.print(f"[red]run '{run_id}' not found[/] — see 'qflow runs'")
        raise typer.Exit(2)
    sc = _status_color(run["status"])
    console.print(f"run [bold]{run['id']}[/] · {run['flow_id']} · [{sc}]{run['status']}[/]"
                  f" · {_local(run['created_at'])} → {_local(run.get('finished_at'))}"
                  f" · {_dur(run.get('started_at') or run['created_at'], run.get('finished_at'))}"
                  f" · {_used(run, energy.settings(load().home))}")
    if run.get("error"):
        err_console.print(f"  [red]{escape(run['error'])}[/]")
    nodes = db.run_nodes(run["id"])
    if not nodes:
        console.print("[dim]no node results recorded[/]")
        return
    t = Table("node", "status", "duration", "exit", "energy", box=None)
    for n in nodes:
        st = n["status"]
        t.add_row(n["node_id"], f"[{_status_color(st)}]{st}[/]",
                  _dur(n.get("started_at"), n.get("finished_at")),
                  "—" if n.get("exit_code") is None else str(n["exit_code"]),
                  "—" if (e := energy.bill(json.loads(n.get("detail_json") or "{}"), 0,
                                           energy.DEFAULTS)) is None else energy.fmt_wh(e["wh"]))
    console.print(t)


@app.command()
def logs(run_id: str = typer.Argument(..., help="run id (prefix ok if unique)"),
         node: str = typer.Argument(..., help="node id — see 'qflow show'"),
         tail: int = typer.Option(0, "-n", "--tail", help="last N lines only"),
         raw: bool = typer.Option(False, "--raw", help="keep ANSI codes")):
    """Print a node's log from a past or running run."""
    runs_dir = load().runs_dir
    d = runs_dir / run_id
    if not d.is_dir():  # unique-prefix fallback
        hits = [x for x in runs_dir.iterdir() if x.is_dir() and x.name.startswith(run_id)] \
            if runs_dir.is_dir() else []
        if len(hits) == 1:
            d = hits[0]
    p = d / "logs" / f"{node}.log"
    if not p.exists():
        err_console.print(f"[red]no log {run_id}/{node}[/]")
        raise typer.Exit(2)
    lines = p.read_text(errors="replace").splitlines()
    if tail:
        lines = lines[-tail:]
    text = "\n".join(lines)
    if not raw:
        text = _ANSI.sub("", text)
    print(text)


@app.command()
def serve(port: int = typer.Option(0, help="override config port (default 8400)"),
          open_: bool = typer.Option(False, "--open", help="open the UI in a browser")):
    """Run the daemon: engine + scheduler + REST + canvas UI."""
    from .server import claim, port_busy, serve as _serve
    cfg = load()
    if port:
        cfg.port = port
    if port_busy(cfg.port):
        err_console.print(f"[red]port {cfg.port} is taken[/] — a daemon already running? "
                          "try `systemctl --user status qflow`, or pick --port")
        raise typer.Exit(1)
    lock = claim(cfg.db_path)       # held until this process ends
    if lock is None:
        err_console.print(f"[red]another daemon is using[/] {cfg.db_path} — "
                          "stop it first; two would abort each other's runs")
        raise typer.Exit(1)
    _serve(cfg, open_browser=open_)


@app.command()
def service(action: str = typer.Argument("show", help="show | install | uninstall")):
    """The daemon as a systemd user unit — survives crashes and reboots."""
    from . import service as svc
    if action == "show":
        print(svc.unit_text(), end="")
    elif action == "install":
        try:
            p = svc.install()
        except (OSError, subprocess.CalledProcessError) as e:
            err_console.print(f"[red]systemd refused[/] — {escape(str(e))}")
            raise typer.Exit(1)
        console.print(f"[green]✓[/] {p} — enabled and started")
        console.print("  one more step, or it stops when you log out:  "
                      "[bold]loginctl enable-linger[/]")
    elif action == "uninstall":
        console.print("[green]✓[/] removed" if svc.uninstall() else "[dim]not installed[/]")
    else:
        err_console.print("[red]show, install or uninstall[/]")
        raise typer.Exit(2)


@app.command()
def prune(days: int = typer.Option(30, min=0, help="keep runs finished within N days"),
          yes: bool = typer.Option(False, "--yes", "-y", help="really delete (default: dry run)")):
    """Delete old finished runs — history rows, logs and artifacts."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    db, runs_dir = _db(), load().runs_dir
    ids = db.finished_before(cutoff)
    size = 0
    for rid in ids:
        d = runs_dir / rid
        size += sum(f.lstat().st_size for f in d.rglob("*") if f.is_file())
        if yes:
            shutil.rmtree(d, ignore_errors=True)
            db.delete_run(rid)
    verb = "deleted" if yes else "would delete"
    console.print(f"{verb} [bold]{len(ids)}[/] runs older than {days} days · {size / 2**20:.1f} MiB"
                  + ("" if yes or not ids else "  [dim](add --yes)[/]"))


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
    try:
        code = to_bash(r.flow, _servers(load()))
    except ServerError as e:
        err_console.print(f"[red]error[/] {escape(str(e))}")
        raise typer.Exit(1)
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
        r = httpx.post(f"http://127.0.0.1:{cfg.port}/api/runs/{run_id}/stop",
                       headers=_api_headers(), timeout=5)
        if r.status_code == 401:
            err_console.print("[red]unauthorized[/] — check `qflow token`")
            raise typer.Exit(1)
        ok = r.json().get("ok")
        console.print(f"[{'green' if ok else 'red'}]{'stopped' if ok else 'not running'}[/] {run_id}")
    except typer.Exit:
        raise
    except Exception as e:
        err_console.print(f"[red]daemon unreachable[/] — {e}")
        raise typer.Exit(1)


@app.command()
def cancel(run_id: str = typer.Argument(..., help="queued run id to drop (daemon must be up)")):
    """Cancel a pending (queued) run via the daemon API."""
    import httpx
    cfg = load()
    try:
        r = httpx.post(f"http://127.0.0.1:{cfg.port}/api/runs/{run_id}/cancel",
                       headers=_api_headers(), timeout=5)
        if r.status_code == 401:
            err_console.print("[red]unauthorized[/] — check `qflow token`")
            raise typer.Exit(1)
        if r.json().get("ok"):
            console.print(f"[green]cancelled[/] {run_id}")
        else:
            err_console.print(f"[red]not pending[/] {run_id} — use 'qflow stop' for a running run")
            raise typer.Exit(1)
    except typer.Exit:
        raise
    except Exception as e:
        err_console.print(f"[red]daemon unreachable[/] — {e}")
        raise typer.Exit(1)


@app.command()
def token(rotate: bool = typer.Option(False, "--rotate", help="generate a NEW token, invalidating the old one")):
    """Print the daemon auth token + a ready login URL."""
    cfg = load()
    tok = rotate_token(CONF_DIR) if rotate else ensure_token(CONF_DIR)
    console.print(f"[bold]token[/] {tok}")
    console.print(f"[bold]login[/] http://127.0.0.1:{cfg.port}/?token={tok}")
    console.print("[dim]API: Authorization: Bearer <token> — env override: QFLOW_TOKEN[/]")
    if rotate:
        console.print("[dim]old token invalidated — running daemons pick it up on the next request[/]")


@app.command()
def schedules():
    """Flows with a cron trigger and their next fire."""
    from .engine.triggers import next_fire
    t = Table("flow", "cron", "next fire", box=None)
    found = False
    for f in _all_flow_files():
        r = spec.load(f)
        if not r.flow:
            continue
        for tr in r.flow.triggers:
            if tr["kind"] != "cron":
                continue
            found = True
            nf = next_fire(tr.get("expr", ""))
            t.add_row(r.flow.id, tr.get("expr", ""),
                      (nf or "invalid cron")[:19].replace("T", " "))
    if not found:
        console.print('[dim]no scheduled flows — add a "schedule:" line or a triggers: cron entry[/]')
        return
    console.print(t)


@app.command()
def triggers():
    """Every trigger across all flows (cron/file/flow/webhook)."""
    from .engine.triggers import next_fire, summarize
    t = Table("flow", "#", "kind", "trigger", "next fire", "enabled", box=None)
    found = False
    for f in _all_flow_files():
        r = spec.load(f)
        if not r.flow:
            continue
        for i, tr in enumerate(r.flow.triggers):
            found = True
            nf = next_fire(tr["expr"]) if tr["kind"] == "cron" else None
            t.add_row(r.flow.id, str(i), tr["kind"], summarize(tr),
                      (nf or "—")[:19].replace("T", " "),
                      "yes" if tr.get("enabled", True) else "[dim]off[/]")
    if not found:
        console.print("[dim]no triggers — add 'triggers:' to a flow spec or select the start ● in the editor[/]")
        return
    console.print(t)


@app.command("models")
def list_models():
    """What agents can run on: `model: <this>` in a step."""
    import httpx
    cfg = load()
    t = Table(box=None)
    t.add_column("model", no_wrap=True, min_width=30, overflow="fold")   # there to be copied
    for c in ("size", "in VRAM", "params", "quant", "state"):
        t.add_column(c)
    try:
        r = httpx.get(f"{cfg.ollama_url}/api/tags", timeout=10)
        r.raise_for_status()
        ms = r.json().get("models", [])
    except Exception as e:
        err_console.print(f"[red]ollama unreachable[/] — {e}")
        ms = None
    for m in ms or []:
        gb = m["size"] / 1024**3
        det = m.get("details") or {}
        t.add_row(f"ollama/{m['name']}", f"{gb:.1f} GiB", f"~{gb * cfg.vram_overhead:.1f} GiB",
                  det.get("parameter_size", ""), det.get("quantization_level", ""), "")
    reg = _servers(cfg)
    says = {"ready": "[green]running[/]", "loading": "[cyan]loading[/]",
            "other": "[dim]address in use[/]"}
    rows = reg.rows()
    for s in rows:
        t.add_row(s["ref"], f"{s['size_gb']:.0f} GB" if s["size_gb"] else "—", "—",
                  s["parameter_size"], s["quant"],
                  says.get(s["state"]) or ("[dim]on demand[/]" if s["can_start"]
                                           else "[yellow]not running[/]"))
    for p in reg.problems:
        err_console.print(f"[yellow]warn[/] {escape(p)}")
    console.print(t)
    if ms is None and not rows:
        raise typer.Exit(1)


@app.command("energy")
def energy_report(
        days: int = typer.Option(30, min=1, help="how far back"),
        price: float = typer.Option(None, min=0, help="what a kWh costs you; 0 = don't show money"),
        currency: str = typer.Option(None, help="shown after amounts, e.g. € or zł"),
        rest: float = typer.Option(None, min=0, help="watts of what can't be measured: board, "
                                   "memory, drives, fans"),
        psu: float = typer.Option(None, min=0, max=100, help="efficiency of the power supply in "
                                  "percent, e.g. 90; 0 = leave its losses out")):
    """What the runs cost: measured energy of graphics cards and processor, per flow."""
    cfg = load()
    new = {k: v for k, v in (("price_kwh", price), ("currency", currency), ("rest_w", rest),
                            ("psu_pct", psu))
           if v is not None}
    conf, bad = energy.clean(new, energy.settings(cfg.home))
    if bad:
        err_console.print(f"[red]{bad}[/]")
        raise typer.Exit(2)
    if new:
        energy.save(cfg.home, conf)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = [(r, energy.bill(r, r["seconds"], conf)) for r in _db().energy_by_flow(since)]
    if not rows:
        console.print(f"[dim]no measured runs in the last {days} days[/]")
    else:
        t = Table("flow", "runs", "energy", "per run", "cost", box=None)
        for r, e in rows:
            t.add_row(r["flow_id"], str(r["runs"]), energy.fmt_wh(e["wh"]),
                      energy.fmt_wh(e["wh"] / r["runs"]), energy.fmt_cost(e["cost"], conf) or "—")
        console.print(t)
        wh, cost = (sum(e[k] or 0 for _, e in rows) for k in ("wh", "cost"))
        console.print(f"last {days} days: [bold]{energy.fmt_wh(wh)}[/]"
                      + (f" · [bold]{energy.fmt_cost(cost, conf)}[/]" if conf["price_kwh"] else ""))
    cpu = energy.CpuCounter().readable
    if not cpu:
        console.print("[dim]the processor isn't counted: see deploy/60-cpu-power.rules[/]")
    console.print(f"[dim]{energy.counted(conf, cpu)} · " + (f"{conf['price_kwh']:g} {conf['currency']}/kWh" if conf["price_kwh"]
                  else "set a price with --price 0.30 --currency €") + "[/]")


@app.command()
def pull(name: str = typer.Argument(..., help="model name, e.g. qwen3.5:4b")):
    """Pull a model via ollama (streams progress)."""
    import httpx
    cfg = load()
    console.print(f"[cyan]pulling[/] {name} …")
    try:
        last = ""
        with httpx.stream("POST", f"{cfg.ollama_url}/api/pull",
                          json={"name": name}, timeout=None) as r:
            if r.status_code != 200:
                err_console.print(f"[red]ollama: HTTP {r.status_code}[/]")
                raise typer.Exit(1)
            for line in r.iter_lines():
                if not line:
                    continue
                ev = json.loads(line)
                if ev.get("error"):
                    err_console.print(f"[red]{ev['error']}[/]")
                    raise typer.Exit(1)
                st = ev.get("status", "")
                if st == last:
                    if ev.get("total") and ev.get("completed"):
                        pct = ev["completed"] / ev["total"] * 100
                        print(f"\r  {st} {pct:5.1f}%", end="", flush=True)
                    continue
                if last:
                    print()
                last = st
                print(f"  {st}", flush=True)
        print()
        console.print(f"[green]✓[/] {name} pulled")
    except typer.Exit:
        raise
    except Exception as e:
        err_console.print(f"[red]pull failed[/] — {e}")
        raise typer.Exit(1)


@app.command()
def new(fid: str = typer.Argument(..., help="flow id (slug)"),
        template: str = typer.Option("", "--template", "-t", help="start from a template — `qflow templates`")):
    """Scaffold a flow in the user store."""
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", fid):
        err_console.print("[red]bad id[/] — start with a letter, then letters, digits, - or _")
        raise typer.Exit(2)
    d = _flows_dir()
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{fid}.yaml"
    if p.exists() or spec.find_flow(fid, d):
        err_console.print(f"[red]flow '{fid}' already exists[/]")
        raise typer.Exit(2)
    if template:
        src = spec.TEMPLATES / f"{template}.yaml"
        if src not in spec.flow_files(spec.TEMPLATES):
            err_console.print(f"[red]no template '{escape(template)}'[/] — see 'qflow templates'")
            raise typer.Exit(2)
        p.write_text(re.sub(r"\Aid: .*", f"id: {fid}", src.read_text()))
        console.print(f"[green]✓[/] created {p}", soft_wrap=True)
        console.print(f"  next: qflow tree {fid} · qflow run {fid} -v")
        return
    p.write_text(f'id: {fid}\nname: {fid}\nnodes:\n'
                 '  - id: first-step\n    kind: script\n    run: "echo hello"\n'
                 'edges:\n  - [start, first-step]\n  - [first-step, end]\n')
    console.print(f"[green]✓[/] created {p}", soft_wrap=True)
    console.print(f"  next: qflow set {fid} first-step run='…' · qflow add {fid} script")


@app.command()
def templates():
    """Starter flows — copy one with `qflow new <id> -t <template>`."""
    t = Table("template", "what it shows", box=None)
    for f in spec.flow_files(spec.TEMPLATES):
        fl = spec.load(f).flow
        if fl:
            t.add_row(fl.id, fl.name)
    console.print(t)


@app.command()
def edit(ref: str = typer.Argument(..., help="flow id")):
    """Open a flow spec in $EDITOR."""
    p = _resolve(ref)
    editor = os.environ.get("EDITOR") or os.environ.get("VISUAL") or "vi"
    raise typer.Exit(subprocess.call([editor, str(p)]))


@app.command()
def install(file: Path = typer.Argument(..., help="flow yaml to install")):
    """Validate + install a flow file into the user store."""
    if not file.exists():
        err_console.print(f"[red]no such file {file}[/]")
        raise typer.Exit(2)
    r = spec.load(file)
    for e in r.errors:
        err_console.print(f"[red]error[/] {e}")
    if not r.ok or not r.flow:
        raise typer.Exit(1)
    for w in r.warnings:
        err_console.print(f"[yellow]warn[/] {w}")
    d = _flows_dir()
    d.mkdir(parents=True, exist_ok=True)
    dest = d / f"{r.flow.id}.yaml"
    shutil.copyfile(file, dest)
    console.print(f"[green]✓[/] installed {r.flow.id} → {dest}")


@app.command("rm")
def remove_flow(ref: str = typer.Argument(..., help="flow id to delete")):
    """Delete a flow from the store."""
    p = spec.find_flow(ref, _flows_dir())
    if not p:
        err_console.print(f"[red]flow '{ref}' not found[/] — see 'qflow list'")
        raise typer.Exit(2)
    p.unlink()
    console.print(f"[green]✓[/] deleted {p.name}")


@app.command()
def doctor(flow: str = typer.Option(None, "--flow", "-f",
                                  help="preflight what this flow id/path needs from a host")):
    """Check system dependencies; --flow also reports a flow's host requirements."""
    checks = [
        ("bubblewrap (bwrap)", "bwrap", "sandbox — without it nodes run UNSANDBOXED"),
        ("opencode", "opencode", "agent nodes"),
        ("ollama", "ollama", "model registry / agent backend"),
        ("nvidia-smi", "nvidia-smi", "VRAM auto-detect"),
        ("node", "node", "common script-node runtime"),
        ("git", "git", "common script-node tool"),
        ("notify-send", "notify-send", "desktop notify channel"),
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
    t.add_row("processor power", "[green]readable[/]" if energy.CpuCounter().readable else
              "[yellow]no[/]", "energy of runs; opened by deploy/60-cpu-power.rules")
    # credential hygiene — the secrets store must be owner-only
    sec = CONF_DIR / "secrets.toml"
    if sec.exists():
        mode = sec.stat().st_mode & 0o777
        ok = mode & 0o077 == 0
        t.add_row("secrets.toml perms",
                  "[green]600[/]" if ok else f"[red]{mode:03o} — chmod 600 it[/]",
                  "node env secrets")
    tok = CONF_DIR / "token"
    t.add_row("daemon token", "[green]present[/]" if tok.exists() else "[dim]first serve[/]",
              "API/UI auth")
    console.print(t)

    if flow:
        path = _resolve(flow)
        r = spec.load(path)
        if not r.ok or not r.flow:
            for e in r.errors:
                err_console.print(f"[red]error[/] {e}")
            raise typer.Exit(1)
        rows = preflight.report(r.flow, load(), _flows_dir())
        console.print(f"\nflow [bold]{r.flow.id}[/] — host requirements")
        if not rows:
            console.print("[dim]nothing beyond the daemon itself[/]")
            return
        t2 = Table("item", "here", "needed by / note", box=None)
        miss = 0
        for item, st, note in rows:
            if st == "miss":
                miss += 1
            t2.add_row(item, {"ok": "[green]present[/]",
                              "miss": "[yellow]missing[/]",
                              "info": "[dim]info[/]"}[st], note)
        console.print(t2)
        console.print(f"[{'yellow' if miss else 'green'}]{miss} missing[/] — "
                      f"flow {'needs work to run here' if miss else 'can run here'}")


@app.command(hidden=True)
def version():
    """Show version."""
    print(f"quantflow {__version__}")


from . import cli_build  # noqa: E402,F401 — registers tree, add, set, move, when…
