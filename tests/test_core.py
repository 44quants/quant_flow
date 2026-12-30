#!/usr/bin/env python3
# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Regression tests: secrets hygiene, run lane, triggers, API, export.

Run: uv run python -m unittest -v tests/test_core.py
No ollama, GPU or real config needed — everything lives in a temp dir.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import re
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from qflow import advice, edit, server, spec  # noqa: E402
from qflow.config import Config, ensure_token  # noqa: E402
from qflow.db import DB  # noqa: E402
from qflow.engine import executor, export, sandbox, triggers  # noqa: E402


class Tmp(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.cfg = Config(home=self.tmp, flows_dir=self.tmp / "flows",
                          runs_dir=self.tmp / "runs", conf_dir=self.tmp / "conf",
                          db_path=self.tmp / "q.db",
                          ollama_url="http://127.0.0.1:9")
        self.cfg.flows_dir.mkdir()
        self.cfg.conf_dir.mkdir()

    def flow(self, text: str) -> spec.Flow:
        r = spec.loads(text)
        self.assertEqual(r.errors, [])
        return r.flow

    def run_flow(self, text: str) -> tuple[dict, list[dict]]:
        evs: list[dict] = []
        res = executor.run_flow(self.flow(text), DB(self.cfg.db_path),
                                self.cfg.runs_dir, self.cfg.conf_dir, emit=evs.append)
        return res, evs

    def log(self, res: dict, node: str) -> str:
        return (Path(res["run_dir"]) / "logs" / f"{node}.log").read_text()


class Engine(Tmp):
    def test_secret_reaches_node_but_not_argv_or_log(self):
        (self.cfg.conf_dir / "secrets.toml").write_text('PW = "hunter2"\n')
        res, _ = self.run_flow("""
id: s
nodes: [{id: a, kind: script, run: 'test "${#PW}" = 7 && echo ok', sandbox: {env: [PW]}}]
""")
        self.assertEqual(res["status"], "completed")
        self.assertNotIn("hunter2", self.log(res, "a"))
        node = self.flow("id: s\nnodes: [{id: a, kind: script, run: x}]").nodes["a"]
        argv, _, _ = sandbox.wrap(["true"], node, self.tmp, {"PW": "hunter2"})
        self.assertNotIn("hunter2", " ".join(argv))

    def test_binary_output_does_not_break_the_node(self):
        res, _ = self.run_flow(r"""
id: b
nodes: [{id: a, kind: script, run: "printf '\\xff\\xfe\\n'; echo after"}]
""")
        self.assertEqual(res["status"], "completed")
        self.assertIn("after", self.log(res, "a"))

    @unittest.skipUnless(sandbox.available(), "needs bwrap")
    def test_tools_allowlist(self):
        res, _ = self.run_flow("""
id: t
nodes: [{id: a, kind: script, run: 'ls / >/dev/null && ! command -v cat', sandbox: {tools: [ls]}}]
""")
        self.assertEqual(res["status"], "completed", self.log(res, "a"))

    def in_sandbox(self, script: str, **node) -> str:
        fl = self.flow("id: s\nnodes: [{id: a, kind: script, run: x}]").nodes["a"]
        fl.workdir = node.pop("workdir", "")
        fl.sandbox = node
        argv, env, _ = sandbox.wrap(["bash", "-c", script], fl, self.tmp,
                                    {"PATH": os.environ["PATH"], "HOME": str(self.home)})
        r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def fake_home(self) -> None:
        self.home = self.tmp / "home"
        for d in (".ssh", ".codex", "work"):
            (self.home / d).mkdir(parents=True)
            (self.home / d / "file").write_text("content")
        (self.home / ".netrc").write_text("password")
        p = mock.patch.dict(os.environ, HOME=str(self.home))
        p.start()
        self.addCleanup(p.stop)

    @unittest.skipUnless(sandbox.available(), "needs bwrap")
    def test_no_socket_of_the_session_is_in_reach(self):
        self.home = self.tmp
        for net in ("none", "full"):
            self.assertEqual(self.in_sandbox("find /run -type s", net=net), "")
        real = Path("/etc/resolv.conf").resolve()       # names still resolve
        if real.is_file():
            self.assertTrue(self.in_sandbox("cat /etc/resolv.conf"))

    @unittest.skipUnless(sandbox.available(), "needs bwrap")
    def test_a_workdir_above_hidden_folders_keeps_them_hidden(self):
        self.fake_home()
        see = "cat ~/.ssh/file ~/.codex/file ~/.netrc 2>/dev/null; cat ~/work/file"
        self.assertEqual(self.in_sandbox(see), "content")
        self.assertEqual(self.in_sandbox(see, workdir=str(self.home)), "content")
        self.assertEqual(self.in_sandbox("echo new > ~/work/file; cat ~/work/file",
                                         workdir=str(self.home)), "new")

    @unittest.skipUnless(sandbox.available(), "needs bwrap")
    def test_show_and_write_open_a_hidden_folder(self):
        self.fake_home()
        for opened in ({"show": ["~/.ssh"]}, {"show": ["~/.ssh/file"]},
                       {"write": ["~/.ssh"]}, {"workdir": str(self.home / ".ssh")}):
            self.assertEqual(self.in_sandbox("cat ~/.ssh/file", **opened), "content", opened)


class Notify(Tmp):
    def test_a_command_gets_the_run_folder_and_a_webhook_does_not(self):
        out = self.tmp / "told"
        fl = self.flow(f"""
id: n
notify:
  on: [failed]
  channels:
    - {{type: command, run: 'cat "$QFLOW_RUN_DIR/verdict.md" >> {out}'}}
    - {{type: webhook, url: "http://127.0.0.1:9/x"}}
nodes:
  - {{id: a, kind: script, run: 'echo bad > "$QFLOW_RUN_DIR/verdict.md"'}}
  - {{id: ping, kind: notify, channel: command, run: 'cat "$QFLOW_RUN_DIR/verdict.md" >> {out}'}}
  - {{id: b, kind: script, run: 'exit 1'}}
edges: [[a, ping], [ping, b]]
""")
        res = executor.run_flow(fl, DB(self.cfg.db_path), self.cfg.runs_dir, self.cfg.conf_dir, emit=lambda e: None)
        self.assertEqual(res["status"], "failed")
        with mock.patch.object(server.notify.urllib.request, "urlopen") as web:
            server.notify.run_done(fl, res, self.cfg.conf_dir)
        self.assertEqual(out.read_text(), "bad\nbad\n")
        self.assertNotIn(str(self.cfg.runs_dir), web.call_args[0][0].data.decode())


class Lane(Tmp):
    def test_engine_crash_fails_the_run_and_keeps_the_lane(self):
        q = server.RunQueue(self.cfg, DB(self.cfg.db_path), server.Bus())
        fl = self.flow("id: x\nnodes: [{id: a, kind: script, run: 'true'}]")
        real = server.run_flow
        with mock.patch.object(server, "run_flow", side_effect=[OSError("disk full"), None]) as m:
            first = q.enqueue(fl)["run_id"]
            self.wait(q, first)
            self.assertEqual(q.db.get_run(first)["status"], "failed")
            m.side_effect = real
            second = q.enqueue(fl)["run_id"]
            self.wait(q, second)
        self.assertEqual(q.db.get_run(second)["status"], "completed")

    def wait(self, q, rid):
        end = time.time() + 5
        while q.db.get_run(rid)["status"] in ("pending", "running") and time.time() < end:
            time.sleep(0.02)


class Triggers(Tmp):
    def engine(self, yaml: str):
        (self.cfg.flows_dir / "f.yaml").write_text(yaml)
        fired: list[dict] = []
        eng = triggers.TriggerEngine(
            self.cfg.flows_dir, lambda f, t, p: fired.append(p) or {"run_id": "r"},
            lambda e: None, self.cfg.conf_dir, self.cfg.runs_dir)
        return eng, fired

    CRON = ("id: f\nnodes: [{id: a, kind: script, run: x}]\n"
            "triggers: [{kind: cron, expr: '0 7 * * *', enabled: %s}]\n")

    def at(self, eng, when: datetime):
        with mock.patch.object(triggers, "local_now", return_value=when):
            eng._tick()

    def test_cron_uses_local_wall_clock(self):
        nxt = datetime.fromisoformat(triggers.next_fire("0 7 * * *"))
        self.assertEqual((nxt.astimezone().hour, nxt.astimezone().minute), (7, 0))

    def test_cron_fires_once_per_boundary(self):
        eng, fired = self.engine(self.CRON % "true")
        t = datetime(2026, 3, 2, 6, 59, 50)
        for s in range(0, 60, 15):
            self.at(eng, t + timedelta(seconds=s))
        self.assertEqual(len(fired), 1)

    def test_reenabled_cron_does_not_fire_for_the_past(self):
        eng, fired = self.engine(self.CRON % "false")
        self.at(eng, datetime(2026, 3, 2, 6, 0))
        self.at(eng, datetime(2026, 3, 2, 12, 0))
        (self.cfg.flows_dir / "f.yaml").write_text(self.CRON % "true ")
        self.at(eng, datetime(2026, 3, 2, 12, 0, 15))
        self.assertEqual(fired, [])

    def test_clock_going_back_does_not_double_fire(self):
        eng, fired = self.engine((self.CRON % "true").replace("0 7", "30 2"))
        for h, m in ((2, 29), (2, 31), (2, 0), (2, 31)):
            self.at(eng, datetime(2026, 10, 25, h, m))
        self.assertEqual(len(fired), 1)


class Api(Tmp):
    def setUp(self):
        super().setUp()
        self.c = TestClient(server.create_app(self.cfg), base_url="http://127.0.0.1")
        self.c.headers["authorization"] = f"Bearer {ensure_token(self.cfg.conf_dir)}"

    BODY = {"id": "one", "nodes": [{"id": "a", "kind": "script", "run": "true"}]}

    def test_auth(self):
        anon = TestClient(self.c.app, base_url="http://127.0.0.1")
        self.assertEqual(anon.get("/api/flows").status_code, 401)
        self.assertEqual(anon.get("/api/flows?token=%C4%85").status_code, 401)
        self.assertEqual(anon.get("/api/flows", headers={"host": "evil.test"}).status_code, 403)
        r = anon.post("/api/login", json={"token": "x"}, headers={"origin": "http://evil.test"})
        self.assertEqual(r.status_code, 403)

    def test_one_daemon_per_database(self):
        first = server.claim(self.cfg.db_path)
        self.assertIsNotNone(first)
        self.assertIsNone(server.claim(self.cfg.db_path))
        first.close()
        server.claim(self.cfg.db_path).close()

    def test_page_links_versioned_assets(self):
        """A cached script of an older release must not run on a newer page."""
        html = self.c.get("/").text
        links = re.findall(r'(?:src|href)="(/static/[^"#]+)"', html)
        self.assertGreater(len(links), 3)
        for link in links:
            self.assertRegex(link, r"^/static/v-[0-9a-f]{8}/")
            self.assertEqual(self.c.get(link).status_code, 200, link)

    def test_save_keeps_the_file_and_refuses_to_clobber(self):
        (self.cfg.flows_dir / "hand-named.yml").write_text(
            "id: one\nnodes: [{id: a, kind: script, run: x}]")
        self.assertTrue(self.c.put("/api/flows/one", json={"flow": self.BODY}).json()["ok"])
        self.assertEqual([p.name for p in self.cfg.flows_dir.iterdir()], ["hand-named.yml"])
        self.assertEqual(self.c.put("/api/flows/two", json={"flow": self.BODY}).status_code, 409)

    def test_id_is_never_a_path(self):
        self.assertEqual(self.c.get("/api/flows/tests").status_code, 404)

    def test_secret_roundtrip_and_no_wipe(self):
        nasty = 'a"b\\c\nd\x7fą'
        self.assertTrue(self.c.put("/api/secrets", json={"name": "K", "value": nasty}).json()["ok"])
        f = self.cfg.conf_dir / "secrets.toml"
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        self.assertEqual(server.notify.load_secrets(self.cfg.conf_dir), {"K": nasty})
        f.write_text("broken = = 1")
        self.assertEqual(self.c.put("/api/secrets", json={"name": "K2", "value": "v"}).status_code, 409)
        self.assertEqual(f.read_text(), "broken = = 1")

    def test_artifacts_stay_inside_the_run(self):
        d = self.cfg.runs_dir / "r1" / "artifacts" / "n"
        d.mkdir(parents=True)
        (d / "page.html").write_text("<script>alert(1)</script>")
        (d / "link").symlink_to(self.cfg.conf_dir / "token")
        self.assertEqual([f["path"] for f in self.c.get("/api/runs/r1/artifacts").json()["files"]],
                         ["n/page.html"])
        self.assertTrue(self.c.get("/api/runs/r1/artifacts/n/page.html")
                        .headers["content-type"].startswith("text/plain"))
        for bad in ("n/link", "..%2F..%2F..%2Fconf%2Ftoken"):
            self.assertEqual(self.c.get(f"/api/runs/r1/artifacts/{bad}").status_code, 404)

    def test_save_does_not_undo_someone_elses_edit(self):
        p = self.cfg.flows_dir / "one.yaml"
        p.write_text(spec.yaml.safe_dump(self.BODY))
        seen = self.c.get("/api/flows/one").json()["rev"]
        first = self.c.put("/api/flows/one", json={"flow": self.BODY, "rev": seen}).json()
        self.assertEqual(self.c.put("/api/flows/one", json={
            "flow": self.BODY, "rev": first["rev"]}).status_code, 200)
        p.write_text(p.read_text() + "description: from the shell\n")
        r = self.c.put("/api/flows/one", json={"flow": self.BODY, "rev": first["rev"]})
        self.assertEqual((r.status_code, r.json()["changed"]), (409, True))
        self.assertIn("from the shell", p.read_text())

    def test_edit_validate_and_files(self):
        doc = spec.yaml.safe_load(LINE)
        r = self.c.post("/api/flows/edit", json={"flow": doc, "op": {
            "op": "add", "step": "fetch", "at": {"after": "a"}}}).json()
        self.assertEqual(r["focus"], "fetch")
        bad = self.c.post("/api/flows/edit", json={"flow": doc, "op": {"op": "remove", "node": "z"}})
        self.assertEqual(bad.status_code, 422)
        self.assertIn("z", bad.json()["error"])
        doc["nodes"][0]["run"] = ""
        got = self.c.post("/api/flows/validate", json={"flow": doc}).json()["problems"]
        self.assertEqual((got[0]["node"], got[0]["level"]), ("a", "error"))
        (self.cfg.flows_dir / "f.yaml").write_text(LINE)
        self.assertEqual(self.c.get("/api/flows/f/files").json(), {"steps": {}})
        self.assertEqual(self.c.post("/api/flows/f/run", json={"step": "nope"}).status_code, 404)
        self.assertTrue(self.c.get("/api/steps").json()["steps"])

    def test_templates_are_valid(self):
        ts = self.c.get("/api/templates").json()["templates"]
        self.assertGreaterEqual(len(ts), 4)
        for t in ts:
            r = spec.loads(t["yaml"])
            self.assertEqual((r.errors, r.warnings), ([], []), t["id"])


class Export(Tmp):
    def sh(self, text: str) -> subprocess.CompletedProcess:
        code = export.to_bash(self.flow(text))
        return subprocess.run(["bash", "-c", code], capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin", "HOME": str(self.tmp),
                                   "QFLOW_RUN_DIR": str(self.tmp / "out")})

    def test_name_is_data_and_similar_ids_do_not_collide(self):
        r = self.sh("""
id: e
name: "`touch pwned` $(id)"
nodes: [{id: a-b, kind: script, run: 'echo x > "$QFLOW_ARTIFACTS/1"'},
        {id: a_b, kind: script, run: 'exit 3', on_fail: continue}]
edges: [[a-b, a_b]]
""")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("`touch pwned` $(id)", r.stdout)
        self.assertTrue((self.tmp / "out/artifacts/a-b/1").exists())

    def test_chain_failure_fails_the_flow(self):
        r = self.sh("""
id: e
nodes: [{id: f, kind: fork, branches: [[a, b], [c]]}, {id: a, kind: script, run: 'exit 1'},
        {id: b, kind: script, run: 'true'}, {id: c, kind: script, run: 'true'}]
""")
        self.assertEqual(r.returncode, 1)
        logs = {p.stem for p in (self.tmp / "out/logs").iterdir()}
        self.assertEqual(logs, {"a", "c"})


LINE = """
id: f
name: f
nodes: [{id: a, kind: script, run: 'echo 1 > "$QFLOW_ARTIFACTS/x"'},
        {id: b, kind: script, run: 'cat "$QFLOW_RUN_DIR/artifacts/a/x"'}]
edges: [[start, a], [a, b], [b, end]]
"""


class Edit(Tmp):
    """One edit = one gesture on the canvas = one CLI command."""

    def do(self, *ops: dict, text: str = LINE) -> edit.Doc:
        doc = spec.yaml.safe_load(text)
        for op in ops:
            doc, self.focus = edit.apply(doc, op)
        r = spec.loads(edit.dumps(doc))
        self.assertEqual(r.errors, [])
        return edit.Doc(doc)

    def wired(self, d: edit.Doc) -> set[tuple]:
        return {tuple(e) for e in d.edges}

    def test_add_lands_in_the_line(self):
        for at, want in (({}, ("b", "script")), ({"after": "a"}, ("a", "script")),
                         ({"before": "a"}, ("start", "script")),
                         ({"between": ["a", "b"]}, ("a", "script"))):
            d = self.do({"op": "add", "step": "script", "at": at})
            self.assertIn(want, self.wired(d), at)
            self.assertEqual(len(d.edges), 4, at)

    def test_remove_heals_the_gap(self):
        d = self.do({"op": "remove", "node": "a"})
        self.assertEqual(self.wired(d), {("start", "b"), ("b", "end")})

    def test_beside_runs_in_parallel_and_dissolves_again(self):
        d = self.do({"op": "add", "step": "script", "name": "c", "at": {"beside": "b"}})
        fork = next(n for n in d.d["nodes"] if n["kind"] == "fork")
        self.assertTrue(fork["parallel"])
        self.assertEqual(sorted(fork["branches"]), [["b"], ["c"]])
        d = self.do({"op": "add", "step": "script", "name": "c", "at": {"beside": "b"}},
                    {"op": "remove", "node": "c"})
        self.assertEqual(self.wired(d), {("start", "a"), ("a", "b"), ("b", "end")})
        self.assertEqual(d.ids(), ["a", "b"])

    def test_rename_follows_into_paths(self):
        d = self.do({"op": "rename", "node": "a", "to": "Get Data"})
        self.assertEqual(self.focus, "Get-Data")
        self.assertIn("artifacts/Get-Data/x", d.node("b")["run"])

    def test_refuses_nonsense(self):
        for op in ({"op": "remove", "node": "zzz"}, {"op": "connect", "from": "b", "to": "a"},
                   {"op": "add", "step": "zzz"}, {"op": "zzz"}):
            with self.assertRaises(edit.EditError, msg=op):
                self.do(op)

    def test_comments_are_kept_aside(self):
        p = self.tmp / "flows" / "f.yaml"
        p.write_text("# mine" + LINE)
        kept = edit.write(p, "id: f\n")
        self.assertIn("# mine", Path(kept).read_text())
        p.write_text(LINE)
        self.assertIsNone(edit.write(p, "id: f\n"))

    def test_advice_fixes_work_when_applied(self):
        text = LINE.replace("echo 1 >", "curl -s x >").replace(", [a, b]", "")
        got = advice.check(text, set())
        fixes = [p["fix"]["op"] for p in got if p.get("fix")]
        self.assertTrue(any(o["op"] == "set" for o in fixes), got)
        self.assertEqual({advice.as_command("f", o) for o in fixes},
                         {"qflow set f a sandbox.net=full", "qflow wire f a b"})
        d = self.do(*fixes, text=text)
        self.assertEqual(d.node("a")["sandbox"]["net"], "full")
        self.assertEqual(advice.check(edit.dumps(d.d), set()), [])


class StepRun(Tmp):
    def go(self, step: str | None = None) -> tuple[dict, list[dict]]:
        evs: list[dict] = []
        return executor.run_flow(self.flow(LINE), DB(self.cfg.db_path), self.cfg.runs_dir,
                                 self.cfg.conf_dir, emit=evs.append, step=step), evs

    def test_step_gets_what_earlier_steps_left(self):
        res, _ = self.go("b")                      # nothing there yet: say so
        self.assertEqual(res["status"], "failed")
        self.assertIn('"missing"', (Path(res["run_dir"]) / "status.json").read_text())
        self.go("a")
        res, evs = self.go("b")
        self.assertEqual(res["status"], "completed")
        self.assertIn("1", self.log(res, "b").splitlines())
        self.assertFalse((Path(res["run_dir"]) / "logs/a.log").exists())   # only b ran
        self.assertEqual([e for e in evs if e["type"] == "run_done"][0]["step"], "b")

    def test_trying_a_step_does_not_count_as_a_run(self):
        self.go("a")
        self.assertEqual(DB(self.cfg.db_path).recent_by_flow().get("f", []), [])

    def test_prompt_knows_the_run_folder(self):
        n = self.flow("""
id: p
nodes: [{id: q, kind: agent, model: ollama/m, prompt: 'read $QFLOW_RUN_DIR/x, costs $5'}]
""").nodes["q"]
        self.assertEqual(executor._node_cmd(n, {"QFLOW_RUN_DIR": "/r"})[-1], "read /r/x, costs $5")


if __name__ == "__main__":
    unittest.main()
