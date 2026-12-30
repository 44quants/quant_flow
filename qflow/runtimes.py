# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What is in memory right now, whichever program holds it.

ollama tells through its API. Basalt and llama.cpp servers are found in /proc
and asked over HTTP; both speak llama-server's dialect. Observation only, a
port of QuantFit's `qfit/runtimes/`: when a runtime changes, look there first.
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

PROC = Path("/proc")
GIB = 1024 ** 3
_http = httpx.Client(timeout=httpx.Timeout(1.0, connect=0.35), follow_redirects=False)


# ---------------------------------------------------------------- processes

def cmdline(pid: int) -> list[str]:
    try:
        raw = (PROC / str(pid) / "cmdline").read_bytes()
    except OSError:
        return []
    return [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]


def _stat(pid: int) -> list[str]:
    """Fields of /proc/pid/stat from `state` on; comm may hold spaces."""
    try:
        return (PROC / str(pid) / "stat").read_text().rpartition(")")[2].split()
    except OSError:
        return []


def born(pid: int) -> str:
    """Start time: tells a process from a later one with the same pid."""
    f = _stat(pid)
    return f[19] if len(f) > 19 else ""


def _processes() -> list[dict]:
    out = []
    for ent in PROC.iterdir() if PROC.is_dir() else ():
        if not ent.name.isdigit() or not (args := cmdline(int(ent.name))):
            continue
        try:
            comm = (ent / "comm").read_text().strip()
        except OSError:
            continue
        f = _stat(int(ent.name))
        out.append({"pid": int(ent.name), "comm": comm, "args": args,
                    "ppid": int(f[1]) if len(f) > 1 else 0})
    return out


def arg(args: list[str], *names: str, default: str = "") -> str:
    """Value of an option, as '--opt value' or '--opt=value'."""
    for i, a in enumerate(args):
        for n in names:
            if a == n and i + 1 < len(args):
                return args[i + 1]
            if a.startswith(n + "="):
                return a.split("=", 1)[1]
    return default


def gpu_memory() -> dict[int, float]:
    """pid → GiB of video memory, all cards together."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,used_memory",
                              "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    got: dict[int, float] = {}
    for pid, mib in re.findall(r"^\s*(\d+)\s*,\s*([\d.]+)", out.stdout, re.M):
        got[int(pid)] = got.get(int(pid), 0.0) + float(mib) / 1024
    return got


def _ram_gb(pid: int) -> float:
    try:
        m = re.search(r"^VmRSS:\s+(\d+)", (PROC / str(pid) / "status").read_text(), re.M)
    except OSError:
        return 0.0
    return int(m[1]) / 2**20 if m else 0.0


# ---------------------------------------------------------------- speed

def _int(x: Any) -> int:
    try:
        return int(x)
    except (TypeError, ValueError):
        return 0


class SpeedMeter:
    """llama-server counts tokens but reports no speed: that is the difference
    between two looks. Older ones than WINDOW_S say nothing about now."""

    WINDOW_S, MIN_SPAN_S = 8.0, 0.4

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._seen: dict[tuple, deque] = {}
        self._lock = threading.Lock()

    def read(self, server: Any, slots: Any) -> dict:
        """{} when idle, else {phase, ctx_used} and, from the second look on, tok_s."""
        now, rows = self._clock(), []
        with self._lock:
            for s in slots if isinstance(slots, list) else []:
                if not isinstance(s, dict) or not s.get("is_processing"):
                    continue
                nxt = s.get("next_token")
                nxt = nxt[0] if isinstance(nxt, list) and nxt else nxt
                wrote = _int(nxt.get("n_decoded")) if isinstance(nxt, dict) else 0
                count = wrote or _int(s.get("n_prompt_tokens_processed"))
                looks = self._seen.setdefault(
                    (server, s.get("id"), s.get("id_task"), bool(wrote)), deque(maxlen=32))
                if looks and count < looks[-1][1]:
                    looks.clear()
                looks.append((now, count))
                while now - looks[0][0] > self.WINDOW_S:
                    looks.popleft()
                span = now - looks[0][0]
                speed = (count - looks[0][1]) / span if span >= self.MIN_SPAN_S else None
                if s.get("tok_s") is not None:          # Basalt knows it itself
                    speed = float(s["tok_s"] or 0)
                rows.append((bool(wrote), speed, _int(s.get("ctx_used") or s.get("n_prompt_tokens")),
                             str(s.get("request_state") or "")))
            for k in [k for k, v in self._seen.items() if now - v[-1][0] > self.WINDOW_S]:
                del self._seen[k]
        if not rows:
            return {}
        writing = any(r[0] for r in rows)
        speeds = [r[1] for r in rows if r[0] == writing and r[1] is not None]
        phase = next((r[3] for r in rows if r[3]), "") or ("writing" if writing else "reading")
        return {"phase": phase, "ctx_used": max(r[2] for r in rows),
                **({"tok_s": round(sum(speeds), 1)} if speeds else {})}


_speed = SpeedMeter()


# ---------------------------------------------------------------- HTTP

def get(url: str, key: str = "", client: httpx.Client = _http) -> tuple[int, Any]:
    """(status, JSON). 0: nobody is there. 503: there, but not ready."""
    try:
        r = client.get(url, headers={"Authorization": f"Bearer {key}"} if key else None)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return 0, None
    except httpx.HTTPError:
        return 503, None
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, None


def look(url: str, key: str = "") -> dict[str, Any]:
    """{state: down|loading|ready, ids: [models it serves], rows: raw}"""
    code, health = get(f"{url}/health", key)
    if code == 0:
        return {"state": "down", "ids": [], "rows": []}
    if code == 503 or (isinstance(health, dict) and health.get("loaded") is False):
        # Basalt's front end can sit there with nothing in memory
        empty = isinstance(health, dict) and health.get("loading") is False
        return {"state": "loading", "ids": [], "rows": [], "empty": empty}
    data = get(f"{url}/v1/models", key)[1]
    rows = data.get("data") if isinstance(data, dict) else None
    rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    return {"state": "ready" if rows else "loading", "ids": [str(r.get("id")) for r in rows],
            "rows": rows}


def context(url: str, row: dict, key: str = "") -> int:
    """How many tokens fit, by whatever name this server gives it."""
    props = get(f"{url}/props", key)[1]
    props = props if isinstance(props, dict) else {}
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    gen = props.get("default_generation_settings")
    return _int((gen or {}).get("n_ctx") if isinstance(gen, dict) else 0) or _int(
        row.get("context_length") or meta.get("n_ctx") or row.get("max_model_len"))


# ---------------------------------------------------------------- runtimes

def _address(args: list[str]) -> str:
    host = arg(args, "--host", default="127.0.0.1").strip("[]")
    host = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
    prefix = arg(args, "--api-prefix").strip("/")
    return (f"http://{f'[{host}]' if ':' in host else host}:{arg(args, '--port', default='8080')}"
            + (f"/{prefix}" if prefix else ""))


def _is(p: dict, program: str) -> bool:
    return program in (p["comm"], os.path.basename(p["args"][0]))


def _short(name: str) -> str:
    """A path is no name: /m/Qwen-Q4.gguf → Qwen-Q4"""
    return re.sub(r"\.(gguf|basalt)$", "", name.rsplit("/", 1)[-1])


def _found(procs: list[dict]) -> list[dict]:
    """Server processes that aren't ollama's: {runtime, pid, args}."""
    by_pid = {p["pid"]: p for p in procs}

    def ollamas(p: dict | None) -> bool:
        for _ in range(32):
            if p is None:
                return False
            if p["comm"] == "ollama":
                return True
            p = by_pid.get(p["ppid"])
        return False

    # Basalt: a Python front end has the address, its child the memory
    fronts = {p["pid"]: p["args"][p["args"].index("serve.server"):] for p in procs
              if "serve.server" in p["args"] and arg(p["args"], "--engine-bin")}
    out = []
    for p in procs:
        if _is(p, "basalt") and "--serve" in p["args"]:
            out.append({"runtime": "basalt", "pid": p["pid"],
                        "args": fronts.pop(p["ppid"], p["args"])})
        elif _is(p, "llama-server") and not ollamas(p) \
                and "/ollama/" not in p["args"][0]:       # reparented while it ends
            out.append({"runtime": "llama.cpp", "pid": p["pid"], "args": p["args"]})
    return out + [{"runtime": "basalt", "pid": pid, "args": a} for pid, a in fronts.items()]


def servers(memory: dict[int, float] | None = None, procs: list[dict] | None = None) -> list[dict]:
    """Basalt and llama.cpp servers on this machine, up or loading."""
    found = _found(_processes() if procs is None else procs)
    memory = (gpu_memory() if found else {}) if memory is None else memory
    out = []
    for f in found:
        url, key = _address(f["args"]), arg(f["args"], "--api-key")
        seen = look(url, key)
        asked = arg(f["args"], "--alias", "-a").split(",")[0] or arg(f["args"], "--model", "-m") \
            or arg(f["args"], "--hf-repo", "-hf", "-hfr") or f"pid {f['pid']}"
        now = _speed.read(f["pid"], get(f"{url}/slots", key)[1]) if seen["state"] == "ready" else {}
        out.append({"runtime": f["runtime"], "name": _short((seen["ids"] or [asked])[0]),
                    "id": (seen["ids"] or [""])[0], "url": url, "pid": f["pid"],
                    "state": "empty" if seen.get("empty") else seen["state"],
                    "vram_gb": round(memory.get(f["pid"], 0.0), 1),
                    "ram_gb": round(_ram_gb(f["pid"]), 1), **now})
    return out


def coming_up(url: str) -> bool:
    """Is there a server process for this local address? One that loads a big
    model may not answer for minutes."""
    port = urlsplit(url).port
    return any(urlsplit(_address(f["args"])).port == port for f in _found(_processes()))


_blobs: dict[str, str] = {}     # manifest digest → file name of the weights


def _blob(url: str, m: dict) -> str:
    digest = m.get("digest", "")
    if digest not in _blobs:
        try:
            r = _http.post(f"{url}/api/show", json={"model": m["name"]})
            hit = re.search(r"^FROM .*?(sha256-[0-9a-f]+)", r.json().get("modelfile", ""), re.M)
        except (httpx.HTTPError, ValueError, KeyError, AttributeError):
            return ""
        _blobs[digest] = hit[1] if hit else ""
    return _blobs[digest]


def ollama(url: str, memory: dict[int, float] | None = None,
           procs: list[dict] | None = None) -> list[dict]:
    """Models ollama holds, with what its runners say about the moment."""
    data = get(f"{url}/api/ps")[1]
    rows = data.get("models") if isinstance(data, dict) else None
    if not rows:
        return []
    procs = _processes() if procs is None else procs
    memory = gpu_memory() if memory is None else memory
    runners = {os.path.basename(arg(p["args"], "--model")): p for p in procs
               if _is(p, "llama-server") and arg(p["args"], "--model")
               and "/ollama/" in p["args"][0]}
    out = []
    for m in rows:
        p = runners.get(_blob(url, m)) or (
            next(iter(runners.values())) if len(runners) == len(rows) == 1 else None)
        size, vram = m.get("size") or 0, m.get("size_vram") or 0
        port = arg(p["args"], "--port") if p else ""
        now = _speed.read(p["pid"], get(f"http://127.0.0.1:{port}/slots")[1]) if port else {}
        out.append({"runtime": "ollama", "name": m.get("name", ""), "state": "ready",
                    # ps leaves out buffers and drafts; the process says it all
                    "vram_gb": round((p and memory.get(p["pid"])) or vram / GIB, 1),
                    "ram_gb": round(max(0, size - vram) / GIB, 1),
                    "pid": p["pid"] if p else None, **now})
    return out


def loaded(ollama_url: str) -> list[dict]:
    """Everything in memory, whoever holds it."""
    procs = _processes()
    mine = [p for p in procs if _is(p, "llama-server") or _is(p, "basalt")]
    memory = gpu_memory() if mine else {}
    return ollama(ollama_url, memory, procs) + servers(memory, procs)
