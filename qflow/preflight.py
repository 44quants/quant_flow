# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Per-flow portability preflight — `qflow doctor --flow <id>`.

Scans a flow spec and reports what it needs from a host: tools named in
script bodies, agent models + opencode personas, secrets names, host
paths, notify channels, trigger prerequisites, VRAM budget. Presence is
checked against THIS machine — the same report answers "what must I
install on the target?" when run there (e.g. on a flow file received
by copy).
"""
from __future__ import annotations

import re
import shutil
import tomllib
from pathlib import Path

import httpx

from .config import Config
from .engine import vram
from .servers import Registry, ServerError
from .spec import Flow, find_flow

# (item, status, detail) — status: ok | miss | info
Row = tuple[str, str, str]

_BASH_BUILTINS = {
    "echo", "printf", "cd", "pwd", "test", "true", "false", "source",
    "eval", "exec", "exit", "return", "set", "unset", "shift", "export",
    "local", "declare", "typeset", "readonly", "let", "read", "mapfile",
    "readarray", "wait", "trap", "umask", "ulimit", "alias", "unalias",
    "bg", "fg", "jobs", "kill", "disown", "suspend", "times", "type",
    "hash", "help", "logout", "pushd", "popd", "dirs", "enable",
    "compgen", "complete", "builtin", "command", "getopts", "shopt",
    "caller", "history", "fc", "bind", "break", "continue", "for",
    "while", "until", "if", "then", "else", "elif", "fi", "case",
    "esac", "do", "done", "in", "function", "select", "coproc", "time",
}
_WORD = re.compile(r"[A-Za-z_][\w.+-]*")
_SPLIT = re.compile(r"[|&;(){}<>\n`]+")
_QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")


def _script_tools(run: str) -> list[str]:
    """Command-position words in a bash body — heuristic, not a parse.

    First plain word of every segment is command position in bash
    (VAR=x assignment prefixes are skipped). Quoted content is blanked
    first — grep patterns and echo strings are not tools.
    """
    out: list[str] = []
    for seg in _SPLIT.split(_QUOTED.sub(" ", run)):
        seg = seg.strip()
        if not seg or seg.startswith("#"):
            continue
        cmd = next((w for w in seg.split() if _WORD.fullmatch(w) and "=" not in w), None)
        if cmd and cmd not in _BASH_BUILTINS:
            out.append(cmd)
    return list(dict.fromkeys(out))


def _tool_status(name: str) -> str:
    if "/" in name:  # sandbox.tools may name paths, not PATH entries
        return "ok" if Path(name).expanduser().exists() else "miss"
    return "ok" if shutil.which(name) else "miss"


def _ollama_tags(url: str) -> set[str] | None:
    try:
        r = httpx.get(f"{url.rstrip('/')}/api/tags", timeout=5)
        r.raise_for_status()
        return {m.get("name", "") for m in r.json().get("models", [])}
    except Exception:
        return None


def _server_row(reg: Registry, model: str) -> tuple[str, str]:
    try:
        s = reg.find(model)
    except ServerError as e:
        return "miss", str(e)
    state = s.state(reg.look(s))
    if state in ("ready", "loading"):
        return "ok", f"running at {s.base}"
    if state == "other":
        return "miss", f"another model is being served at {s.base}"
    if not s.start:
        return "miss", f"not running at {s.base}, and no 'start' command for it"
    tool = s.start.split()[0]
    return _tool_status(tool), f"started when needed: {s.start}"


def _secret_names(path: Path) -> set[str]:
    try:
        return set(tomllib.loads(path.read_text()))
    except Exception:
        return set()


def _glob_dir(g: str) -> Path:
    """Static parent dir of a glob — everything before the first wildcard part."""
    parts = Path(g).expanduser().parts
    keep = []
    for part in parts:
        if re.search(r"[*?\[\]]", part):
            break
        keep.append(part)
    return Path(*keep) if keep else Path(".")


def report(flow: Flow, cfg: Config, flows_dir: Path) -> list[Row]:
    rows: list[Row] = []

    def add_path(p: str, where: str) -> None:
        if "$" in p:
            rows.append((f"path {p}", "info", f"{where} — env-dependent, check on target"))
        else:
            st = "ok" if Path(p).expanduser().exists() else "miss"
            rows.append((f"path {p}", st, where))

    nodes = list(flow.nodes.values())
    agent_nodes = [n for n in nodes if n.kind == "agent"]

    # ---- runtimes required by node kinds ------------------------------
    if agent_nodes:
        rows.append(("opencode", _tool_status("opencode"), "agent nodes"))
        if not all(vram.served(n.model) for n in agent_nodes):
            rows.append(("ollama", _tool_status("ollama"), "agent nodes / model registry"))

    # ---- tools named in script + command bodies ------------------------
    tools: dict[str, set[str]] = {}
    for n in nodes:
        bodies = []
        if n.kind == "script" and n.run:
            bodies.append((n.run, n.id))
        if n.kind == "notify" and n.channel == "command" and n.run:
            bodies.append((n.run, f"{n.id} (notify command)"))
        for body, where in bodies:
            for t in _script_tools(body):
                tools.setdefault(t, set()).add(where)
        for t in (n.sandbox or {}).get("tools") or []:
            tools.setdefault(str(t), set()).add(f"{n.id} (sandbox.tools)")
    for c in (flow.notify.get("channels") or []):
        if c.get("type") == "command" and c.get("run"):
            for t in _script_tools(str(c["run"])):
                tools.setdefault(t, set()).add("notify channel")
    for t in sorted(tools):
        rows.append((f"tool {t}", _tool_status(t), ", ".join(sorted(tools[t]))))

    # ---- agent models + personas ----------------------------------------
    if agent_nodes:
        tags = _ollama_tags(cfg.ollama_url)
        reg = Registry(cfg.conf_dir / "config.toml", cfg.servers_from)
        for m in sorted({n.model for n in agent_nodes if n.model}):
            if vram.served(m):
                rows.append((f"model {m}", *_server_row(reg, m)))
                continue
            local = m.removeprefix("ollama/")   # opencode "provider/model" — ollama tags drop the prefix
            if local == m and "/" in m:
                rows.append((f"model {m}", "info", "external provider — not an ollama model"))
                continue
            if tags is None:
                rows.append((f"model {m}", "info", "ollama unreachable — can't verify"))
            else:
                want = local if ":" in local else f"{local}:latest"
                rows.append((f"model {m}", "ok" if want in tags else "miss",
                             "agent node" + ("" if want in tags else " — `ollama pull` needed")))
        for a in sorted({n.agent for n in agent_nodes if n.agent}):
            rows.append((f"persona '{a}'", "info",
                         "opencode persona lives in ~/.config/opencode — not part of the flow"))

    # ---- secrets (names only — values never read) ------------------------
    env_names: set[str] = set()
    for n in nodes:
        env_names.update(str(x) for x in (n.sandbox or {}).get("env") or [])
    for c in (flow.notify.get("channels") or []):
        if c.get("type") == "smtp" and c.get("password_secret"):
            env_names.add(str(c["password_secret"]))
    if env_names:
        have = _secret_names(cfg.conf_dir / "secrets.toml")
        for s in sorted(env_names):
            rows.append((f"secret {s}", "ok" if s in have else "miss",
                         "secrets.toml — never exported with the flow"))

    # ---- host paths -------------------------------------------------------
    for n in nodes:
        if n.workdir:
            add_path(n.workdir, f"{n.id}.workdir")
        for k in ("write", "read", "show"):
            for p in (n.sandbox or {}).get(k) or []:
                add_path(str(p), f"{n.id}.sandbox.{k}")

    # ---- VRAM --------------------------------------------------------------
    if agent_nodes:
        total = vram.detect_total_gb()
        if flow.vram_gb:
            if total is None:
                rows.append((f"vram_gb {flow.vram_gb}", "info",
                             "no nvidia-smi — budget can't be enforced here"))
            else:
                rows.append((f"vram_gb {flow.vram_gb}",
                             "ok" if total >= flow.vram_gb else "miss",
                             f"host has {total:.0f} GB total"))
        elif total is None:
            rows.append(("vram autodetect", "info",
                         "no nvidia-smi — VRAM gate inactive on this host"))

    # ---- triggers -----------------------------------------------------------
    for t in flow.triggers or []:
        k = t.get("kind")
        if k == "file":
            globs = t.get("globs") or t.get("paths") or ([t["glob"]] if t.get("glob") else [])
            for g in globs:
                d = _glob_dir(str(g))
                rows.append((f"watch dir {d}", "ok" if d.is_dir() else "miss",
                             f"file trigger {g}"))
        elif k == "flow" and t.get("flow"):
            rows.append((f"upstream flow {t['flow']}",
                         "ok" if find_flow(str(t["flow"]), flows_dir) else "miss",
                         "flow-event trigger — must exist in the store"))

    # ---- notify channels -----------------------------------------------------
    if any(n.kind == "notify" and n.channel == "desktop" for n in nodes) or \
       any(c.get("type") == "desktop" for c in (flow.notify.get("channels") or [])):
        rows.append(("notify-send", _tool_status("notify-send"), "desktop notify channel"))
    for n in nodes:
        if n.kind == "notify" and n.channel == "webhook":
            rows.append((f"webhook {n.url}", "info", f"{n.id} — reachability not checked"))
    for c in (flow.notify.get("channels") or []):
        if c.get("type") == "webhook" and c.get("url"):
            rows.append((f"webhook {c['url']}", "info", "notify — reachability not checked"))
        if c.get("type") == "smtp":
            rows.append((f"smtp {c.get('host', '?')} → {c.get('to', '?')}", "info",
                         "notify — credentials via password_secret"))

    return rows
