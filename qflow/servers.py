# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Model servers besides ollama: Basalt, llama.cpp, vLLM, …

A step picks one like an ollama model, `model: <runtime>/<name>`:

    model: ollama/qwen3.8:27b                     # the usual case
    model: basalt/deepseek-v4.1-flash:1.75bit      # a [[servers]] entry

Such a server holds one model from its start to its end, so an entry describes
one model and, if you like, the commands that start and stop it. Same format as
QuantSieve's config.toml, whose entries are used too:

    [[servers]]
    name  = "deepseek-v4.1-flash:1.75bit"
    url   = "http://127.0.0.1:8080"
    engine = "basalt"
    model = "DeepSeek-V4.1-…"               # its id in /v1/models, if several share the url
    start = "deepseek-fast-basalt start"     # optional; may return or stay in front
    stop  = "deepseek-fast-basalt stop"      # optional

A server that is up can be used without any entry, by the name it goes by.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
import threading
import time
import tomllib
from collections import Counter
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

import httpx

from . import runtimes

RUNTIMES = ("ollama", "basalt", "llama.cpp", "vllm", "sglang", "server")
_SPELLED = {"llamacpp": "llama.cpp", "llama-server": "llama.cpp", "llama-cpp": "llama.cpp"}
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/+-]{0,127}")
_LOCAL = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}

Say = Callable[[str], None]


class ServerError(Exception):
    """Why a step can't have its model, in words for the step's log."""


def split(model: str) -> tuple[str, str]:
    """'basalt/x' → ('basalt', 'x'). Runtime '' = none of ours: a model of
    opencode's own providers, or no model at all."""
    head, slash, tail = model.partition("/")
    return (head, tail) if slash and head in RUNTIMES else ("", model)


@dataclass(frozen=True)
class Server:
    name: str
    url: str
    engine: str = ""
    model: str = ""
    start: str = ""
    stop: str = ""
    start_timeout_s: int = 600
    num_ctx: int = 0
    api_key_env: str = ""       # a name in secrets.toml or the environment
    params: str = ""
    quant: str = ""
    size_gb: float = 0.0

    @property
    def runtime(self) -> str:
        e = _SPELLED.get(self.engine.lower(), self.engine.lower())
        return e if e in RUNTIMES and e != "ollama" else "server"

    @property
    def ref(self) -> str:
        return f"{self.runtime}/{self.name}"

    @property
    def base(self) -> str:
        return self.url.rstrip("/").removesuffix("/v1")

    @property
    def local(self) -> bool:
        """On this machine, so it wants the same GPUs."""
        return (urlsplit(self.url).hostname or "") in _LOCAL

    def state(self, seen: dict) -> str:
        """down | loading | ready | other (somebody else has the address)"""
        if seen["state"] != "ready" or not self.model or self.model in seen["ids"]:
            return seen["state"]
        return "other"


_KINDS = {f.name: {"int": int, "float": (int, float)}.get(f.type, str) for f in fields(Server)}


def parse(raw: Any, where: str) -> tuple[list[Server], list[str]]:
    """[[servers]] tables → (entries, complaints). Unknown keys are fine:
    QuantSieve has some that mean nothing here."""
    out: list[Server] = []
    bad: list[str] = []
    for i, r in enumerate(raw if isinstance(raw, list) else [], 1):
        vals = {k: v for k, v in r.items() if k in _KINDS} if isinstance(r, dict) else {}
        at = f"{where}: server {vals.get('name') or f'no. {i}'}"
        if wrong := [k for k, v in vals.items() if not isinstance(v, _KINDS[k]) or isinstance(v, bool)]:
            bad.append(f"{at}: {', '.join(wrong)} has the wrong type")
        elif not _NAME.fullmatch(vals.get("name", "")):
            bad.append(f"{at}: needs a name of letters, digits and . _ : / + -")
        elif not re.match(r"https?://[^/]+", vals.get("url", "")):
            bad.append(f"{at}: needs a url like http://127.0.0.1:8080")
        elif vals["name"] not in {s.name for s in out}:
            out.append(Server(**vals))
    return out, bad


class Registry:
    """The configured servers, read again whenever a file changes."""

    def __init__(self, *files: Path | None, secrets: Callable[[], dict[str, str]] = dict):
        self._files = [f for f in files if f]
        self._secrets = secrets
        self._stamp: Any = None
        self._all: list[Server] = []
        self.problems: list[str] = []

    def all(self) -> list[Server]:
        stamp = [f.stat().st_mtime_ns if f.is_file() else 0 for f in self._files]
        if stamp != self._stamp:
            found: dict[str, Server] = {}
            self.problems = []
            for f in self._files:
                try:
                    raw = tomllib.loads(f.read_text()).get("servers")
                except FileNotFoundError:
                    continue
                except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
                    self.problems.append(f"{f}: {e}")
                    continue
                entries, bad = parse(raw, str(f))
                self.problems += bad
                for s in entries:           # the first file wins
                    found.setdefault(s.name, s)
            self._all, self._stamp = list(found.values()), stamp
        return self._all

    def key(self, s: Server) -> str:
        n = s.api_key_env
        return (self._secrets().get(n) or os.environ.get(n, "")) if n else ""

    def look(self, s: Server) -> dict:
        return runtimes.look(s.base, self.key(s))

    def find(self, model: str) -> Server | None:
        """The server behind a step's `model`. None: ollama or opencode's own."""
        runtime, name = split(model)
        if runtime in ("", "ollama"):
            return None
        for s in self.all():
            if s.name == name:
                return s
        for r in runtimes.servers(memory={}):
            if name in (r["name"], r["id"]):
                return Server(name=name, url=r["url"], engine=r["runtime"], model=r["id"])
        raise ServerError(f"no {runtime} model '{name}' — it isn't running, and no [[servers]] "
                          "entry in config.toml says how to start it")

    def named(self, row: dict) -> str:
        """A running server's name in the config, else the one it gives itself."""
        port = urlsplit(row["url"]).port
        return next((s.name for s in self.all() if s.local and urlsplit(s.url).port == port
                     and (not s.model or s.model == row["id"])), row["name"])

    def rows(self) -> list[dict]:
        """Every server for the model lists: configured ones, then others that run."""
        seen = {}
        for s in self.all():
            if s.base not in seen:
                seen[s.base] = self.look(s)
        out = [{"name": s.name, "ref": s.ref, "runtime": s.runtime, "state": s.state(seen[s.base]),
                "can_start": bool(s.start), "size_gb": s.size_gb or None, "footprint_gb": None,
                "family": "", "parameter_size": s.params, "quant": s.quant} for s in self.all()]
        known = {s.name for s in self.all()}
        for r in runtimes.servers(memory={}):
            if r["id"] and self.named(r) not in known:
                out.append({"name": r["name"], "ref": f"{r['runtime']}/{r['name']}",
                            "runtime": r["runtime"], "state": r["state"], "can_start": False,
                            "size_gb": None, "footprint_gb": None, "family": "",
                            "parameter_size": "", "quant": ""})
        return out

    def loaded(self, ollama_url: str) -> list[dict]:
        """What is in memory, under the names used in flows."""
        rows = runtimes.loaded(ollama_url)
        for r in rows:
            if r["runtime"] != "ollama":
                r["name"] = self.named(r)
        # vLLM and friends can't be told from their process; ask their address
        there = {urlsplit(r["url"]).port for r in rows if r.get("url")}
        for s in self.all():
            port = urlsplit(s.url).port
            if s.local and port not in there and s.state(seen := self.look(s)) in ("ready", "loading"):
                there.add(port)
                rows.append({"runtime": s.runtime, "name": s.name if seen["ids"] else s.runtime,
                             "state": seen["state"], "url": s.base, "vram_gb": 0, "ram_gb": 0})
        return rows


def opencode(s: Server, model_id: str, ctx: int) -> dict[str, str]:
    """Environment that makes `--model <s.ref>` work in opencode: a provider for
    this one server, on top of the user's own opencode.json."""
    entry: dict[str, Any] = {"name": s.name, "id": model_id or s.model or s.name}
    if ctx >= 32768:
        # opencode shortens a long session before it hits this window; its own
        # instructions take 11k tokens, so a smaller one is better left unsaid
        entry["limit"] = {"context": ctx, "output": min(65536, ctx // 4)}
    key = f"{{env:{s.api_key_env}}}" if s.api_key_env else "local"
    return {"OPENCODE_CONFIG_CONTENT": json.dumps({"provider": {s.runtime: {
        "npm": "@ai-sdk/openai-compatible", "name": s.runtime,
        "options": {"baseURL": f"{s.base}/v1", "apiKey": key},
        "models": {s.name: entry}}}})}


# ---------------------------------------------------------------- the GPUs

def _end(pid: int, birth: str) -> None:
    """End a server that stayed in the foreground, with its children."""
    for sig, patience in ((signal.SIGTERM, 20), (signal.SIGKILL, 5)):
        if not birth or runtimes.born(pid) != birth:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, sig)
        end = time.monotonic() + patience
        while runtimes.born(pid) == birth and time.monotonic() < end:
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)      # our child is a zombie until reaped
            time.sleep(0.1)


def _run_stop(command: str) -> None:
    if command:
        subprocess.run(shlex.split(command), stdin=subprocess.DEVNULL, capture_output=True,
                       timeout=150, cwd=Path.home())


def sweep(mark: Path) -> str:
    """Stop a server whose run died with its daemon. → its name"""
    try:
        m = json.loads(mark.read_text())
        if runtimes.born(m["owner"][0]) == m["owner"][1]:
            return ""                            # that run is still going on
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            _run_stop(m["stop"])
        _end(*m["server"])
        mark.unlink(missing_ok=True)
        return m["name"]
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return ""


class Lane:
    """Who has the GPUs during one run.

    ollama and the servers want the same video memory and don't know about each
    other. A server is started when the first step needs it and stopped as soon
    as no later step does; ollama's models are unloaded before. Steps on
    parallel branches take turns when they need different ones. A server that
    was already up is used and left alone.
    """

    def __init__(self, registry: Registry, models: list[str], ollama_url: str = "",
                 log_dir: Path | None = None, mark: Path | None = None,
                 aborted: Callable[[], bool] = lambda: False):
        self.reg, self.ollama_url, self.aborted = registry, ollama_url, aborted
        self.log_dir, self.mark = log_dir, mark
        self._left = Counter(models)             # steps still to come, per model
        self._users: Counter[str] = Counter()    # steps running now, per model
        self._up: Server | None = None           # what this run started
        self._proc: subprocess.Popen | None = None
        self._born = ""
        self._switching = False
        self._cv = threading.Condition()

    # ---- one step

    @contextlib.contextmanager
    def use(self, model: str, say: Say = lambda _: None) -> Iterator[tuple[Server, dict] | None]:
        """Have `model` ready while the block runs. Yields the server and the
        environment opencode needs, or None for ollama."""
        want = self.reg.find(model)
        if want is None and split(model)[0] == "" and model:
            yield None                           # opencode's own provider: not ours to manage
            return
        me = model if want else "ollama"
        self._enter(me, want, say)
        try:
            yield self._ready(want) if want else None
        finally:
            with self._cv:
                self._users[me] -= 1
                self._left[model] -= 1
                over = (self._up is not None and self._up == want and self._left[model] <= 0
                        and not self._users[me] and not self._switching)
                self._switching = self._switching or over
                self._cv.notify_all()
            if over:
                self._switched(lambda: self._stop(say))

    def _enter(self, me: str, want: Server | None, say: Say) -> None:
        def alone() -> bool:                     # no other step on something that must go first
            others = [m for m, n in self._users.items() if n > 0 and m != me]
            exclusive = want is not None and want.local and (
                self._up == want or want.state(self.reg.look(want)) in ("down", "other"))
            ours = self._up is not None and self._up != want
            return not others or not (exclusive or ours)

        told = False
        with self._cv:
            while self._switching or not alone():
                if self.aborted():
                    raise ServerError("aborted")
                if not told and not self._switching:
                    told = True
                    say("waiting: another branch is using the GPUs with a different model")
                self._cv.wait(0.5)
            self._users[me] += 1
            self._switching = True

        def switch() -> None:
            if self._up and self._up != want and (want is None or want.local):
                self._stop(say)
            if want:
                self._ensure(want, say)
        try:
            self._switched(switch)
        except BaseException:
            with self._cv:
                self._users[me] -= 1
                self._cv.notify_all()
            raise

    def _switched(self, do: Callable[[], None]) -> None:
        try:
            do()
        finally:
            with self._cv:
                self._switching = False
                self._cv.notify_all()

    def _ready(self, s: Server) -> tuple[Server, dict]:
        rows = self.reg.look(s)["rows"]
        row = next((r for r in rows if r.get("id") == s.model), rows[0] if rows else {})
        key = self.reg.key(s)
        ctx = runtimes.context(s.base, row, key) or s.num_ctx
        env = opencode(s, str(row.get("id") or ""), ctx)
        return s, env | ({s.api_key_env: key} if key else {})

    # ---- starting and stopping

    def _ensure(self, s: Server, say: Say) -> None:
        state = s.state(seen := self.reg.look(s))
        if state == "other":
            raise self._taken(s, seen)
        if state == "down" and s.local and runtimes.coming_up(s.base):
            state = "loading"           # somebody just started it: theirs to stop, not ours
        if state == "down":
            if not s.start:
                raise ServerError(f"{s.name} isn't running at {s.base}, and its [[servers]] entry "
                                  "has no 'start' command")
            if s.local:
                self._make_room(say)
            self._start(s, say)
        elif state == "loading":
            say(f"{s.name} is still loading…")
            self._wait(s, None)

    def _taken(self, s: Server, seen: dict) -> ServerError:
        return ServerError(f"{s.base} is serving {', '.join(seen['ids'])}, which this run didn't "
                           f"start. Stop that one first, then {s.name} can have the address")

    def _make_room(self, say: Say) -> None:
        """ollama keeps a model for minutes after its last answer."""
        names = [m.get("name", "") for m in
                 ((runtimes.get(f"{self.ollama_url}/api/ps")[1] or {}).get("models") or [])] \
            if self.ollama_url else []
        for n in names:
            say(f"unloading {n} from ollama to make room")
            with contextlib.suppress(httpx.HTTPError):     # it finishes a running answer first
                httpx.post(f"{self.ollama_url}/api/generate", timeout=60,
                           json={"model": n, "keep_alive": 0})
        end = time.monotonic() + 45                        # memory comes back a moment later
        while names and time.monotonic() < end and not self.aborted():
            if not (runtimes.get(f"{self.ollama_url}/api/ps")[1] or {}).get("models"):
                break
            time.sleep(0.5)
        for pid, gb in runtimes.gpu_memory().items():
            if gb >= 1:
                who = os.path.basename((runtimes.cmdline(pid) or ["?"])[0])
                say(f"note: {who} (pid {pid}) keeps {gb:.1f} GiB of video memory")

    def _start(self, s: Server, say: Say) -> None:
        say(f"starting {s.name}: {s.start}")
        log = (self.log_dir / f"server-{re.sub(r'[^A-Za-z0-9_-]+', '-', s.name)}.log"
               if self.log_dir else Path(os.devnull))
        t0 = time.monotonic()
        with open(log, "ab") as out:
            try:
                proc = subprocess.Popen(shlex.split(s.start), stdin=subprocess.DEVNULL, stdout=out,
                                        stderr=subprocess.STDOUT, start_new_session=True,
                                        cwd=Path.home())
            except (OSError, ValueError) as e:
                raise ServerError(f"can't start {s.name}: {e}") from None
        self._up, self._proc, self._born = s, proc, runtimes.born(proc.pid)
        if self.mark:
            with contextlib.suppress(OSError):
                self.mark.write_text(json.dumps({
                    "name": s.name, "stop": s.stop, "server": [proc.pid, self._born],
                    "owner": [os.getpid(), runtimes.born(os.getpid())]}))
        try:
            self._wait(s, proc)
        except ServerError as e:
            self._stop(say)
            tail = [x.strip() for x in log.read_text(errors="replace").splitlines()
                    if x.strip()][-3:] if log.is_file() else []
            raise ServerError(" · ".join([str(e), *tail])[:600]) from None
        say(f"{s.name} is ready after {time.monotonic() - t0:.0f} s")

    def _wait(self, s: Server, proc: subprocess.Popen | None) -> None:
        end = time.monotonic() + s.start_timeout_s
        while (state := s.state(seen := self.reg.look(s))) != "ready":
            if self.aborted():
                raise ServerError("aborted")
            if proc is not None and proc.poll():           # 0: it left the server running
                raise ServerError(f"{s.name} did not start (exit {proc.returncode})")
            if proc is None and state == "other":
                raise self._taken(s, seen)
            if proc is None and state == "down" and not (s.local and runtimes.coming_up(s.base)):
                raise ServerError(f"{s.name} went away while loading")
            if time.monotonic() > end:
                raise ServerError(f"{s.name} was not ready after {s.start_timeout_s} s")
            time.sleep(0.5)

    def _stop(self, say: Say) -> None:
        s, proc, self._up, self._proc = self._up, self._proc, None, None
        if s is None:
            return
        say(f"stopping {s.name}")
        try:
            _run_stop(s.stop)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            say(f"stopping {s.name} failed: {e}")
        if proc is not None:
            _end(proc.pid, self._born)
            proc.poll()
        if self.mark:
            self.mark.unlink(missing_ok=True)

    def close(self, say: Say = lambda _: None) -> None:
        """The run is over: leave the GPUs as they were found."""
        self._stop(say)
