#!/usr/bin/env python3
# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Model servers besides ollama, live speed, and what a run costs.

A pretend llama-server is started for real, as a process of that name; no
model, GPU, ollama or opencode needed. The real ollama is never asked anything:
its address is a dead one and its command is a stand-in, because these tests may
run while it is busy with somebody's work.

Run: uv run python -m unittest -v tests/test_servers.py
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from qflow import energy, runtimes, server, servers, spec  # noqa: E402
from qflow.config import Config, ensure_token  # noqa: E402
from qflow.db import DB  # noqa: E402
from qflow.engine import executor, export, vram  # noqa: E402
from qflow.servers import Lane, Registry, ServerError  # noqa: E402

NO_OLLAMA = "http://127.0.0.1:9"

FAKE = f'''#!{sys.executable}
import json, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
arg = lambda n: sys.argv[sys.argv.index(n) + 1]
name, n = arg("--alias"), [0]
time.sleep(float(arg("--slow")) if "--slow" in sys.argv else 0)      # not even listening yet
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        n[0] += 1
        body = {{"/health": {{"status": "ok"}}, "/v1/models": {{"data": [{{"id": name}}]}},
                "/props": {{"default_generation_settings": {{"n_ctx": 65536}}}},
                "/slots": [{{"id": 0, "id_task": 1, "is_processing": True, "n_prompt_tokens": 500,
                            "next_token": [{{"n_decoded": n[0]}}]}}]}}.get(self.path)
        out = json.dumps(body).encode()
        self.send_response(200 if body else 404); self.send_header("content-length", str(len(out)))
        self.end_headers(); self.wfile.write(out)
HTTPServer(("127.0.0.1", int(arg("--port"))), H).serve_forever()
'''


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Base(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.bin = self.script("llama-server", FAKE)
        self.script("ollama", f'''#!/bin/bash
echo "$*" >> {self.tmp}/ollama-calls
[ "$1" != ps ] || printf 'NAME ID\\npretend:1b abc\\n'
''')
        self.conf = self.tmp / "conf" / "config.toml"
        self.conf.parent.mkdir()
        self.port = free_port()
        self.addCleanup(self.reap)
        self.url = f"http://127.0.0.1:{self.port}"
        # the cards of the machine the tests run on are none of our business
        self.patch(mock.patch("qflow.runtimes.gpu_memory", return_value={}))
        self.patch(mock.patch.dict(os.environ, PATH=f"{self.tmp / 'bin'}:{os.environ['PATH']}"))

    def reap(self) -> None:
        """No pretend server outlives its test, whatever went wrong."""
        for p in runtimes._processes():
            if str(self.bin) in p["args"]:
                os.kill(p["pid"], signal.SIGKILL)

    def patch(self, p) -> None:
        p.start()
        self.addCleanup(p.stop)

    def script(self, name: str, text: str) -> Path:
        f = self.tmp / "bin" / name
        f.parent.mkdir(exist_ok=True)
        f.write_text(text)
        f.chmod(0o755)
        return f

    def cmd(self, alias: str) -> str:
        return f"{self.bin} --port {self.port} --alias {alias}"

    def entry(self, name: str, **kw) -> str:
        d = {"name": name, "url": self.url, "engine": "llama.cpp", "model": name,
             "start": self.cmd(name), "start_timeout_s": 20, **kw}
        return "[[servers]]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in d.items() if v != "")

    def registry(self, *entries: str) -> Registry:
        self.conf.write_text("\n".join(entries))
        return Registry(self.conf)

    def by_hand(self, alias: str) -> subprocess.Popen:
        p = subprocess.Popen(self.cmd(alias).split())
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.until(lambda: self.serving() == [alias])
        return p

    def until(self, ok, s: float = 10) -> None:
        end = time.monotonic() + s
        while not ok():
            self.assertLess(time.monotonic(), end, "waited too long")
            time.sleep(0.05)

    def serving(self) -> list[str]:
        return runtimes.look(self.url)["ids"]


class Entries(Base):
    def test_names_and_runtimes(self):
        self.assertEqual(servers.split("basalt/ds:1.75bit"), ("basalt", "ds:1.75bit"))
        self.assertEqual(servers.split("ollama/a/b:c"), ("ollama", "a/b:c"))
        for other in ("SpeakLeash/bielik:Q4", "deepseek-local/x", "qwen:4b", ""):
            self.assertEqual(servers.split(other), ("", other))

    def test_first_file_wins_and_mistakes_are_named(self):
        other = self.tmp / "sieve.toml"
        other.write_text(self.entry("a", engine="basalt", family="x", files=["/m"])
                         + self.entry("b", engine="basalt"))
        self.conf.write_text(self.entry("a") + '[[servers]]\nname = "bad"\nurl = "nope"\n')
        r = Registry(self.conf, other)
        self.assertEqual([s.ref for s in r.all()], ["llama.cpp/a", "basalt/b"])
        self.assertEqual(len(r.problems), 1)
        self.assertIn("server bad: needs a url", r.problems[0])
        self.conf.write_text("")
        os.utime(self.conf, ns=(1, 1))
        self.assertEqual([s.ref for s in r.all()], ["basalt/a", "basalt/b"])    # read again

    def test_opencode_gets_a_provider_without_the_key_in_it(self):
        s = servers.Server("m:q4", "http://127.0.0.1:1/v1", engine="basalt", api_key_env="KEY")
        conf = servers.opencode(s, "the-id", 65536)["OPENCODE_CONFIG_CONTENT"]
        p = json.loads(conf)["provider"]["basalt"]
        self.assertEqual(p["options"], {"baseURL": "http://127.0.0.1:1/v1", "apiKey": "{env:KEY}"})
        self.assertEqual(p["models"]["m:q4"]["id"], "the-id")
        self.assertEqual(p["models"]["m:q4"]["limit"]["context"], 65536)


class Watching(Base):
    def test_a_running_server_is_found_with_its_speed(self):
        self.by_hand("tiny")

        def seen() -> dict:
            return next(r for r in runtimes.servers() if r["url"] == self.url)
        r = seen()
        self.assertEqual((r["runtime"], r["name"], r["state"], r["phase"]),
                         ("llama.cpp", "tiny", "ready", "writing"))
        time.sleep(0.5)
        self.assertGreater(seen()["tok_s"], 0)
        # usable as it is, and under its configured name once it has one
        self.assertEqual(Registry().find("llama.cpp/tiny").base, self.url)
        named = self.registry(self.entry("my-name", model="tiny"))
        self.assertIn("my-name", [r["name"] for r in named.loaded(NO_OLLAMA)])
        self.assertEqual([r["state"] for r in named.rows() if r["name"] == "my-name"], ["ready"])
        self.assertNotIn("tiny", [r["name"] for r in named.rows()])

    def test_basalt_pairs_address_and_memory_and_ollamas_runner_is_not_ours(self):
        procs = [
            {"pid": 10, "ppid": 1, "comm": "python", "args": [
                "python", "-m", "serve.server", "--engine-bin", "/b/basalt", "--model",
                "/m/DS-1.75bpw.basalt", "--port", "8085"]},
            {"pid": 11, "ppid": 10, "comm": "basalt", "args": ["/b/basalt", "--serve"]},
            {"pid": 20, "ppid": 1, "comm": "ollama", "args": ["/usr/bin/ollama", "serve"]},
            {"pid": 21, "ppid": 20, "comm": "llama-server", "args": [
                "/usr/lib/ollama/llama-server", "--port", "33213"]}]
        slots = [{"id": 0, "is_processing": True, "tok_s": 33.9, "ctx_used": 554,
                  "request_state": "thinking"}]
        with mock.patch.object(runtimes, "look", return_value={
                "state": "ready", "ids": ["DS-1.75bpw"], "rows": []}) as look, \
             mock.patch.object(runtimes, "get", return_value=(200, slots)):
            rows = runtimes.servers({11: 44.0}, procs)
        look.assert_called_once_with("http://127.0.0.1:8085", "")
        self.assertEqual([(r["runtime"], r["name"], r["pid"], r["vram_gb"], r["tok_s"], r["phase"])
                          for r in rows], [("basalt", "DS-1.75bpw", 11, 44.0, 33.9, "thinking")])

    def test_speed_needs_two_fresh_looks_at_the_same_answer(self):
        now = [0.0]
        m = runtimes.SpeedMeter(clock=lambda: now[0])

        def look(at, task, wrote, read=58258):
            now[0] = at
            return m.read(1, [{"id": 0, "id_task": task, "is_processing": True, "n_prompt_tokens": 9,
                               "n_prompt_tokens_processed": read, "next_token": [{"n_decoded": wrote}]}])
        self.assertNotIn("tok_s", look(0, 7, 4495))
        self.assertEqual(look(2, 7, 4629)["tok_s"], 67.0)
        self.assertNotIn("tok_s", look(60, 7, 9000))            # a minute ago isn't now
        self.assertEqual(look(61, 8, 0, read=512)["phase"], "reading")
        self.assertEqual(look(62, 8, 0, read=1155)["tok_s"], 643.0)
        self.assertEqual(m.read(1, [{"id": 0, "is_processing": False}]), {})
        self.assertEqual(m.read(1, None), {})


class Lanes(Base):
    def lane(self, reg: Registry, *models: str) -> tuple[Lane, list[str]]:
        lane = Lane(reg, list(models), log_dir=self.tmp, mark=self.tmp / "mark.json")
        self.addCleanup(lane.close)
        return lane, []

    def test_started_when_needed_kept_between_steps_stopped_after_the_last(self):
        lane, said = self.lane(self.registry(self.entry("a")), "llama.cpp/a", "llama.cpp/a")
        with lane.use("llama.cpp/a", said.append) as (s, env):
            self.assertEqual((s.name, self.serving()), ("a", ["a"]))
            self.assertIn("65536", env["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(self.serving(), ["a"])                 # one more step wants it
        self.assertTrue((self.tmp / "mark.json").exists())
        with lane.use("llama.cpp/a", said.append):
            pass
        self.assertEqual(self.serving(), [])
        self.assertFalse((self.tmp / "mark.json").exists())
        self.assertEqual(sum(x.startswith("starting") for x in said), 1)

    def test_one_that_was_up_is_left_alone(self):
        p = self.by_hand("a")
        lane, said = self.lane(self.registry(self.entry("a"), self.entry("b")),
                               "llama.cpp/a", "llama.cpp/b")
        with lane.use("llama.cpp/a", said.append):
            pass
        with self.assertRaisesRegex(ServerError, "is serving a, which this run didn't start"):
            with lane.use("llama.cpp/b", said.append):
                pass
        lane.close()
        self.assertIsNone(p.poll())
        self.assertEqual(said, [])

    def test_one_somebody_just_started_is_waited_for_and_left_alone(self):
        # its own start command would say "already running" and look like a success
        p = subprocess.Popen([*self.cmd("a").split(), "--slow", "2"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.until(lambda: runtimes.coming_up(self.url))
        reg = self.registry(self.entry("a", start="true", stop=f"touch {self.tmp}/stopped"),
                            self.entry("b", start="true", stop=f"touch {self.tmp}/stopped"))
        lane, said = self.lane(reg, "llama.cpp/a", "llama.cpp/b")
        self.assertEqual(runtimes.look(self.url)["state"], "down")
        with self.assertRaisesRegex(ServerError, "is serving a, which this run didn't start"):
            with lane.use("llama.cpp/b", said.append):
                pass
        with lane.use("llama.cpp/a", said.append) as (s, _):
            self.assertEqual(s.name, "a")
        lane.close()
        self.assertIsNone(p.poll())
        self.assertFalse((self.tmp / "stopped").exists())

    def test_swaps_servers_and_makes_way_for_ollama(self):
        lane, said = self.lane(self.registry(self.entry("a"), self.entry("b")),
                               *["llama.cpp/a", "llama.cpp/b", "ollama/x"] * 2)
        with lane.use("llama.cpp/a", said.append):
            pass
        with lane.use("llama.cpp/b", said.append):
            self.assertEqual(self.serving(), ["b"])
        with lane.use("ollama/x", said.append) as got:
            self.assertIsNone(got)
            self.assertEqual(self.serving(), [])
        with lane.use("someones-cloud/x", said.append) as got:
            self.assertIsNone(got)

    def test_parallel_branches_take_turns(self):
        lane, said = self.lane(self.registry(self.entry("a"), self.entry("b")),
                               "llama.cpp/a", "llama.cpp/b", "ollama/x")
        seen, errors = [], []

        def work(model: str) -> None:
            try:
                with lane.use(model, said.append):
                    seen.append((model, self.serving()))
                    time.sleep(0.4)
                    seen.append((model, self.serving()))
            except Exception as e:
                errors.append(e)
        ts = [threading.Thread(target=work, args=(m,))
              for m in ("llama.cpp/a", "llama.cpp/b", "ollama/x")]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        self.assertEqual(errors, [])
        want = {"llama.cpp/a": ["a"], "llama.cpp/b": ["b"], "ollama/x": []}
        self.assertEqual(len(seen), 6)
        for model, there in seen:
            self.assertEqual(there, want[model])

    def test_failures_say_why(self):
        lane, _ = self.lane(self.registry(
            self.entry("bad", start="bash -c 'echo no video memory left; exit 3'"),
            self.entry("off", start="")))
        for model, why in (("llama.cpp/bad", r"exit 3.*no video memory left"),
                           ("llama.cpp/off", "no 'start' command"),
                           ("basalt/unknown", "no basalt model 'unknown'")):
            with self.assertRaisesRegex(ServerError, why):
                with lane.use(model):
                    pass

    def test_left_over_server_is_stopped_but_not_a_living_runs(self):
        p = subprocess.Popen(self.cmd("a").split(), start_new_session=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        mark = self.tmp / "mark.json"
        m = {"name": "a", "stop": "", "server": [p.pid, runtimes.born(p.pid)],
             "owner": [os.getpid(), runtimes.born(os.getpid())]}
        mark.write_text(json.dumps(m))
        self.assertEqual(servers.sweep(mark), "")
        self.assertIsNone(p.poll())
        mark.write_text(json.dumps(m | {"owner": [os.getpid(), "0"]}))
        self.assertEqual(servers.sweep(mark), "a")
        self.assertIsNotNone(p.poll())
        self.assertFalse(mark.exists())


FLOW = """
id: f
nodes:
  - {id: think, kind: agent, model: "llama.cpp/a", prompt: hi, workdir: %s, timeout_min: 1}
  - {id: after, kind: script, run: echo done}
edges: [[start, think], [think, after], [after, end]]
"""


class Runs(Base):
    def setUp(self) -> None:
        super().setUp()
        # stands in for opencode: shows what it was given
        self.script("opencode", '#!/bin/bash\necho "args: $*"\necho "conf: $OPENCODE_CONFIG_CONTENT"\n'
                                f'curl -s {self.url}/v1/models\n')
        self.patch(mock.patch("qflow.energy.gpu_watts", return_value=360.0))
        self.patch(mock.patch("qflow.energy.RAPL", self.tmp / "none"))

    def run_flow(self, reg: Registry, handle=None):
        evs: list[dict] = []
        self.db = DB(self.tmp / "q.db")
        res = executor.run_flow(spec.loads(FLOW % self.tmp).flow, self.db, self.tmp / "runs",
                                self.tmp / "conf", emit=evs.append, ollama_url=NO_OLLAMA,
                                servers=reg, handle=handle)
        return res, evs

    def test_agent_on_a_server_from_start_to_stop(self):
        res, _ = self.run_flow(self.registry(self.entry("a")))
        log = (Path(res["run_dir"]) / "logs" / "think.log").read_text()
        self.assertEqual(res["status"], "completed", log)
        self.assertIn("args: run --standalone --auto --model llama.cpp/a hi", log)
        self.assertIn(f'"baseURL": "{self.url}/v1"', log)
        self.assertIn('"id": "a"', log)
        self.assertLess(log.index("» a is ready"), log.index("args:"))
        self.assertIn("» stopping a", log)
        self.assertEqual(self.serving(), [])
        # 360 W is a tenth of a Wh per second
        run = self.db.get_run(res["run_id"])
        self.assertAlmostEqual(run["gpu_wh"], (res["finished"] - res["started"]) / 10, delta=0.1)
        self.assertEqual(run["gpu_w_max"], 360)
        steps = {n["node_id"]: json.loads(n["detail_json"])["gpu_wh"]
                 for n in self.db.run_nodes(res["run_id"])}
        self.assertGreater(steps["think"], steps["after"])
        self.assertLessEqual(sum(steps.values()), run["gpu_wh"] + 0.001)

    def test_missing_model_fails_the_step_with_the_reason(self):
        res, evs = self.run_flow(self.registry())
        self.assertEqual(res["status"], "failed")
        self.assertTrue(any("no llama.cpp model 'a'" in e.get("msg", "") for e in evs))

    def test_kill_switch_while_the_server_loads(self):
        h = executor.RunHandle("")
        threading.Timer(0.8, h.request_stop).start()
        t0 = time.monotonic()
        res, _ = self.run_flow(self.registry(self.entry("a", start="sleep 60")), h)
        self.assertEqual(res["status"], "aborted")
        self.assertLess(time.monotonic() - t0, 8)

    def test_vram_check_leaves_servers_alone_but_says_they_take_turns(self):
        f = spec.loads("""
id: p
vram_gb: 10
nodes:
  - {id: k, kind: fork, parallel: true, branches: [[a], [b]]}
  - {id: a, kind: agent, model: basalt/x, prompt: hi}
  - {id: b, kind: agent, model: "ollama/y:1", prompt: hi}
""").flow
        errors, warns = vram.validate_flow(f, {"y:1": 5.0})
        self.assertEqual(errors, [])
        self.assertTrue(any("take turns" in w for w in warns), warns)
        self.assertFalse(any("not in ollama" in w for w in warns), warns)

    def test_export_starts_and_stops_the_server_too(self):
        self.assertIn('--setenv PATH "$PATH"', export.to_bash(
            spec.loads(FLOW % self.tmp).flow, self.registry(self.entry("a"))))   # finds our opencode
        f = self.tmp / "flow.sh"
        f.write_text(export.to_bash(spec.loads(FLOW % self.tmp).flow,
                                    self.registry(self.entry("a"))))
        # it unloads ollama's models and runs an agent: never the real ones
        for tool in ("ollama", "opencode"):
            self.assertEqual(shutil.which(tool), str(self.tmp / "bin" / tool))
        r = subprocess.run(["bash", str(f)], cwd=self.tmp, capture_output=True, text=True,
                           timeout=20, env=os.environ | {"QFLOW_RUN_DIR": str(self.tmp / "out")})
        log = (self.tmp / "out" / "logs" / "think.log").read_text()
        self.assertEqual(r.returncode, 0, r.stderr + log)
        self.assertIn("--standalone", log)
        self.assertIn('"id": "a"', log)
        self.until(lambda: self.serving() == [])
        self.assertEqual((self.tmp / "ollama-calls").read_text().split("\n")[:2],
                         ["ps", "stop pretend:1b"])


class Money(Base):
    def rapl(self, **zones: tuple[str, int]) -> Path:
        for zone, (name, uj) in zones.items():
            z = self.tmp / "rapl" / zone.replace("_", ":").replace("intel:", "intel-")
            z.mkdir(parents=True, exist_ok=True)
            (z / "name").write_text(name + "\n")
            (z / "energy_uj").write_text(f"{uj}\n")
            (z / "max_energy_range_uj").write_text("1000000000\n")
        return self.tmp / "rapl"

    def test_processor_counter(self):
        root = self.rapl(intel_rapl_0=("package-0", 999_000_000), intel_rapl_0_0=("core", 5),
                         intel_rapl_1=("package-1", 0), intel_rapl_2=("psys", 7))
        c = energy.CpuCounter(root)
        self.rapl(intel_rapl_0=("package-0", 2_000_000), intel_rapl_1=("package-1", 4_000_000),
                  intel_rapl_0_0=("core", 10**9), intel_rapl_2=("psys", 10**9))
        self.assertAlmostEqual(c(), 3 + 4)          # the first one started over at 1000 J
        self.assertEqual(c(), 0)
        (root / "intel-rapl:1" / "energy_uj").unlink()
        self.assertIsNone(c())
        self.assertFalse(c.readable)
        self.assertFalse(energy.CpuCounter(self.tmp / "none").readable)

    def test_processor_goes_to_whatever_runs(self):
        now, joule = [0.0], [0.0]

        def cpu():
            j, joule[0] = joule[0], 0.0
            return j
        m = energy.Meter(read=lambda: 100.0, clock=lambda: now[0], cpu=cpu)
        joule[0] = 1e6                              # before the run: not its own
        m.sample()
        with m.step("agent", agent=True), m.step("script"):
            now[0], joule[0] = 3600, 72 * 3600
            m.sample()
        self.assertEqual(m.used("agent"), {"gpu_wh": 100, "cpu_wh": 36})
        self.assertEqual(m.used("script"), {"gpu_wh": 0, "cpu_wh": 36})
        self.assertEqual(m.used(), {"gpu_wh": 100, "cpu_wh": 72})
        self.assertAlmostEqual(m.watts, 172)

    def test_meter_adds_up_and_shares_between_steps(self):
        now, watts = [0.0], [100.0]
        m = energy.Meter(read=lambda: watts[0], clock=lambda: now[0], cpu=lambda: None)
        self.assertEqual(m.used(), {})
        m.sample()
        with m.step("agent", agent=True):
            with m.step("script"):
                now[0] = 1800
                m.sample()
            now[0], watts[0] = 3600, 300.0
            m.sample()
        self.assertEqual(m.used(), {"gpu_wh": 50 + 100})      # half an hour at 100 W, then 200 on average
        self.assertEqual(m.used("agent"), {"gpu_wh": 150})
        self.assertEqual(m.used("script"), {"gpu_wh": 0})
        self.assertEqual(m.peak_w, 300)

    def test_no_meter_no_numbers(self):
        m = energy.Meter(read=lambda: None).start()
        with m.step("a"):
            pass
        m.stop()
        self.assertEqual(m.used(), {})
        self.assertIsNone(energy.bill({}, 60, energy.DEFAULTS))

    def test_price_and_totals_over_the_api(self):
        cfg = Config(home=self.tmp, flows_dir=self.tmp / "flows", runs_dir=self.tmp / "runs",
                     conf_dir=self.tmp / "conf", db_path=self.tmp / "q.db", ollama_url=NO_OLLAMA)
        db = DB(cfg.db_path)
        for rid, wh in (("r1", {"gpu_wh": 400.0, "cpu_wh": 100.0}), ("r2", {})):
            db.add_run(rid, "f", "F", {})
            db.set_energy(rid, wh, 640)
            db.finish_run(rid, "completed")
        with TestClient(server.create_app(cfg), base_url="http://localhost") as c:
            c.headers["Authorization"] = f"Bearer {ensure_token(cfg.conf_dir)}"
            self.assertEqual(c.put("/api/energy", json={"price_kwh": -1}).status_code, 422)
            r = c.put("/api/energy", json={"price_kwh": 1.2, "currency": "zł"})
            self.assertEqual(r.json()["settings"], {"price_kwh": 1.2, "currency": "zł", "rest_w": 0.0, "psu_pct": 0.0})
            self.assertEqual(c.put("/api/energy", json={"psu_pct": 9}).status_code, 422)
            runs = {r["id"]: r["energy"] for r in c.get("/api/runs?sort=energy").json()["runs"]}
            self.assertAlmostEqual(runs["r1"]["cost"], 0.6, places=3)
            self.assertIsNone(runs["r2"])           # from before there was a meter
            tot = c.get("/api/energy").json()
            self.assertEqual((tot["runs"], tot["wh"]), (1, 500.0))
            self.assertAlmostEqual(tot["cost"], 0.6, places=3)
            self.assertEqual(c.get("/api/models").status_code, 200)     # no ollama: servers still show
            self.assertIn("loaded", c.get("/api/sys").json())

    def test_the_rest_of_the_pc_counts_when_it_is_given(self):
        conf = energy.DEFAULTS | {"price_kwh": 1, "rest_w": 100}
        self.assertAlmostEqual(energy.bill({"gpu_wh": 500}, 3600, conf)["wh"], 600)
        b = energy.bill({"gpu_wh": 700, "cpu_wh": 100}, 3600, conf | {"psu_pct": 90})
        self.assertAlmostEqual(b["wh"], 1000)       # 900 inside, a tenth lost on the way
        self.assertAlmostEqual(b["loss_wh"], 100)
        self.assertAlmostEqual(b["cost"], 1)
        self.assertEqual([energy.fmt_wh(x) for x in (0.01, 3.14159, 142.4, 1420)],
                         ["<0.1 Wh", "3.1 Wh", "142 Wh", "1.42 kWh"])


if __name__ == "__main__":
    unittest.main()
