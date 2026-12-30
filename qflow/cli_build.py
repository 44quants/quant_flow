# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Building flows from the shell — the canvas's gestures as commands.

Every command reads the flow file, applies one edit from edit.py, and writes
it back only if the result still validates.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape
from rich.table import Table

from . import edit, spec
from .cli import (_db, _flows_dir, _resolve, app, console, err_console,
                  print_problems)
from .config import load

BUILD = "Build a flow"


def _fail(msg: str) -> None:
    err_console.print(f"[red]error[/] {escape(msg)}", soft_wrap=True)
    raise typer.Exit(1)


def _store(ref: str, path: Path, doc: dict, focus: str | None = None) -> None:
    """Write an edited flow, unless the edit broke it, and show where we are."""
    text = edit.dumps(doc)
    r = spec.loads(text, path)
    if r.errors and spec.load(path).ok:
        for e in r.errors:
            err_console.print(f"[red]error[/] {escape(e)}", soft_wrap=True)
        _fail("nothing changed")
    kept = edit.write(path, text)
    if kept:
        err_console.print(f"[yellow]note[/] comments don't survive an edit; "
                          f"the old file is {kept}", soft_wrap=True)
    _outline(doc, focus)
    print_problems(ref, text, focus)


def _apply(ref: str, op: dict) -> None:
    path = _resolve(ref)
    try:
        doc, focus = edit.apply(edit.read(path), op)
    except edit.EditError as e:
        _fail(str(e))
    _store(ref, path, doc, focus)


def _pairs(args: list[str]) -> dict[str, Any]:
    """key=value words. `key=@file` reads the value from a file, `@-` from stdin."""
    out: dict[str, Any] = {}
    for a in args:
        key, eq, val = a.partition("=")
        if not eq:
            _fail(f"'{a}' should be key=value")
        if val == "@-":
            val = sys.stdin.read().rstrip("\n")
        elif val.startswith("@") and Path(val[1:]).expanduser().is_file():
            val = Path(val[1:]).expanduser().read_text().rstrip("\n")
        try:
            out[{"name": "id"}.get(key, key)] = edit.parse_value(key, val)
        except edit.EditError as e:
            _fail(str(e))
    return out


# ---------------------------------------------------------------- looking

def _gist(n: dict) -> str:
    kind = n["kind"]
    if kind == "script":
        lines = [ln.strip() for ln in str(n.get("run") or "").splitlines()]
        text = next((ln for ln in lines if ln and not ln.startswith(("#", "set -"))), "")
    elif kind == "agent":
        text = " · ".join(x for x in ((n.get("model") or "").removeprefix("ollama/"),
                                      n.get("agent"), n.get("prompt")) if x)
    else:
        text = n.get("message") or n.get("channel") or ""
    text = " ".join(str(text).split())
    return text if len(text) <= 46 else text[:45] + "…"


def _outline(doc: dict, focus: str | None = None, files: dict | None = None) -> None:
    d = edit.Doc(doc)
    r = spec.loads(edit.dumps(doc))
    order = [n for lv in r.flow.levels() for n in lv] if r.flow else d.ids()
    # Steps on one level run in this order too, but keep each line together
    t = Table(box=None, show_header=False, padding=(0, 2, 0, 0))
    trigs = r.flow.triggers if r.flow else []
    from .engine.triggers import summarize
    t.add_row("[yellow]●[/] start", "", "[dim]" + escape(
        " · ".join(summarize(x) for x in trigs) or "started by hand") + "[/]")
    prev = "start"

    def row(nid: str, lead: str = "") -> None:
        n = d.node(nid)
        mark = "[bold yellow]" if nid == focus else "[bold]"
        note = ""
        if files and nid in files:
            names = [f["path"] for f in files[nid]["files"]]
            note = "→ " + ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "") \
                if names else ""
        elif n.get("produces"):
            note = "→ " + ", ".join(n["produces"])
        came = [p for p in d.preds(nid) or ["start"] if p != prev]
        if came and not lead:
            note = f"← {', '.join(came)}  {note}"
        if d.loose(nid) and len(d.ids()) > 1:
            note = "[yellow]not connected[/]"
        t.add_row(f"{lead}  {mark}{nid}[/]", f"[dim]{n['kind']}[/]", escape(_gist(n)),
                  note if note.startswith("[") else f"[dim]{escape(note)}[/]")

    for nid in order:
        if d.chain_of(nid):
            continue
        n = d.node(nid)
        if n["kind"] == "fork" and n.get("branches"):
            how = "at the same time" if n.get("parallel") else "one branch after the other"
            t.add_row(f"  [yellow]┬[/] {nid}", "", f"[dim]{how}[/]")
            for chain in n["branches"]:
                for i, c in enumerate(chain):
                    row(c, "  [yellow]├[/]" if i == 0 else "  [yellow]│[/]")
        elif n["kind"] in edit.BARS:
            t.add_row(f"  [yellow]{'┬' if n['kind'] == 'fork' else '┴'}[/] {nid}", "", "")
        else:
            row(nid)
        prev = nid
    tell = (r.flow.notify if r.flow else {}) or {}
    t.add_row("[yellow]◎[/] end", "", "[dim]" + escape(
        "tells " + ", ".join(c["type"] for c in tell["channels"]) + " when "
        + "/".join(tell["on"]) if tell.get("channels") else "ends silently") + "[/]")
    console.print(t)


@app.command(rich_help_panel=BUILD)
def tree(ref: str = typer.Argument(..., help="flow id")):
    """Outline of a flow: steps in running order, and the files they left last time."""
    from .engine import inputs
    path = _resolve(ref)
    r = spec.load(path)
    try:
        doc = edit.read(path)
    except (edit.EditError, spec.yaml.YAMLError) as e:
        _fail(str(e))
    console.print(f"[bold]{escape(str(doc.get('name') or doc.get('id')))}[/] [dim]({doc.get('id')})[/]")
    files = inputs.last_files(r.flow, _db(), load().runs_dir) if r.flow else None
    _outline(doc, files=files)
    print_problems(ref, path.read_text())


@app.command(rich_help_panel=BUILD)
def steps():
    """Ready-made steps — add one with `qflow add <flow> <step>`."""
    t = Table("step", "what it does", "", box=None)
    for s in edit.step_library():
        t.add_row(s["id"], s["name"], f"[dim]{escape(s['hint'])}[/]")
    console.print(t)


# ---------------------------------------------------------------- steps

@app.command(rich_help_panel=BUILD)
def add(ref: str = typer.Argument(..., help="flow id"),
        step: str = typer.Argument("script", help="what kind — see 'qflow steps'"),
        settings: list[str] = typer.Argument(None, help="key=value, e.g. name=fetch run='curl …'"),
        after: str = typer.Option("", help="right after this step"),
        before: str = typer.Option("", help="right before this step"),
        beside: str = typer.Option("", help="at the same time as this step")):
    """Add a step. It joins the end of the line unless you say where.

    Settings are the same words the YAML uses: run, prompt, model, workdir,
    produces, sandbox.net… `run=@file.sh` reads a file, `run=@-` reads stdin.
    """
    settings = list(settings or [])
    if "=" in step:                      # `qflow add f name=x run=…` means a script
        settings, step = [step, *settings], "script"
    vals = _pairs(settings)
    if sum(map(bool, (after or before, beside))) > 1:
        _fail("--beside goes alone")
    at = ({"between": [after, before]} if after and before else
          {"after": after, "before": before, "beside": beside})
    _apply(ref, {"op": "add", "step": step, "name": vals.pop("id", None), "set": vals, "at": at})


@app.command("set", rich_help_panel=BUILD)
def set_(ref: str = typer.Argument(..., help="flow id"),
         args: list[str] = typer.Argument(..., help="[step] key=value… (empty value = default)")):
    """Change a step's settings, or the flow's own when no step is named.

    qflow set hello write run='date > "$QFLOW_ARTIFACTS/now"' timeout_min=5
    qflow set hello name="Good morning" on_fail=continue
    """
    if "=" in args[0]:
        path, vals = _resolve(ref), _pairs(args)
        if "name=" in " ".join(args) and "id" in vals:
            vals["name"] = vals.pop("id")
        ours = {"name", "description", "vram_gb", "on_fail", "on_vram"}
        for k in vals:
            if k not in ours:
                _fail(f"unknown flow setting '{k}' — a flow has: {', '.join(sorted(ours))}. "
                      "For a step, name it first")
        try:
            doc = edit.read(path)
        except edit.EditError as e:
            _fail(str(e))
        for k, v in vals.items():
            doc.pop(k, None) if v is None else doc.update({k: v})
        _store(ref, path, doc)
        return
    if len(args) < 2:
        _fail("what should change? e.g. timeout_min=5")
    vals = _pairs(args[1:])
    if "parallel" in vals:               # may have to redraw the branches first
        on = vals.pop("parallel")
        _apply(ref, {"op": "parallel", "node": args[0], "on": bool(on)})
        if not vals:
            return
    _apply(ref, {"op": "set", "node": args[0], "set": vals})


@app.command(rich_help_panel=BUILD)
def move(ref: str = typer.Argument(..., help="flow id"),
         step: str = typer.Argument(..., help="step to move"),
         after: str = typer.Option("", help="right after this step"),
         before: str = typer.Option("", help="right before this step"),
         beside: str = typer.Option("", help="at the same time as this step")):
    """Move a step. Without a place it becomes the last one."""
    at = ({"between": [after, before]} if after and before else
          {"after": after, "before": before, "beside": beside})
    _apply(ref, {"op": "move", "node": step, "at": {k: v for k, v in at.items() if v}})


@app.command(rich_help_panel=BUILD)
def drop(ref: str = typer.Argument(..., help="flow id"),
         step: str = typer.Argument(..., help="step to remove")):
    """Remove a step; its neighbours get connected."""
    _apply(ref, {"op": "remove", "node": step})


@app.command(rich_help_panel=BUILD)
def copy(ref: str = typer.Argument(..., help="flow id"),
         step: str = typer.Argument(..., help="step to duplicate")):
    """Duplicate a step, right after the original."""
    _apply(ref, {"op": "duplicate", "node": step})


@app.command(rich_help_panel=BUILD)
def wire(ref: str = typer.Argument(..., help="flow id"),
         a: str = typer.Argument(..., help="from (a step, or start)"),
         b: str = typer.Argument(..., help="to (a step, or end)")):
    """Connect two steps: b runs after a."""
    _apply(ref, {"op": "connect", "from": a, "to": b})


@app.command(rich_help_panel=BUILD)
def unwire(ref: str = typer.Argument(..., help="flow id"),
           a: str = typer.Argument(..., help="from"), b: str = typer.Argument(..., help="to")):
    """Remove the connection between two steps."""
    _apply(ref, {"op": "disconnect", "from": a, "to": b})


# ---------------------------------------------------------------- start and end

def _flow_part(ref: str) -> tuple[Path, dict, spec.Flow]:
    path = _resolve(ref)
    r = spec.load(path)
    if not r.flow:
        _fail("; ".join(r.errors))
    return path, edit.read(path), r.flow


@app.command(rich_help_panel=BUILD)
def when(ref: str = typer.Argument(..., help="flow id"),
         daily: str = typer.Option("", metavar="HH:MM", help="every day at this time"),
         weekdays: str = typer.Option("", metavar="HH:MM", help="Monday to Friday at this time"),
         cron: str = typer.Option("", help="5-field cron expression"),
         file: str = typer.Option("", metavar="GLOB", help="when matching files change"),
         flow: str = typer.Option("", "--after", metavar="FLOW", help="when that flow completes"),
         webhook: str = typer.Option("", metavar="NAME", help="on a POST to a secret URL"),
         remove: int = typer.Option(-1, metavar="N", help="remove trigger N"),
         off: int = typer.Option(-1, metavar="N", help="switch trigger N off"),
         on: int = typer.Option(-1, metavar="N", help="switch trigger N on")):
    """What starts a flow. Without options: list its triggers."""
    from .engine.triggers import next_fire, summarize
    path, doc, fl = _flow_part(ref)
    trigs = [{k: v for k, v in t.items() if not k.startswith("_")} for t in fl.triggers]
    before = [dict(t) for t in trigs]
    for clock, days in ((daily, "*"), (weekdays, "1-5")):
        if clock:
            h, _, m = clock.partition(":")
            if not (h.isdigit() and (m or "0").isdigit() and int(h) < 24 and int(m or 0) < 60):
                _fail(f"'{clock}' is not a time — write 07:30")
            trigs.append({"kind": "cron", "expr": f"{int(m or 0)} {int(h)} * * {days}"})
    if cron:
        trigs.append({"kind": "cron", "expr": cron})
    if file:
        trigs.append({"kind": "file", "globs": [file], "debounce_s": 5})
    if flow:
        if not spec.find_flow(flow, _flows_dir(), paths=False):
            err_console.print(f"[yellow]warn[/] there is no flow '{escape(flow)}' yet")
        trigs.append({"kind": "flow", "flow": flow, "status": "completed"})
    if webhook:
        trigs.append({"kind": "webhook", "name": webhook})
    for n, change in ((off, {"enabled": False}), (on, {"enabled": True}), (remove, None)):
        if n < 0:
            continue
        if n >= len(before):
            _fail(f"there is no trigger {n}")
        if change is None:
            del trigs[n]
        else:
            trigs[n].update(change)
    if trigs != before:
        doc.pop("schedule", None)        # the old spelling is one of `trigs` now
        doc.pop("triggers", None)
        if trigs:
            doc["triggers"] = trigs
        text = edit.dumps(doc)
        r = spec.loads(text, path)
        if r.errors:
            _fail("; ".join(r.errors))
        edit.write(path, text)
        trigs = r.flow.triggers
    if not trigs:
        console.print("[dim]started by hand only — try --daily 07:00[/]")
        return
    t = Table("#", "starts", "next", "", box=None)
    for i, x in enumerate(trigs):
        nf = next_fire(x["expr"]) if x["kind"] == "cron" else None
        t.add_row(str(i), summarize(x), (nf or "—")[:16].replace("T", " "),
                  "" if x.get("enabled", True) else "[dim]off[/]")
    console.print(t)


@app.command(rich_help_panel=BUILD)
def notify(ref: str = typer.Argument(..., help="flow id"),
           via: list[str] = typer.Argument(None, help="desktop, webhook=URL or command=CMD"),
           on: str = typer.Option("", help="completed, failed, aborted (comma-separated)"),
           off: bool = typer.Option(False, "--off", help="end silently")):
    """Who hears about it when a run ends. Without options: show it."""
    path, doc, fl = _flow_part(ref)
    if via or on or off:
        tell = {} if off else dict(fl.notify)
        if via:
            tell["channels"] = [{"type": v.partition("=")[0], **(
                {"url" if v.startswith("webhook") else "run": v.partition("=")[2]}
                if "=" in v else {})} for v in via]
        if on:
            tell["on"] = [s.strip() for s in on.split(",") if s.strip()]
        doc.pop("notify", None)
        if tell:
            doc["notify"] = {"on": ["completed", "failed"], **tell}
        text = edit.dumps(doc)
        r = spec.loads(text, path)
        if r.errors:
            _fail("; ".join(r.errors))
        edit.write(path, text)
        fl = r.flow
    if not fl.notify.get("channels"):
        console.print("[dim]ends silently — try: qflow notify "
                      f"{escape(ref)} desktop --on failed[/]")
        return
    console.print(f"on {'/'.join(fl.notify['on'])}: " + ", ".join(
        c["type"] + (f" {c.get('url') or c.get('run') or c.get('to') or ''}").rstrip()
        for c in fl.notify["channels"]))
