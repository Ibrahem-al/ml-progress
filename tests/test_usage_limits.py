"""CPU/GPU limits with synthetic readings, a private database and our own inert process groups."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix="mlp-limit-tests-")
os.environ.update(MLP_HOME=HOME.name, MLP_PORT="7798", MLP_DB=str(Path(HOME.name)/"isolated.db"))
for key in list(os.environ):
    if key.startswith("MLP_ALLOW_"):
        os.environ.pop(key)

from coordinator import core, sysmon  # noqa: E402
from coordinator.db import DB  # noqa: E402


class UsageLimits(unittest.TestCase):
    def setUp(self):
        assert core.ISOLATED
        self.home = tempfile.TemporaryDirectory(dir=HOME.name)
        self.addCleanup(self.home.cleanup)
        self.path = str(Path(self.home.name)/"state.db")
        self.processes = []
        self.addCleanup(self.cleanup_processes)
        self.c = core.Core(DB(self.path))
        self.addCleanup(self.c.db.conn.close)
        self.addCleanup(self.c.heat_shutdown)
        self.c.mac.update(ram_total_gb=64, ram_available_gb=56, cores=12,
                          cpu_pct=8, gpu_pct=0, swap_used_mb=0, pressure="normal")
        self.c.update_settings({"throttle_agent_children": False})
        self.sid = self.c.register_session({"name": "Usage test", "private": True})["session_id"]
        self.t = time.time()

    def cleanup_processes(self):
        for p in self.processes:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=2)

    def worker(self, gpu=True, owned=True, expected="granted"):
        p = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
        self.processes.append(p)
        jid = self.c.create_job({"session_id": self.sid, "label": "Control fixture",
                                 "explanation": "Verify that only the selected worker is slowed.",
                                 "backend": "mac", "pid": p.pid, "self_pid": owned, "self_pgid": owned})["job_id"]
        lease = self.c.request_lease({"session_id": self.sid, "job_id": jid, "gpu": gpu, "ram_gb": 0.1})
        self.assertEqual(lease["status"], expected, lease)
        return jid, p.pid, lease["lease_id"]

    def tick(self, gpu, offset=0, cpu=8, age=0):
        self.c.mac.update(cpu_pct=cpu, gpu_pct=gpu, ts=self.t+offset-age)
        self.c.heat_tick(self.t+offset)

    def check_stopped(self, pid, expected):
        end = time.monotonic()+1.0
        while time.monotonic() < end:
            if (psutil.Process(pid).status() == psutil.STATUS_STOPPED) == expected:
                return
            time.sleep(.01)
        self.fail("Expected stopped=%s for %s" % (expected, pid))

    def test_settings_persist_and_stay_private(self):
        self.assertFalse(self.c.throttle_active())
        self.c.update_settings({"cpu_cap_pct": 95, "gpu_cap_pct": 10})
        self.assertTrue(self.c.throttle_active())
        reboot = core.Core(DB(self.path))
        self.addCleanup(reboot.db.conn.close)
        self.assertEqual((reboot.cpu_cap["limit_pct"], reboot.gpu_cap["limit_pct"]), (95, 10))
        self.assertEqual(reboot.heartbeat(self.sid, {})["gpu_cap"]["limit_pct"], 10)
        self.assertNotIn("gpu_cap", json.dumps(reboot.public_snapshot()))

    def test_gpu_does_not_touch_cpu_jobs_or_external_guard(self):
        gpu, gp, _ = self.worker()
        cpu, cp, _ = self.worker(gpu=False)
        cloud = self.c.create_job({"backend": "colab", "session_id": self.sid,
                                   "label": "Cloud work", "explanation": "Check that cloud jobs are excluded."})["job_id"]
        self.c.update_settings({"gpu_cap_pct": 45})
        self.tick(90)
        self.assertEqual(self.c.gpu_cap["slowed_jobs"], 1)
        self.assertEqual(self.c.throttle_plan[0], .5)
        self.assertGreater(self.c.throttle_of(gpu), 1)
        self.assertEqual(self.c.throttle_of(cpu), 0)
        self.assertEqual(self.c.throttle_of(cloud), 0)
        self.assertEqual(self.c.job_view(self.c.job(gpu))["throttle_reasons"], ["GPU"])
        self.assertNotIn("throttle_reasons", json.dumps(self.c.public_snapshot()))
        self.assertFalse(self.c._tier3)
        intervals = []
        def observe(duration):
            intervals.append(duration)
            self.check_stopped(gp, len(intervals)==1)
            self.check_stopped(cp, False)
        self.assertTrue(self.c.throttle_cycle(sleep=observe))
        self.assertEqual(intervals, [1, 1])
        self.assertFalse(self.c._stopped_now)

    def test_independent_cpu_gpu_and_agent_child_duties(self):
        gpu, gp, _ = self.worker()
        cpu, cp, _ = self.worker(gpu=False)
        self.c.update_settings({"gpu_cap_pct": 20})
        self.tick(100)
        self.c.cpu_cap.update(active=True, limit_pct=30, duty=.35)
        self.c._throttle_sync(self.t+1)
        self.assertEqual(self.c.throttle_reasons(gpu), ["CPU","GPU"])
        self.assertEqual(self.c.throttle_reasons(cpu), ["CPU"])
        self.assertEqual(self.c.throttle_plan[::2], (.2, .35))
        child = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
        self.processes.append(child)
        self.c._tier3[(child.pid, core.proc_started(child.pid))] = {"duty": True}
        self.c._throttle_plan()
        self.assertEqual(self.c.throttle_plan[::2], (.2, .35, .5))
        elapsed = []
        def observe(duration):
            elapsed.append(duration)
            self.c._continue_leftovers()
            self.check_stopped(gp, len(elapsed)<=3)
            self.check_stopped(cp, len(elapsed)<=2)
            self.check_stopped(child.pid, len(elapsed)==1)
        self.c.throttle_cycle(sleep=observe)
        for got, target in zip(elapsed, [1, .3, .3, .4]):
            self.assertAlmostEqual(got, target)
        self.assertEqual(len(elapsed), 4)
        self.assertFalse(self.c._stopped_now)

    def test_stricter_cpu_or_fan_target_wins(self):
        gpu, _, _ = self.worker()
        cpu, _, _ = self.worker(gpu=False)
        self.c.update_settings({"cpu_cap_pct":30, "gpu_cap_pct":50})
        self.tick(80, cpu=95)
        self.assertEqual(self.c.throttle_plan[::2], (core.CPU_DUTY_FLOOR,))
        self.assertEqual(set(self.c._throttled), {gpu, cpu})
        self.c.update_settings({"cpu_cap_pct":0})
        self.tick(80, 1)
        self.assertEqual(set(self.c._throttled), {gpu})
        self.c.heat["level"] = 3
        self.c._throttle_sync(self.t+2)
        self.assertEqual(self.c.throttle_plan[::2], (.5,))
        self.assertEqual(self.c.throttle_reasons(gpu), ["fans","GPU"])
        self.c.update_settings({"gpu_cap_pct":0})
        self.c._throttle_sync(self.t+3)
        self.assertEqual(self.c.throttle_plan[::2], (.5,))
        self.assertEqual(self.c.throttle_reasons(gpu), ["fans"])

    def test_missing_or_stale_gpu_reading_releases_only_gpu_limit(self):
        gpu, _, _ = self.worker()
        self.c.update_settings({"gpu_cap_pct":50})
        for i, invalid in enumerate((None, -1, 101, "80", True, float("nan"))):
            self.tick(96, i*2)
            self.assertTrue(self.c.throttle_plan)
            self.tick(invalid, i*2+1)
            self.assertIsNone(self.c.throttle_plan)
            self.assertIn("unavailable", self.c.gpu_cap["action"])
            self.assertEqual(self.c.gpu_cap["limit_pct"], 50)
        self.tick(95, 20)
        self.tick(95, 27, age=7)
        self.assertFalse(self.c.throttle_plan)
        self.c.update_settings({"cpu_cap_pct":30})
        self.tick(None, 30, cpu=85)
        self.assertEqual(self.c.throttle_reasons(gpu), ["CPU"])
        self.assertTrue(self.c.throttle_plan)

    def test_missing_authority_is_untouched(self):
        self.c.update_settings({"mac_gpu_slots": 2, "gpu_cap_pct": 30})
        self.worker(owned=False)
        self.tick(100)
        self.assertFalse(self.c._throttled)
        self.assertIsNone(self.c.throttle_plan)
        self.assertTrue(self.c.gpu_cap["unreachable"])
        self.assertIn("safely", self.c.gpu_cap["action"])
        self.assertEqual(self.c.gpu_cap["slowed_jobs"], 0)

    def test_queued_and_released_jobs_not_targeted(self):
        a, _, lid = self.worker()
        b, _, _ = self.worker(expected="queued")
        self.c.update_settings({"gpu_cap_pct": 45})
        self.tick(100)
        self.assertEqual(set(self.c._throttled), {a})
        self.c.release_lease(lid)
        self.tick(90, 1)
        self.assertEqual(set(self.c._throttled), {b})
        self.assertAlmostEqual(self.c.gpu_cap["duty"], .5)

    def test_manual_pause_in_middle_of_slice_wins(self):
        jid, pid, _ = self.worker()
        self.c.update_settings({"gpu_cap_pct": 40})
        self.tick(80)
        def pause(_):
            if jid not in self.c._frozen:
                self.check_stopped(pid, True)
                self.c.request_pause(jid)
        self.c.throttle_cycle(sleep=pause)
        self.assertEqual(self.c.job(jid)["state"], "paused")
        self.check_stopped(pid, True)
        self.c.update_settings({"gpu_cap_pct":0})
        self.tick(100, 2)
        self.check_stopped(pid, True)
        self.c.request_resume(jid)
        self.check_stopped(pid, False)
        self.assertFalse(self.c._stopped_now)

    def test_disable_during_slice_releases_worker(self):
        _, pid, _ = self.worker()
        self.c.update_settings({"gpu_cap_pct": 33})
        self.tick(89)
        def clear(_):
            if self.c.gpu_cap["limit_pct"]:
                self.check_stopped(pid, True)
                self.c.update_settings({"gpu_cap_pct":0})
                self.tick(89,1)
                self.check_stopped(pid, False)
        self.c.throttle_cycle(sleep=clear)
        self.assertFalse(self.c.throttle_active())
        self.assertFalse(self.c.throttle_plan)
        self.assertEqual(self.c.gpu_cap["duty"], 1)

    def test_unmanaged_load_does_not_stop_cpu_only_worker(self):
        self.worker(gpu=False)
        self.c.update_settings({"gpu_cap_pct": 30})
        self.tick(94)
        self.assertTrue(self.c.gpu_cap["unreachable"])
        self.assertEqual(self.c.gpu_cap["jobs"], 0)
        self.assertFalse(self.c.gpu_cap["active"])
        self.assertFalse(self.c.throttle_plan)
        self.assertFalse(self.c._throttled)

    def test_smoothing_recovery_and_duty_floor(self):
        self.worker()
        self.c.update_settings({"gpu_cap_pct": 50})
        self.tick(100)
        for i in range(1,4):
            self.tick(100, i)
            self.assertEqual(self.c.gpu_cap["duty"], .5)
        for i in range(4,10):
            self.tick(100, i)
        self.assertEqual(self.c.gpu_cap["duty"], core.CPU_DUTY_FLOOR)
        self.assertTrue(self.c.gpu_cap["unreachable"])
        for i in range(10,14):
            self.tick(0, i)
        self.assertEqual(self.c.gpu_cap["duty"], .3)
        for i in range(14,51):
            self.tick(0, i)
        self.assertEqual(self.c.gpu_cap["duty"], 1)
        self.assertFalse(self.c.gpu_cap["active"])
        self.assertFalse(self.c._throttled)

    def test_sleep_watchdog_and_error_paths(self):
        _, pid, _ = self.worker()
        self.c.update_settings({"gpu_cap_pct": 30})
        with patch.object(self.c, "_watchdog_sync", return_value=False):
            self.tick(90)
            self.assertFalse(self.c.throttle_plan)
            self.assertEqual(self.c.gpu_cap["slowed_jobs"], 0)
        self.c.heat_live = True
        self.tick(80, 1)
        self.assertIsNotNone(self.c.throttle_plan)
        self.assertIsNotNone(self.c._wd)
        def fail(_):
            self.check_stopped(pid, True)
            raise RuntimeError("test interruption")
        with self.assertRaisesRegex(RuntimeError, "test interruption"):
            self.c.throttle_cycle(sleep=fail)
        self.check_stopped(pid, False)
        self.c.mac_awake = False
        self.tick(80, 2)
        self.assertFalse(self.c.throttle_plan)
        self.assertFalse(self.c._throttled)
        self.assertFalse(self.c.gpu_cap["active"])

    def test_gpu_reading_cache_is_bypassed_only_when_armed(self):
        with patch.object(sysmon, "gpu_pct", return_value=53) as gpu:
            self.assertEqual(sysmon.sample()["gpu_pct"], 53)
            gpu.assert_called_once_with(max_age=6.0)
            self.assertEqual(sysmon.sample(gpu_fast=True)["gpu_pct"], 53)
            gpu.assert_called_with(max_age=0.0)

    def test_isolated_controller_with_live_watchdog_never_scans_unrelated_agents(self):
        self.c.heat_live = True
        self.c.update_settings({"cpu_cap_pct": 30, "throttle_agent_children": True, "throttle_agent_duty": True})
        self.worker(gpu=False)
        with patch.object(core, "discover_agent_children") as discover:
            self.tick(80, cpu=90)
            discover.assert_not_called()
            self.assertTrue(self.c.throttle_plan)
            self.assertFalse(self.c._tier3)

    def test_external_pause_survives_a_limit_change(self):
        _, pid, _ = self.worker()
        os.kill(pid, signal.SIGSTOP)
        self.check_stopped(pid, True)
        try:
            self.c.update_settings({"gpu_cap_pct": 25})
            self.tick(95)
            self.assertFalse(self.c.throttle_plan)
            self.assertFalse(self.c._stopped_now)
            self.c.update_settings({"gpu_cap_pct": 0})
            self.tick(95, 1)
            self.check_stopped(pid, True)
        finally:
            os.kill(pid, signal.SIGCONT)

    def test_live_watchdog_must_know_the_specific_target(self):
        _, pid, _ = self.worker()
        self.c.heat_live = True
        self.c.update_settings({"gpu_cap_pct": 35})
        self.tick(80)
        sig = self.c._wd_sig
        self.assertIsNone(self.c._wd.poll())
        # Model the instant after a plan changed, before the watchdog knows the new worker.
        with patch.object(self.c, "_wd_sig", ((),) + sig[1:]):
            self.assertTrue(self.c.throttle_cycle(sleep=lambda _: self.check_stopped(pid, False)))
        self.assertFalse(self.c._stopped_now)
        self.assertTrue(self.c.throttle_plan)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        HOME.cleanup()
