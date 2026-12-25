"""Isolated coordinator + CLI integration. No keychain, hardware controls, relay, or real jobs.
Run venv/bin/python tests/test_dashboard_api.py [--ui path/to/built/web] (UI uses playwright-core).
"""
import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

import uvicorn
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
UI = None
if "--ui" in sys.argv:
    index = sys.argv.index("--ui")
    UI = str(Path(sys.argv[index + 1]).resolve(strict=True))
    del sys.argv[index:index + 2]


class Dashboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from unittest.mock import patch
        tmp = tempfile.TemporaryDirectory(prefix="mlp-dashboard-")
        cls.addClassCleanup(tmp.cleanup)
        sock = socket.socket()
        cls.addClassCleanup(sock.close)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        assert port != 7777
        cls.url = "http://127.0.0.1:%d" % port
        cls.home = tmp.name
        env = patch.dict(os.environ, {"MLP_PORT": str(port), "MLP_HOME": tmp.name,
                                     "MLP_DB": str(Path(tmp.name) / "test.db"), "MLP_URL": cls.url,
                                     "MLP_NO_SLEEPWATCH": "1"})
        env.start()
        cls.addClassCleanup(env.stop)
        for k in list(os.environ):
            if k.startswith("MLP_ALLOW_") or k in ("MLP_WHY", "MLP_SESSION_ID", "MLP_JOB_ID"):
                os.environ.pop(k)
        from coordinator import app as api
        assert api.ISOLATED and api.DB_PATH == os.environ["MLP_DB"]
        cls.api = api
        cls.c = api.core
        cls.c.started_at = cls.c.last_wake_at = time.time() - 3600
        if UI:
            api.app.router.routes[:] = [r for r in api.app.router.routes if getattr(r, "path", None) not in ("", "/")]
            api.app.mount("/", StaticFiles(directory=UI, html=True), name="web")
        config = uvicorn.Config(api.app, host="127.0.0.1", port=port, log_level="error",
                                access_log=False, lifespan="off", timeout_graceful_shutdown=2)
        server = uvicorn.Server(config)

        async def run():
            task = asyncio.create_task(api.loop_broadcast())
            try:
                await server.serve(sockets=[sock])
            finally:
                task.cancel()

        thread = threading.Thread(target=lambda: asyncio.run(run()), daemon=True)
        thread.start()

        def shutdown():
            server.should_exit = True
            api.request_shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()
        cls.addClassCleanup(shutdown)
        for _ in range(100):
            if server.started:
                break
            time.sleep(.03)
        assert server.started

    def request(self, method, path, body=None, expected=200):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                result = resp.read()
                code = resp.status
        except urllib.error.HTTPError as err:
            code, result = err.code, err.read()
        self.assertEqual(code, expected, (method, path, result[:140]))
        return json.loads(result)

    def cli(self, *args, code=0):
        run = subprocess.run([str(ROOT / "bin/mlp"), *args], cwd=self.home, timeout=12,
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, code, run.stderr[:300])
        return run.stdout

    def old_job(self, label, age=90000, **fields):
        jid = self.request("POST", "/jobs", {"label": label, **fields})["job_id"]
        self.c.db.update("jobs", "id", jid, {k: time.time()-age for k in
                                             ("created_at", "last_progress_at", "updated_at", "running_since")})
        return jid

    def test_01_explanations_and_agent_mail(self):
        sid = self.request("POST", "/sessions", {"name": "Geometry", "task": "Check new measurements"})["session_id"]
        result = self.request("POST", "/jobs", {"label": "Check triangles", "session_id": sid})
        jid = result["job_id"]
        self.assertIn("explanation_needed", result)
        hb = "/sessions/%s/heartbeat" % sid
        self.request("POST", "/sessions/%s/notes" % sid, {"text": "Check the median first"})
        self.assertNotIn("explanation_requests", self.request("POST", hb, {"keepalive": True}))
        contact = self.request("POST", hb, {})
        self.assertEqual(contact["explanation_requests"][0]["job_id"], jid)
        self.assertTrue(contact["notes"])
        route = "/jobs/%s/explanation" % jid
        for bad in ({"explanation": []}, {"explanation": "check triangles"}, {"explanation": "python train.py --data foo"},
                    {"explanation": "Run this test", "session_id": "s_other"}):
            self.request("PUT", route, bad, expected=400)
        before = self.c.job(jid)
        self.cli("explain", jid, "Check the median  to catch\n incorrect readings.")
        row = self.c.job(jid)
        self.assertEqual(row["explanation"], "Check the median to catch incorrect readings.")
        self.assertEqual(before["updated_at"], row["updated_at"])
        self.assertNotIn("explanation_requests", self.request("POST", hb, {}))
        clean = self.request("PUT", route, {"explanation": "Read /Users/demo/private with token=do_not_log_me"})["explanation"]
        self.assertNotIn("/Users/", clean)
        self.assertNotIn("do_not_log", clean)
        self.request("POST", "/jobs/%s/state" % jid, {"state": "finished", "end_reason": "done"})

    def test_02_cleanup_restore_late_reports_and_cloud(self):
        jids = [self.old_job("Abandoned %d" % i) for i in range(7)]
        for data in (None, {}, {"apply": "true"}, {"apply": 1}):
            result = self.request("POST", "/jobs/cleanup", data)
            self.assertTrue(result["dry_run"])
            self.assertEqual(set(result["job_ids"]), set(jids))
        result = self.request("POST", "/jobs/cleanup", {"apply": True})
        self.assertEqual(result["count"], len(jids))
        state = self.request("GET", "/state?compact=1")
        self.assertEqual(state["history"]["archived"], len(jids))
        self.assertTrue(set(jids).isdisjoint(j["id"] for j in state["jobs"]))
        self.request("POST", "/jobs/%s/resume" % jids[0], {}, expected=409)
        cursor, ids = "", []
        while True:
            page = self.request("GET", "/job-history?kind=archived&limit=2&cursor=" + urllib.parse.quote(cursor))
            ids.extend(j["id"] for j in page["items"])
            cursor = page["next"]
            if not cursor:
                break
        self.assertEqual(sorted(ids), sorted(jids))
        self.request("GET", "/job-history?cursor=nan:xyz", expected=400)
        self.request("GET", "/job-history?kind=archived&outcome=failed", expected=400)
        restored = self.request("POST", "/jobs/%s/restore" % jids[0])
        self.assertEqual(restored["job"]["state"], "needs_relaunch")
        self.assertFalse(self.request("POST", "/jobs/%s/restore" % jids[0])["restored"])
        self.request("POST", "/jobs/%s/progress" % jids[1], {"step": 7})
        self.assertFalse(self.c.job(jids[1])["archived_at"])
        cloud = self.old_job("Notebook", backend="colab", age=8*86400)
        self.c.db.update("jobs", "id", cloud, {"released": 1, "exited": 1, "desired": "paused", "state": "paused"})
        self.assertIn(cloud, self.request("POST", "/jobs/cleanup", {"apply": True})["job_ids"])
        self.assertIn(cloud, [j["id"] for j in self.api.cloud_jobs_live()])
        history = self.request("GET", "/job-history?kind=archived&q=Notebook")
        self.assertNotIn("job_token", history["items"][0])
        self.assertNotIn("token_hash", history["items"][0])
        self.c.progress(cloud, {"step": 9, "state": "running"}, via_relay=True)
        self.assertIsNone(self.c.job(cloud)["archived_at"])

    def test_03_wrapper_and_history(self):
        purpose = "Verify the instrument provides usable values."
        self.cli("run", "--cpu", "0.1", "--ram", "0.1", "--label", "Instrument check",
                 "--why", purpose, "--", sys.executable, "-c", "print(1)")
        rows = self.request("GET", "/job-history?outcome=done&q=usable")["items"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["explanation"], purpose)
        self.assertTrue(rows[0]["managed_command"])
        lease = self.c.db.one("SELECT claim_required,claimed_at,status FROM leases WHERE job_id=?", (rows[0]["id"],))
        self.assertTrue(lease["claim_required"] and lease["claimed_at"])
        self.assertEqual(lease["status"], "released")
        self.assertEqual(self.c.session(rows[0]["session_id"])["status"], "ended")
        self.cli("run", "--cpu", "0.1", "--ram", "0.1", "--label", "Missing binary",
                 "--why", "Test launch failure cleanup.", "--", "/missing-binary-for-mlp", code=127)
        missing = self.request("GET", "/job-history?outcome=failed&q=missing")["items"][0]
        self.assertIn("could not be found", missing["reason"])
        self.assertNotIn("missing-binary-for-mlp", missing["reason"])
        self.cli("run", "--cpu", "0.1", "--ram", "0.1", "--why", "Check portable exit codes",
                 "--", sys.executable, "-c", "raise SystemExit(42)", code=42)
        failed = self.request("GET", "/job-history?outcome=failed&q=portable")["items"][0]
        self.assertEqual(failed["explanation"], "Check portable exit codes")
        self.assertIn("code 42", failed["reason"])
        self.assertFalse(self.c.db.q("SELECT id FROM leases WHERE status IN ('granted','queued')"))

    def test_04_stream_and_public_privacy(self):
        for i in range(36):
            jid = self.old_job("Fixture %02d" % i, age=60, explanation="Private purpose for test %d" % i)
            self.c.report_state(jid, {"state": "finished", "end_reason": "done"})
        with urllib.request.urlopen(self.url + "/stream?compact=1", timeout=6) as stream:
            line = next(line for line in stream if line.startswith(b"data:"))
            data = json.loads(line[5:])
        self.assertEqual(sum(j["state"] == "finished" for j in data["jobs"]), 20)
        self.assertTrue(all("job_token" not in j and "token_hash" not in j for j in data["jobs"]))
        full = self.request("GET", "/state")
        self.assertGreater(len(full["jobs"]), len(data["jobs"]))
        preview = self.request("GET", "/publish/preview")
        self.assertNotIn("Private purpose", json.dumps(preview))
        self.assertFalse(any(j["id"] in {r["id"] for r in self.c.db.q("SELECT id FROM jobs WHERE archived_at IS NOT NULL")}
                             for j in preview["jobs"]))

    def test_05_details_are_scoped_to_a_single_run_and_load_on_demand(self):
        name = "Shared run name"
        jobs = [self.old_job(name, age=20, resume_cmd="python check.py token=privatevalue") for _ in range(2)]
        for idx,jid in enumerate(jobs):
            for step in range(4):
                self.c.insert_metric({"job_id":jid, "run":name, "name":"score", "value":10*idx+step, "step":step})
            for i in range(24):
                self.c.event("Test event %d" % i, job_id=jid)
            self.c.report_state(jid, {"state":"finished"})
        page = self.request("GET", "/jobs/%s/details" % jobs[1])
        self.assertEqual(len(page["events"]),20)
        self.assertEqual(page["metrics"][0]["points"], [[0,10],[1,11],[2,12],[3,13]])
        self.assertNotIn("privatevalue", page["technical"]["resume_cmd"])
        older = self.request("GET", "/jobs/%s/details?before=%d" % (jobs[1],page["next"]))
        self.assertIsNone(older["next"])
        self.assertTrue(older["events"])
        self.assertTrue(all(e["job_id"]==jobs[1] and e["id"]<page["next"] for e in older["events"]))
        self.assertNotIn("resume_cmd", json.dumps(self.request("GET", "/job-history?q=Shared")))
        self.assertNotIn("privatevalue", json.dumps(self.request("GET", "/state?compact=1")))
        self.request("GET", "/jobs/unknown/details", expected=404)

    def test_06_dashboard_controls(self):
        if not UI:
            self.skipTest("Pass --ui dist to exercise WebKit")
        sid = self.request("POST", "/sessions", {"name": "Analysis", "task": "Check baseline accuracy"})["session_id"]
        jid = self.request("POST", "/jobs", {"session_id": sid, "label": "Compare baselines"})["job_id"]
        candidate = self.old_job("Browser abandoned job")
        run = subprocess.run(["node", str(ROOT/"tests/dashboard_actions.cjs"), self.url, jid], cwd=self.home, timeout=55)
        self.assertEqual(run.returncode, 0)
        self.assertEqual(self.c.job(candidate)["state"], "needs_relaunch")
        self.assertIsNone(self.c.job(candidate)["archived_at"])
        self.assertTrue(self.c.inbox(sid, peek=True)["notes"])
        self.assertFalse(self.c.db.q("SELECT id FROM leases WHERE status IN ('granted','queued')"))

    def test_07_usage_settings_roundtrip_and_stream(self):
        before = self.request("GET", "/settings")
        patch = {"cpu_cap_pct": 47, "gpu_cap_pct": 61}
        try:
            for bad in (-1, 1, 9, 96, 100, True, 15.5, "60%", None):
                self.request("PUT", "/settings", {"cpu_cap_pct": 75, "gpu_cap_pct": bad}, expected=400)
                self.assertEqual(self.request("GET", "/settings"), before)
            self.assertEqual(self.request("PUT", "/settings", patch), dict(before, **patch))
            for endpoint in ("/state", "/state?compact=1"):
                state = self.request("GET", endpoint)
                self.assertEqual(state["cpu_cap"]["limit_pct"], 47)
                self.assertEqual(state["gpu_cap"]["limit_pct"], 61)
            with urllib.request.urlopen(self.url + "/stream?compact=1", timeout=6) as stream:
                data = json.loads(next(line for line in stream if line.startswith(b"data:"))[5:])
                self.assertEqual(data["gpu_cap"]["limit_pct"], 61)
            public = json.dumps(self.request("GET", "/publish/preview"))
            for secret in ("gpu_cap", "cpu_cap", "throttle_reasons"):
                self.assertNotIn(secret, public)
            self.request("PUT", "/settings", {"gpu_cap_pct": 0})
            self.assertEqual(self.request("GET", "/settings")["cpu_cap_pct"], 47)
        finally:
            self.request("PUT", "/settings", {k: before[k] for k in patch})


if __name__ == "__main__":
    unittest.main(verbosity=2)
