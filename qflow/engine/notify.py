# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Notifier — send run/node events out through channels.

Two call sites:
- flow-level `notify:` — dispatched by whoever runs run_flow to completion
  (daemon queue worker, or `qflow run`'s emit wrapper) on run_done.
- `kind: notify` nodes — dispatched by the executor mid-graph.

Dispatch happens in the daemon/CLI process, NOT inside the sandbox — SMTP
passwords and webhook tokens are resolved from secrets.toml here and never
enter a sandboxed environment. All channels are stdlib-only.
"""
from __future__ import annotations

import json
import os
import shutil
import smtplib
import subprocess
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable

Emit = Callable[[dict], None]


def load_secrets(conf_dir: Path) -> dict[str, str]:
    f = conf_dir / "secrets.toml"
    if not f.exists():
        return {}
    try:
        import tomllib as _t
        raw = _t.loads(f.read_text())
    except Exception:
        return {}
    return {k: str(v) for k, v in raw.items() if isinstance(v, (str, int, float))}


class _Safe(dict):
    def __missing__(self, k: str) -> str:
        return "{" + k + "}"


def render(template: str, ctx: dict[str, Any]) -> str:
    return template.format_map(_Safe({k: "" if v is None else str(v)
                                      for k, v in ctx.items()}))


def _send_desktop(ch: dict, ctx: dict, timeout: float) -> tuple[bool, str]:
    if not shutil.which("notify-send"):
        return False, "notify-send not installed"
    title = render(ch.get("title") or "QuantFlow · {flow}", ctx)
    body = render(ctx.get("message") or "", ctx)
    r = subprocess.run(["notify-send", "-a", "QuantFlow", title, body],
                       capture_output=True, text=True, timeout=timeout)
    return (r.returncode == 0, r.stderr.strip() or "sent")


def _send_webhook(ch: dict, ctx: dict, timeout: float) -> tuple[bool, str]:
    # run_dir is a path on this computer: no business of whoever gets the message
    body = {k: v for k, v in ctx.items() if not callable(v) and k != "run_dir"}
    body["message"] = render(ctx.get("message") or "", ctx)
    req = urllib.request.Request(
        ch["url"], data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "quantflow"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return (200 <= r.status < 300, f"HTTP {r.status}")
    except Exception as e:
        return False, str(e)


def _send_command(ch: dict, ctx: dict, timeout: float) -> tuple[bool, str]:
    env = dict(os.environ)
    env.update({f"QFLOW_{k.upper()}": str(v) for k, v in ctx.items()
                if not callable(v)})
    env["QFLOW_MESSAGE"] = render(ctx.get("message") or "", ctx)
    try:
        r = subprocess.run(["bash", "-c", render(ch["run"], ctx)], env=env,
                           capture_output=True, text=True, timeout=timeout)
        return (r.returncode == 0,
                (r.stderr or r.stdout).strip()[-200:] or f"exit {r.returncode}")
    except subprocess.TimeoutExpired:
        return False, "command timed out"


def _send_smtp(ch: dict, ctx: dict, timeout: float,
               secrets: dict[str, str]) -> tuple[bool, str]:
    msg = EmailMessage()
    msg["To"] = ch["to"]
    msg["From"] = ch.get("from") or ch.get("user") or "qflow@localhost"
    msg["Subject"] = render(
        ch.get("subject") or "[{status}] {flow} · run {run_id}", ctx)
    msg.set_content(render(ctx.get("message") or "", ctx) + "\n")
    password = secrets.get(ch.get("password_secret") or "", "")
    try:
        if int(ch.get("port", 587)) == 465:
            smtp = smtplib.SMTP_SSL(ch["host"], 465, timeout=timeout)
        else:
            smtp = smtplib.SMTP(ch["host"], int(ch.get("port", 587)),
                                timeout=timeout)
        with smtp:
            if ch.get("starttls", True) and int(ch.get("port", 587)) != 465:
                smtp.starttls()
            if ch.get("user"):
                smtp.login(ch["user"], password)
            smtp.send_message(msg)
        return True, "sent"
    except Exception as e:
        return False, str(e)


def send(channel: dict, ctx: dict[str, Any], conf_dir: Path,
         timeout: float = 15.0) -> tuple[bool, str]:
    """Dispatch one normalized channel dict. Returns (ok, detail)."""
    t = channel.get("type")
    secrets = load_secrets(conf_dir)
    if t == "desktop":
        return _send_desktop(channel, ctx, timeout)
    if t == "webhook":
        return _send_webhook(channel, ctx, timeout)
    if t == "command":
        return _send_command(channel, ctx, timeout)
    if t == "smtp":
        return _send_smtp(channel, ctx, timeout, secrets)
    return False, f"unknown channel '{t}'"


def dispatch(channels: list[dict], ctx: dict[str, Any], conf_dir: Path,
             emit: Emit, where: str = "") -> bool:
    """Send through every channel; failures warn, never raise. True if all ok."""
    ok_all = True
    for ch in channels:
        try:
            ok, detail = send(ch, ctx, conf_dir)
        except Exception as e:  # a broken channel must not break the run
            ok, detail = False, str(e)
        if not ok:
            ok_all = False
            emit({"type": "warn", "node": ctx.get("node", ""),
                  "msg": f"notify {ch.get('type')} failed ({where}): {detail}"})
    return ok_all


def run_done(flow: Any, summary: dict[str, Any], conf_dir: Path,
             emit: Emit = lambda e: None) -> None:
    """Flow-level notify — called after run_flow returns, daemon or CLI."""
    nfy = getattr(flow, "notify", None) or {}
    status = summary.get("status", "")
    if status not in nfy.get("on", []):
        return
    dur = ""
    try:
        st = summary.get("started") or 0
        fin = summary.get("finished") or 0
        if st and fin:
            s = int(fin - st)
            dur = f"{s // 60}m{s % 60}s" if s >= 60 else f"{s}s"
    except Exception:
        pass
    ctx = {"flow": flow.id, "flow_name": flow.name, "run_id": summary.get("run_id"),
           "run_dir": summary.get("run_dir") or "", "status": status, "error": summary.get("error") or "",
           "duration": dur,
           "message": nfy.get("message") or
                      "{flow_name} → {status}" + (" ({error})" if summary.get("error") else "") +
                      (f" in {dur}" if dur else "")}
    dispatch(nfy.get("channels", []), ctx, conf_dir, emit, where="run_done")
