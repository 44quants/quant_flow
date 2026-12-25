#!/usr/bin/env python3
"""Regression tests: secrets hygiene, run lane, triggers, API, export.

Run: uv run python -m unittest -v tests/test_core.py
No ollama, GPU or real config needed — everything lives in a temp dir.
"""
from __future__ import annotations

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

from qflow import server, spec  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
