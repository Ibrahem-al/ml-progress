"""Isolated tests for job explanations, safe labels, reliable mlp run cleanup, and mlp status.

All tests run against an in-process mock HTTP coordinator on an ephemeral 127.0.0.1 port and
temporary directories only — never touching the live coordinator on :7777 or any user state.
"""
import contextlib
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN_MLP = os.path.join(ROOT, "bin", "mlp")
CLIENT_DIR = os.path.join(ROOT, "client")
if CLIENT_DIR not in sys.path:
    sys.path.insert(0, CLIENT_DIR)

import mlp as mlp_client  # noqa: E402


def load_bin_mlp():
    loader = importlib.machinery.SourceFileLoader("bin_mlp_mod", BIN_MLP)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class MockCoordinator:
    """Thread-safe in-process mock coordinator for isolated client testing."""

    def __init__(self):
        self.lock = threading.Lock()
        self.requests = []
        self.sessions = {}
        self.jobs = {}
        self.leases = {}
        self.next_id = 0
        # Configurable behaviors
        self.lease_mode = "granted"  # granted | refused | queued_then_granted | queued_forever | queued_vanish | queued_refused | queued_released | error_500
        self.lease_refuse_reason = "requested 99 GB RAM exceeds headroom"
        self.lease_polls_before_transition = 1
        self.lease_poll_count = 0
        self.state_override = None
        self.fail_job_404_once = False
        self.job_created_event = threading.Event()
        self.lease_queued_event = threading.Event()
        self.server = None
        self.thread = None

    def _new_id(self, prefix):
        self.next_id += 1
        return f"{prefix}_mock{self.next_id}"

    def start(self):
        coord = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send(self, code, payload=None, text=None):
                if text is not None:
                    raw = text.encode("utf-8")
                    ctype = "text/plain"
                else:
                    raw = json.dumps(payload if payload is not None else {}).encode("utf-8")
                    ctype = "application/json"
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self):
                n = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(n) if n > 0 else b""
                return json.loads(raw.decode("utf-8")) if raw.strip() else {}

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                with coord.lock:
                    coord.requests.append(("GET", path, None))
                if path == "/health":
                    return self._send(200, text="ok")
                if path == "/state":
                    with coord.lock:
                        if coord.state_override is not None:
                            return self._send(200, coord.state_override)
                        return self._send(200, {
                            "mac": {"cpu_pct": 12, "cores": 10, "ram_available_gb": 24.0, "ram_total_gb": 64.0,
                                    "swap_used_mb": 0, "fans": [{"rpm": 1800}]},
                            "cpu_cap": {"limit_pct": 0, "active": False, "duty": 1.0},
                            "heat": {"limit_rpm": 0, "status": "ok", "level": 0},
                            "jobs": list(coord.jobs.values()),
                            "leases": list(coord.leases.values()),
                            "queue": [l for l in coord.leases.values() if l.get("status") == "queued"],
                        })
                if path == "/leases":
                    with coord.lock:
                        coord.lease_poll_count += 1
                        if coord.lease_poll_count >= coord.lease_polls_before_transition:
                            for lid, l in list(coord.leases.items()):
                                if l["status"] == "queued":
                                    if coord.lease_mode == "queued_then_granted":
                                        l["status"] = "granted"
                                    elif coord.lease_mode == "queued_vanish":
                                        del coord.leases[lid]
                                    elif coord.lease_mode == "queued_refused":
                                        l["status"] = "refused"
                                        l["reason"] = coord.lease_refuse_reason
                                    elif coord.lease_mode == "queued_released":
                                        l["status"] = "released"
                        rows = [dict(l) for l in coord.leases.values()
                                if l["status"] in ("granted", "queued", "refused", "released")]
                        return self._send(200, rows)
                if path == "/sessions":
                    with coord.lock:
                        return self._send(200, list(coord.sessions.values()))
                if path.startswith("/jobs/") and path.endswith("/control"):
                    jid = path.split("/")[2]
                    with coord.lock:
                        j = coord.jobs.get(jid)
                        if not j:
                            return self._send(404, {"error": "unknown job"})
                        return self._send(200, {
                            "job_id": jid, "state": j["state"], "desired": j.get("desired", "running"),
                            "reason": j.get("reason"), "exit_after_save": False, "stop_after_save": False,
                            "cancel": False, "expected_step": j.get("step", 0),
                        })
                if path.startswith("/jobs/"):
                    jid = path.split("/")[2]
                    with coord.lock:
                        j = coord.jobs.get(jid)
                        if not j:
                            return self._send(404, {"error": "unknown job"})
                        return self._send(200, j)
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                path = self.path.split("?", 1)[0]
                body = self._read_json()
                with coord.lock:
                    coord.requests.append(("POST", path, body))
                if path == "/sessions":
                    with coord.lock:
                        sid = coord._new_id("s")
                        coord.sessions[sid] = dict(body, id=sid, status="active")
                        return self._send(200, {"session_id": sid})
                if path.startswith("/sessions/") and path.endswith("/heartbeat"):
                    return self._send(200, {"ok": True})
                if path == "/jobs":
                    with coord.lock:
                        jid = coord._new_id("j")
                        row = dict(body, id=jid, state="running", desired="running", exited=0, step=0)
                        coord.jobs[jid] = row
                        coord.job_created_event.set()
                        return self._send(200, {"job_id": jid, "state": "running"})
                if path == "/leases":
                    with coord.lock:
                        if coord.lease_mode == "error_500":
                            return self._send(500, {"error": "simulated lease server error"})
                        lid = coord._new_id("l")
                        if coord.lease_mode == "refused":
                            row = dict(body, id=lid, status="refused", reason=coord.lease_refuse_reason)
                            coord.leases[lid] = row
                            return self._send(200, {"lease_id": lid, "status": "refused",
                                                    "reason": coord.lease_refuse_reason})
                        st = "queued" if coord.lease_mode.startswith("queued_") else "granted"
                        row = dict(body, id=lid, status=st, reason="waiting" if st == "queued" else "granted")
                        coord.leases[lid] = row
                        if st == "queued":
                            coord.lease_queued_event.set()
                        return self._send(200, {"lease_id": lid, "status": st, "reason": row["reason"]})
                if path.startswith("/jobs/") and path.endswith("/progress"):
                    jid = path.split("/")[2]
                    with coord.lock:
                        j = coord.jobs.get(jid)
                        if not j:
                            return self._send(404, {"error": "unknown job"})
                        if "pid" in body:
                            j["pid"] = body["pid"]
                        if "step" in body:
                            j["step"] = body["step"]
                        return self._send(200, {"job_id": jid, "state": j["state"], "desired": j.get("desired", "running")})
                if path.startswith("/jobs/") and path.endswith("/state"):
                    jid = path.split("/")[2]
                    with coord.lock:
                        if coord.fail_job_404_once:
                            coord.fail_job_404_once = False
                            return self._send(404, {"error": "unknown job"})
                        j = coord.jobs.get(jid)
                        if not j:
                            return self._send(404, {"error": "unknown job"})
                        # Mirror core.py: wrapper finished does not clobber paused+exited
                        if body.get("state") == "finished" and body.get("wrapper") and j.get("exited") and j.get("state") in ("paused", "needs_relaunch"):
                            return self._send(200, {"job_id": jid, "state": j["state"], "desired": j.get("desired", "paused")})
                        if "state" in body:
                            j["state"] = body["state"]
                        if "end_reason" in body:
                            j["end_reason"] = body["end_reason"]
                        if body.get("exited"):
                            j["exited"] = 1
                        if "reason" in body:
                            j["reason"] = body["reason"]
                        if body.get("state") == "paused":
                            j["desired"] = "paused"
                        return self._send(200, {"job_id": jid, "state": j["state"], "desired": j.get("desired", "running")})
                return self._send(404, {"error": "not found"})

            def do_DELETE(self):
                path = self.path.split("?", 1)[0]
                with coord.lock:
                    coord.requests.append(("DELETE", path, None))
                if path.startswith("/leases/"):
                    lid = path.split("/")[2]
                    with coord.lock:
                        if lid in coord.leases:
                            coord.leases[lid]["status"] = "released"
                    return self._send(200, {"ok": True})
                if path.startswith("/sessions/"):
                    sid = path.split("/")[2]
                    with coord.lock:
                        if sid in coord.sessions:
                            coord.sessions[sid]["status"] = "ended"
                    return self._send(200, {"ok": True})
                return self._send(404, {"error": "not found"})

        class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    @property
    def url(self):
        host, port = self.server.server_address
        return f"http://{host}:{port}"

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()

    def posts(self, path_prefix):
        with self.lock:
            return [(p, b) for m, p, b in self.requests if m == "POST" and p.startswith(path_prefix)]

    def deletes(self, path_prefix):
        with self.lock:
            return [p for m, p, _ in self.requests if m == "DELETE" and p.startswith(path_prefix)]


def run_cli(coord_url, argv, extra_env=None, timeout=15):
    env = dict(os.environ, MLP_URL=coord_url)
    # Emulate a standalone shell by default. Agent tests opt in explicitly.
    for key in ("CODEX_THREAD_ID", "T3CODE_THREAD_ID", "CLAUDECODE", "GEMINI_CLI"):
        env.pop(key, None)
    env.pop("MLP_SESSION_ID", None)
    env.pop("MLP_JOB_ID", None)
    env.pop("MLP_WHY", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, BIN_MLP] + list(argv),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


class TestRunExplanationsAndCleanup(unittest.TestCase):
    _ENV_KEYS = ("MLP_URL", "MLP_SESSION_ID", "MLP_JOB_ID", "MLP_WHY")

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self._ENV_KEYS}
        for k in self._ENV_KEYS:
            os.environ.pop(k, None)
        self.coord = MockCoordinator().start()

    def tearDown(self):
        self.coord.stop()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_01_why_explain_and_env_var(self):
        # 1) --why + --label
        r = run_cli(self.coord.url, [
            "run", "--label", "Auth unit tests",
            "--why", "Verify JWT refresh flow after middleware cleanup",
            "--", sys.executable, "-c", "print('ok')",
        ])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr.strip(), "")
        job_posts = self.coord.posts("/jobs")
        job_create = [b for p, b in job_posts if p == "/jobs"][-1]
        self.assertEqual(job_create["label"], "Auth unit tests")
        self.assertEqual(job_create["explanation"], "Verify JWT refresh flow after middleware cleanup")

        # 2) --explain alias without --label derives concise label from explanation
        r2 = run_cli(self.coord.url, [
            "run", "--explain", "Benchmark tokenizer throughput. Compares Rust vs Python implementations.",
            "--", sys.executable, "-c", "print('ok')",
        ])
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(r2.stderr.strip(), "")
        job_create2 = [b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]
        self.assertEqual(job_create2["label"], "Benchmark tokenizer throughput")
        self.assertEqual(
            job_create2["explanation"],
            "Benchmark tokenizer throughput. Compares Rust vs Python implementations.",
        )

        # 3) MLP_WHY env var works when --why omitted, and --why overrides MLP_WHY
        r3 = run_cli(
            self.coord.url,
            ["run", "--", sys.executable, "-c", "print('ok')"],
            extra_env={"MLP_WHY": "Validate schema migration on isolated temp database"},
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(r3.stderr.strip(), "")
        job_create3 = [b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]
        self.assertEqual(job_create3["label"], "Validate schema migration on isolated temp database")
        self.assertEqual(job_create3["explanation"], "Validate schema migration on isolated temp database")

        r4 = run_cli(
            self.coord.url,
            ["run", "--why", "Flag explanation wins over env", "--", sys.executable, "-c", "print('ok')"],
            extra_env={"MLP_WHY": "Env explanation should be overridden"},
        )
        self.assertEqual(r4.returncode, 0, r4.stderr)
        job_create4 = [b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]
        self.assertEqual(job_create4["explanation"], "Flag explanation wins over env")

    def test_agents_must_supply_a_distinct_purpose_before_requesting_anything(self):
        for extra, flags in (({"CODEX_THREAD_ID":"agent"}, []), ({"CLAUDECODE":"1"}, []),
                             ({"T3CODE_THREAD_ID":"agent"}, ["--why","running a test"]),
                             ({"CODEX_THREAD_ID":"agent"}, ["--why","Build --output target"]),
                             ({"T3CODE_THREAD_ID":"thread"}, ["--why","Package site."]),
                             ({"GEMINI_CLI":"1"}, ["--why","python build.py --force"]),
                             ({"MLP_SESSION_ID":"s_agent"}, []), ({}, ["--session","s_agent"])):
            result = run_cli(self.coord.url, ["run", "--label", "Package site", *flags, "--", "true"], extra)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("--why", result.stderr)
        self.assertFalse(self.coord.posts("/jobs"))
        self.assertFalse(self.coord.posts("/leases"))
        self.assertFalse(self.coord.posts("/sessions"))
        result = run_cli(self.coord.url, ["run", "--why", "Ensure the site builds before release", "--", "true"],
                         {"CODEX_THREAD_ID":"agent"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.coord.posts("/jobs")[0][1]["label_from_explanation"])

    def test_a_semicolon_in_the_purpose_is_punctuation_and_a_command_list_is_not(self):
        agent = {"CLAUDECODE": "1"}
        for why in ("Runs the compress check; today a 5 second sleep stands in for the 4-core, 2 minute job",
                    "Builds the site; make sure it is fresh before the release"):
            r = run_cli(self.coord.url, ["run", "--label", "Stand-in job", "--why", why, "--", "true"], agent)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual([b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]["explanation"], why)
        n = len(self.coord.posts("/jobs"))
        for why in ("cd web; npm ci", "npm ci; npm run build", "Builds it; python train.py", "sleep 5; echo done",
                    "for f in x; do convert f; done"):
            r = run_cli(self.coord.url, ["run", "--label", "Stand-in job", "--why", why, "--", "true"], agent)
            self.assertEqual(r.returncode, 2, why)
            self.assertIn("not accepted", r.stderr)
        self.assertEqual(len(self.coord.posts("/jobs")), n)

    def test_02_meaningful_label_only_preserved_without_nudge(self):
        r = run_cli(self.coord.url, [
            "run", "--label", "Build dashboard frontend bundle",
            "--", sys.executable, "-c", "print('built')",
        ])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr.strip(), "")
        job_create = [b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]
        self.assertEqual(job_create["label"], "Build dashboard frontend bundle")
        self.assertNotIn("explanation", job_create)

    def test_03_never_echo_raw_cmds_args_paths_or_secrets_and_nudge_agents(self):
        secret = "sk-testsecret1234567890abcdef"
        path = "/Users/alice/private/secret_script.py"
        # Missing label and explanation: must NEVER echo cmd/args/paths/secrets
        r = run_cli(self.coord.url, [
            "run", "--", sys.executable, "-c", "print('ok')", f"--api-key={secret}", path,
        ])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--why", r.stderr)
        self.assertIn("MLP_WHY", r.stderr)

        sess_create = [b for p, b in self.coord.posts("/sessions") if p == "/sessions"][-1]
        job_create = [b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]
        self.assertEqual(job_create["label"], "Managed command")
        self.assertEqual(sess_create["task"], "Managed command")
        self.assertNotIn("explanation", job_create)
        for field in (job_create["label"], sess_create["task"], sess_create["name"]):
            for forbidden in (secret, path, "--api-key", "-c", "print('ok')", os.path.basename(sys.executable)):
                self.assertNotIn(forbidden, field)

        # Raw-command --label is rejected and falls back safely with stderr nudge
        r2 = run_cli(self.coord.url, [
            "run", "--label", f"python3 {path} --token={secret} --epochs=5",
            "--", sys.executable, "-c", "print('ok')",
        ])
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("--why", r2.stderr)
        job_create2 = [b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]
        self.assertEqual(job_create2["label"], "Managed command")
        self.assertNotIn(secret, job_create2["label"])
        self.assertNotIn(path, job_create2["label"])

        # Inadequate 1-word / filler label triggers stderr nudge
        r3 = run_cli(self.coord.url, [
            "run", "--label", "test",
            "--", sys.executable, "-c", "print('ok')",
        ])
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertIn("--why", r3.stderr)

        # Secrets and paths inside --why are scrubbed before sending
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.signaturepart"
        r4 = run_cli(self.coord.url, [
            "run",
            "--label", "Verify API upload flow",
            "--why", f"Check upload of {path} with Bearer {jwt} and api_key={secret}",
            "--", sys.executable, "-c", "print('ok')",
        ])
        self.assertEqual(r4.returncode, 0, r4.stderr)
        job_create4 = [b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]
        expl4 = job_create4["explanation"]
        self.assertNotIn(path, expl4)
        self.assertNotIn(jwt, expl4)
        self.assertNotIn(secret, expl4)
        self.assertIn("[path]", expl4)
        self.assertIn("[secret]", expl4)

        # Raw command stuffed into --why is rejected rather than echoed
        r5 = run_cli(self.coord.url, [
            "run",
            "--why", f"bash -c 'curl -H \"Authorization: Bearer {secret}\" https://example.com && echo done'",
            "--", sys.executable, "-c", "print('ok')",
        ])
        self.assertEqual(r5.returncode, 0, r5.stderr)
        self.assertIn("--why", r5.stderr)
        job_create5 = [b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]
        self.assertEqual(job_create5["label"], "Managed command")
        self.assertNotIn("explanation", job_create5)

    def test_04_standalone_mlp_init_explanation_and_replacement(self):
        with tempfile.TemporaryDirectory(prefix="mlp_client_expl_") as tmp:
            # 1) Standalone init with explicit explanation + meaningful label (no nudge)
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                ctl = mlp_client.init(
                    label="Train ResNet18 on CIFAR-10",
                    explanation="Compare cosine LR schedule against baseline step decay",
                    checkpoint_dir=os.path.join(tmp, "run1"),
                    url=self.coord.url,
                )
                ctl.finish()
            self.assertNotIn("tip:", buf.getvalue())
            j1 = [b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]
            self.assertEqual(j1["label"], "Train ResNet18 on CIFAR-10")
            self.assertEqual(j1["explanation"], "Compare cosine LR schedule against baseline step decay")
            with open(os.path.join(tmp, "run1", mlp_client.JOB_FILE)) as f:
                jf = json.load(f)
            self.assertEqual(jf["explanation"], "Compare cosine LR schedule against baseline step decay")

            # 2) Standalone init with explanation only (derives label) and secret/path scrubbing
            buf2 = io.StringIO()
            with contextlib.redirect_stderr(buf2):
                ctl2 = mlp_client.init(
                    explanation="Evaluate /Users/bob/model.pt with token=sk-secret999999999999",
                    checkpoint_dir=os.path.join(tmp, "run2"),
                    url=self.coord.url,
                )
                ctl2.finish()
            j2 = [b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]
            self.assertNotIn("/Users/bob/model.pt", j2["explanation"])
            self.assertNotIn("sk-secret999999999999", j2["explanation"])
            self.assertIn("[path]", j2["explanation"])
            self.assertIn("[secret]", j2["explanation"])
            self.assertEqual(j2["label"], j2["explanation"])

            # 3) Standalone init with neither label nor explanation -> fallback label + stderr nudge
            buf3 = io.StringIO()
            with contextlib.redirect_stderr(buf3):
                ctl3 = mlp_client.init(checkpoint_dir=os.path.join(tmp, "run3"), url=self.coord.url)
                ctl3.finish()
            j3 = [b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]
            self.assertEqual(j3["label"], "Managed training job")
            self.assertNotIn("explanation", j3)
            self.assertIn("explanation=", buf3.getvalue())

            # 3b) Standalone init with meaningful label-only -> preserved without stderr nudge
            buf3b = io.StringIO()
            with contextlib.redirect_stderr(buf3b):
                ctl3b = mlp_client.init(
                    label="Train ViT small on medical scans",
                    checkpoint_dir=os.path.join(tmp, "run3b"),
                    url=self.coord.url,
                )
                ctl3b.finish()
            self.assertNotIn("tip:", buf3b.getvalue())
            j3b = [b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]
            self.assertEqual(j3b["label"], "Train ViT small on medical scans")
            self.assertNotIn("explanation", j3b)

            # 3c) Standalone init picks up MLP_WHY env var when explanation omitted
            os.environ["MLP_WHY"] = "Verify env explanation pickup in standalone mlp.init"
            try:
                ctl3c = mlp_client.init(checkpoint_dir=os.path.join(tmp, "run3c"), url=self.coord.url)
                ctl3c.finish()
            finally:
                os.environ.pop("MLP_WHY", None)
            j3c = [b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]
            self.assertEqual(j3c["explanation"], "Verify env explanation pickup in standalone mlp.init")

            # 4) Replacement registration after 404 preserves explanation from mlp_job.json
            self.coord.fail_job_404_once = True
            ctl_re = mlp_client.init(
                label="Train ResNet18 on CIFAR-10",
                checkpoint_dir=os.path.join(tmp, "run1"),
                url=self.coord.url,
            )
            ctl_re.finish()
            j_re = [b for p, b in self.coord.posts("/jobs") if p == "/jobs"][-1]
            self.assertEqual(j_re["explanation"], "Compare cosine LR schedule against baseline step decay")

    def test_05_orphan_cleanup_lease_refused_and_lease_error(self):
        with tempfile.TemporaryDirectory(prefix="mlp_refused_") as tmp:
            marker = os.path.join(tmp, "should_not_exist")
            # A) Immediate refusal -> finalized with end_reason="failed", command never spawned
            self.coord.lease_mode = "refused"
            r = run_cli(self.coord.url, [
                "run", "--label", "Test refused lease cleanup",
                "--", sys.executable, "-c", f"open({marker!r}, 'w').write('ran')",
            ])
            self.assertEqual(r.returncode, 1)
            self.assertFalse(os.path.exists(marker))
            jid = list(self.coord.jobs.keys())[-1]
            self.assertEqual(self.coord.jobs[jid]["state"], "finished")
            self.assertEqual(self.coord.jobs[jid]["end_reason"], "failed")
            self.assertTrue(self.coord.deletes("/sessions/"))

            # B) POST /leases HTTP 500 -> job still finalized with end_reason="failed" (no orphan!)
            self.coord.lease_mode = "error_500"
            r2 = run_cli(self.coord.url, [
                "run", "--label", "Test lease server error cleanup",
                "--", sys.executable, "-c", "print('nope')",
            ])
            self.assertNotEqual(r2.returncode, 0)
            jid2 = [k for k in self.coord.jobs if k != jid][-1]
            self.assertEqual(self.coord.jobs[jid2]["state"], "finished")
            self.assertEqual(self.coord.jobs[jid2]["end_reason"], "failed")

    def test_06_orphan_cleanup_queued_lease_disappeared_refused_released(self):
        mod = load_bin_mlp()
        mod.LEASE_POLL_S = 0.05
        old_url = os.environ.get("MLP_URL")
        os.environ["MLP_URL"] = self.coord.url
        try:
            for mode, expected_reason in (
                ("queued_vanish", "cancelled"),
                ("queued_refused", "failed"),
                ("queued_released", "cancelled"),
            ):
                self.coord.lease_mode = mode
                self.coord.lease_poll_count = 0
                self.coord.lease_polls_before_transition = 1
                ns = types.SimpleNamespace(
                    cpu=1.0, ram=1.0, gpu=False, vram=0.0, est=1.0, priority=2,
                    label=f"Queued lease test {mode}", why="Verify queued lease cleanup",
                    name="", session="", tab=None,
                    cmd=[sys.executable, "-c", "raise SystemExit(99)"],
                )
                before_jobs = set(self.coord.jobs.keys())
                buf = io.StringIO()
                with contextlib.redirect_stderr(buf):
                    rc = mod.cmd_run(ns)
                self.assertEqual(rc, 1, (mode, buf.getvalue()))
                new_jids = [k for k in self.coord.jobs if k not in before_jobs]
                self.assertEqual(len(new_jids), 1)
                j = self.coord.jobs[new_jids[0]]
                self.assertEqual(j["state"], "finished", mode)
                self.assertEqual(j["end_reason"], expected_reason, mode)

            # Also verify queued_then_granted spawns cleanly and finishes with end_reason="done"
            self.coord.lease_mode = "queued_then_granted"
            self.coord.lease_poll_count = 0
            self.coord.lease_polls_before_transition = 2
            ns_ok = types.SimpleNamespace(
                cpu=1.0, ram=1.0, gpu=False, vram=0.0, est=1.0, priority=2,
                label="Queued then granted test", why="Verify queued lease runs once granted",
                name="", session="", tab=None,
                cmd=[sys.executable, "-c", "print('granted')"],
            )
            before_jobs = set(self.coord.jobs.keys())
            rc_ok = mod.cmd_run(ns_ok)
            self.assertEqual(rc_ok, 0)
            new_jid_ok = [k for k in self.coord.jobs if k not in before_jobs][0]
            self.assertEqual(self.coord.jobs[new_jid_ok]["state"], "finished")
            self.assertEqual(self.coord.jobs[new_jid_ok]["end_reason"], "done")
        finally:
            if old_url is None:
                os.environ.pop("MLP_URL", None)
            else:
                os.environ["MLP_URL"] = old_url

    def test_07_orphan_cleanup_interrupted_while_waiting_for_lease(self):
        for sig, expected_rc, expected_reason in (
            (signal.SIGINT, 130, "cancelled"),
            (signal.SIGTERM, 143, "stopped"),
        ):
            self.coord.lease_mode = "queued_forever"
            self.coord.lease_queued_event.clear()
            before_jobs = set(self.coord.jobs.keys())
            before_leases = set(self.coord.leases.keys())
            env = dict(os.environ, MLP_URL=self.coord.url)
            env.pop("MLP_SESSION_ID", None)
            env.pop("MLP_JOB_ID", None)
            p = subprocess.Popen(
                [sys.executable, BIN_MLP, "run", "--label", "Wait interrupt test",
                 "--why", "Verify clean job/lease teardown on wait interrupt",
                 "--", sys.executable, "-c", "print('should not run')"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertTrue(self.coord.lease_queued_event.wait(timeout=5.0), "lease never queued")
                time.sleep(0.05)
                t0 = time.monotonic()
                p.send_signal(sig)
                out, err = p.communicate(timeout=5.0)
                took = time.monotonic() - t0
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=2)
            self.assertEqual(p.returncode, expected_rc, (sig, p.returncode, out, err))
            self.assertLess(took, 1.5, f"interrupted wait took too long ({took:.2f}s)")
            self.assertNotIn("should not run", out)
            new_jids = [k for k in self.coord.jobs if k not in before_jobs]
            new_lids = [k for k in self.coord.leases if k not in before_leases]
            self.assertEqual(len(new_jids), 1)
            self.assertEqual(self.coord.jobs[new_jids[0]]["state"], "finished")
            self.assertEqual(self.coord.jobs[new_jids[0]]["end_reason"], expected_reason)
            self.assertEqual(self.coord.leases[new_lids[0]]["status"], "released")

    def test_08_orphan_cleanup_spawn_failure(self):
        missing = "/nonexistent_dir_mlp_test/missing_binary_xyz"
        r = run_cli(self.coord.url, [
            "run", "--label", "Spawn failure cleanup test",
            "--why", "Verify missing binary finishes job and releases lease",
            "--", missing,
        ])
        self.assertEqual(r.returncode, 127)
        self.assertNotIn(missing, r.stderr)
        jid = list(self.coord.jobs.keys())[-1]
        lid = list(self.coord.leases.keys())[-1]
        self.assertEqual(self.coord.jobs[jid]["state"], "finished")
        self.assertEqual(self.coord.jobs[jid]["end_reason"], "failed")
        self.assertEqual(self.coord.leases[lid]["status"], "released")

    def test_09_never_mark_finished_or_release_still_live_process(self):
        # Subcase A: Wrapper exits early (simulated exception in proc.wait) while child is STILL alive
        mod = load_bin_mlp()
        old_url = os.environ.get("MLP_URL")
        os.environ["MLP_URL"] = self.coord.url
        live_proc_box = []
        orig_popen = mod.subprocess.Popen

        class RaisingWaitPopen:
            def __init__(self, real_proc):
                self._p = real_proc
                self.pid = real_proc.pid

            def poll(self):
                return self._p.poll()

            def wait(self):
                raise RuntimeError("simulated early wrapper crash while child still live")

        def fake_popen(cmd, *a, **kw):
            real = orig_popen(cmd, *a, **kw)
            if isinstance(cmd, list) and cmd and str(cmd[0]).endswith(("caffeinate", "systemd-inhibit")):
                return real
            live_proc_box.append(real)
            return RaisingWaitPopen(real)

        before_jobs = set(self.coord.jobs.keys())
        before_leases = set(self.coord.leases.keys())
        before_sessions = set(self.coord.sessions.keys())
        try:
            mod.subprocess.Popen = fake_popen
            ns = types.SimpleNamespace(
                cpu=1.0, ram=1.0, gpu=False, vram=0.0, est=1.0, priority=2,
                label="Early wrapper crash test", why="Verify live child is never finalized or released",
                name="", session="", tab=None,
                cmd=[sys.executable, "-c", "import time; time.sleep(30)"],
            )
            with self.assertRaises(RuntimeError):
                mod.cmd_run(ns)
            self.assertEqual(len(live_proc_box), 1)
            self.assertIsNone(live_proc_box[0].poll())
            new_jid = [k for k in self.coord.jobs if k not in before_jobs][0]
            new_lid = [k for k in self.coord.leases if k not in before_leases][0]
            new_sid = [k for k in self.coord.sessions if k not in before_sessions][0]
            # Must STILL be running / granted / active!
            self.assertEqual(self.coord.jobs[new_jid]["state"], "running")
            self.assertEqual(self.coord.leases[new_lid]["status"], "granted")
            self.assertEqual(self.coord.sessions[new_sid]["status"], "active")
            self.assertEqual(self.coord.posts(f"/jobs/{new_jid}/state"), [])
            self.assertEqual(self.coord.deletes(f"/leases/{new_lid}"), [])
            self.assertEqual(self.coord.deletes(f"/sessions/{new_sid}"), [])
        finally:
            mod.subprocess.Popen = orig_popen
            if old_url is None:
                os.environ.pop("MLP_URL", None)
            else:
                os.environ["MLP_URL"] = old_url
            for p in live_proc_box:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    p.wait(timeout=2)
                except Exception:
                    pass

        # Subcase B: Direct child exits, leaving a live grandchild in its process group
        before_jobs = set(self.coord.jobs.keys())
        before_leases = set(self.coord.leases.keys())
        grandchild_pid = None
        with tempfile.TemporaryDirectory(prefix="mlp_pgid_") as tmp:
            pidfile = os.path.join(tmp, "grandchild.pid")
            spawn_code = (
                "import subprocess, sys\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                f"open({pidfile!r}, 'w').write(str(p.pid))\n"
            )
            try:
                r = run_cli(self.coord.url, [
                    "run", "--label", "Surviving group worker test",
                    "--why", "Verify live process group keeps job and lease active",
                    "--", sys.executable, "-c", spawn_code,
                ])
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("still alive", r.stderr)
                with open(pidfile) as pf:
                    grandchild_pid = int(pf.read().strip())
                new_jid = [k for k in self.coord.jobs if k not in before_jobs][0]
                new_lid = [k for k in self.coord.leases if k not in before_leases][0]
                self.assertEqual(self.coord.jobs[new_jid]["state"], "running")
                self.assertEqual(self.coord.leases[new_lid]["status"], "granted")
                self.assertEqual(self.coord.posts(f"/jobs/{new_jid}/state"), [])
                self.assertEqual(self.coord.deletes(f"/leases/{new_lid}"), [])
            finally:
                if grandchild_pid:
                    try:
                        os.kill(grandchild_pid, signal.SIGKILL)
                    except OSError:
                        pass

    def test_10_exit_reasons_signal_forwarding_and_user_holds(self):
        # A) Non-zero failure exit -> end_reason="failed", exit code preserved
        r_fail = run_cli(self.coord.url, [
            "run", "--label", "Failing command test", "--why", "Verify non-zero exit reports failed",
            "--", sys.executable, "-c", "raise SystemExit(7)",
        ])
        self.assertEqual(r_fail.returncode, 7)
        jid_fail = list(self.coord.jobs.keys())[-1]
        self.assertEqual(self.coord.jobs[jid_fail]["end_reason"], "failed")

        # B) Forwarded SIGTERM kills child -> end_reason="stopped", exit 143; SIGINT -> "cancelled", exit 130
        for sig, expected_rc, expected_reason in (
            (signal.SIGTERM, 143, "stopped"),
            (signal.SIGINT, 130, "cancelled"),
        ):
            with tempfile.TemporaryDirectory(prefix="mlp_sig_") as tmp:
                ready = os.path.join(tmp, "ready")
                env = dict(os.environ, MLP_URL=self.coord.url)
                env.pop("MLP_SESSION_ID", None)
                env.pop("MLP_JOB_ID", None)
                p = subprocess.Popen(
                    [sys.executable, BIN_MLP, "run", "--label", "Signal forward test",
                     "--why", "Verify signals forward to child process group with accurate end reason",
                     "--", sys.executable, "-c",
                     f"import signal, time; signal.signal(signal.SIGINT, signal.SIG_DFL); open({ready!r}, 'w').write('1'); time.sleep(30)"],
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                try:
                    for _ in range(100):
                        if os.path.exists(ready):
                            break
                        time.sleep(0.05)
                    self.assertTrue(os.path.exists(ready))
                    p.send_signal(sig)
                    p.communicate(timeout=5)
                finally:
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=2)
                self.assertEqual(p.returncode, expected_rc, sig)
                jid_sig = list(self.coord.jobs.keys())[-1]
                self.assertEqual(self.coord.jobs[jid_sig]["state"], "finished")
                self.assertEqual(self.coord.jobs[jid_sig]["end_reason"], expected_reason)

        # C) Hybrid cooperative child catches SIGTERM, saves checkpoint, reports paused+exited -> wrapper preserves user hold!
        with tempfile.TemporaryDirectory(prefix="mlp_hold_") as tmp:
            ready = os.path.join(tmp, "ready")
            saved = os.path.join(tmp, "saved")
            coop_code = (
                "import json, os, signal, sys, time, urllib.request\n"
                "def on_term(*a):\n"
                f"    open({saved!r}, 'w').write('ckpt')\n"
                "    url = os.environ['MLP_URL'] + '/jobs/' + os.environ['MLP_JOB_ID'] + '/state'\n"
                "    req = urllib.request.Request(url, data=json.dumps({'state':'paused','reason':'user','exited':True}).encode(),\n"
                "                                 method='POST', headers={'Content-Type':'application/json'})\n"
                "    urllib.request.urlopen(req, timeout=5).read()\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, on_term)\n"
                f"open({ready!r}, 'w').write('1')\n"
                "time.sleep(30)\n"
            )
            env = dict(os.environ, MLP_URL=self.coord.url)
            env.pop("MLP_SESSION_ID", None)
            env.pop("MLP_JOB_ID", None)
            p = subprocess.Popen(
                [sys.executable, BIN_MLP, "run", "--label", "Cooperative checkpoint hold test",
                 "--why", "Verify wrapper preserves paused user hold after checkpoint save",
                 "--", sys.executable, "-c", coop_code],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                for _ in range(100):
                    if os.path.exists(ready):
                        break
                    time.sleep(0.05)
                self.assertTrue(os.path.exists(ready))
                p.send_signal(signal.SIGTERM)
                p.communicate(timeout=5)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=2)
            self.assertEqual(p.returncode, 0)
            self.assertTrue(os.path.exists(saved))
            jid_hold = list(self.coord.jobs.keys())[-1]
            self.assertEqual(self.coord.jobs[jid_hold]["state"], "paused")
            state_posts = self.coord.posts(f"/jobs/{jid_hold}/state")
            self.assertTrue(any(b.get("wrapper") is True for _, b in state_posts))

    def test_11_status_skips_archived_distinguishes_waiting_and_shows_explanations(self):
        secret = "sk-statussecret1234567890abcd"
        path = "/Users/alice/secret/job.py"
        self.coord.state_override = {
            "mac": {"cpu_pct": 18, "cores": 10, "ram_available_gb": 22.5, "ram_total_gb": 64.0,
                    "swap_used_mb": 0, "fans": [{"rpm": 2100}]},
            "cpu_cap": {"limit_pct": 0, "active": False, "duty": 1.0},
            "heat": {"limit_rpm": 0, "status": "ok", "level": 0},
            "leases": [
                {"id": "l_run", "job_id": "j_run", "status": "granted", "cpu_cores": 2, "ram_gb": 4},
                {"id": "l_wait", "job_id": "j_wait", "status": "queued", "cpu_cores": 2, "ram_gb": 4},
                {"id": "l_arch", "job_id": "j_arch", "status": "granted", "cpu_cores": 1, "ram_gb": 1},
            ],
            "queue": [
                {"id": "l_wait", "job_id": "j_wait", "status": "queued", "position": 1},
            ],
            "jobs": [
                {
                    "id": "j_arch", "state": "running", "pid": 999, "archived_at": 1700000000.0,
                    "label": "Archived job must stay hidden",
                    "explanation": "Should never appear in status",
                },
                {
                    "id": "j_done", "state": "finished", "pid": None,
                    "label": "Finished job must stay hidden",
                },
                {
                    "id": "j_run", "state": "running", "pid": 1234, "archived_at": None,
                    "label": "Train ResNet18 on CIFAR-10",
                    "explanation": "Testing cosine LR schedule on 50k training images",
                },
                {
                    "id": "j_wait", "state": "running", "pid": None, "archived_at": None,
                    "label": "Evaluate validation checkpoints",
                    "explanation": "Measure accuracy after epoch 5 once RAM frees up",
                },
                {
                    "id": "j_legacy", "state": "running", "pid": 4321, "archived_at": None,
                    "label": f"python3 {path} --api-key={secret}",
                    "explanation": f"Check {path} with token={secret}",
                },
            ],
        }
        r = run_cli(self.coord.url, ["status"])
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        self.assertNotIn("j_arch", out)
        self.assertNotIn("Archived job must stay hidden", out)
        self.assertNotIn("j_done", out)
        self.assertIn("Leases: 1 running, 1 waiting", out)
        self.assertIn("Active jobs (3):", out)
        self.assertIn("CPU cap: off |", out)

        lines = out.splitlines()
        run_line = next(l for l in lines if "j_run" in l)
        wait_line = next(l for l in lines if "j_wait" in l)
        legacy_line = next(l for l in lines if "j_legacy" in l)

        self.assertIn("running", run_line)
        self.assertIn("lease running", run_line)
        self.assertIn("why: Testing cosine LR schedule on 50k training images", out)

        self.assertIn("waiting", wait_line)
        self.assertIn("lease waiting #1", wait_line)
        self.assertNotIn("  running ", wait_line)
        self.assertIn("why: Measure accuracy after epoch 5 once RAM frees up", out)

        # Legacy raw command/path/secret must never be echoed in status
        self.assertIn("Managed command", legacy_line)
        self.assertNotIn(secret, out)
        self.assertNotIn(path, out)
        self.assertNotIn("--api-key", out)


    def test_12_retry_queue_poll_after_short_outage_without_reapplying(self):
        mod = load_bin_mlp()
        mod.LEASE_POLL_S = 0.02
        os.environ["MLP_URL"] = self.coord.url
        self.coord.lease_mode = "queued_then_granted"
        send = mod.api
        errors = []

        def send_with_outage(method, path, *args, **kwargs):
            if method == "GET" and path == "/leases" and not errors:
                errors.append(1)
                raise ConnectionRefusedError("restarting")
            return send(method, path, *args, **kwargs)
        mod.api = send_with_outage
        args = types.SimpleNamespace(cpu=1.0, ram=1.0, gpu=False, vram=0.0, est=1.0, priority=2,
                                    label="Recovery test", why="Check that waiting jobs recover.",
                                    name="", session="", tab=None, cmd=[sys.executable, "-c", "pass"])
        self.assertEqual(mod.cmd_run(args), 0)
        self.assertTrue(errors)
        self.assertEqual(len(self.coord.leases), 1)
        self.assertEqual(next(iter(self.coord.jobs.values()))["end_reason"], "done")

    def test_registration_retries_the_same_process_without_resetting_progress(self):
        from unittest.mock import patch, Mock
        mod = load_bin_mlp()
        proc = Mock(pid=456789)
        proc.poll.return_value = None
        with patch.object(mod, "api", side_effect=[ConnectionRefusedError(), {}]) as send, \
                patch.object(mod.time, "sleep"):
            mod._register_worker("j_same", proc)
            self.assertEqual(send.call_count, 2)
            for c in send.call_args_list:
                self.assertEqual(c.args[:2], ("POST","/jobs/j_same/progress"))
                self.assertEqual(c.args[2]["pid"], proc.pid)
                self.assertNotIn("step", c.args[2])
        proc.poll.return_value = 0
        with patch.object(mod, "api", side_effect=ConnectionRefusedError()) as send:
            mod._register_worker("j_gone", proc)
            self.assertEqual(send.call_count, 1)

    def test_13_a_missing_coordinator_never_runs_an_untracked_command(self):
        from unittest.mock import patch
        mod = load_bin_mlp()
        args = types.SimpleNamespace(label="Tracking", why="Require a lease before starting work.", cmd=["untracked"])
        with patch.object(mod, "ensure_up", return_value=False), patch.object(mod.subprocess, "Popen") as start:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(mod.cmd_run(args), 1)
            start.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
