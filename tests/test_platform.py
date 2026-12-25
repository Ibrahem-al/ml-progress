"""End to end on this system (Windows, macOS or Linux), with real processes: what `mlp doctor` checks, and what is
different in each operating system. Starts its own coordinator on a free port with a temporary data folder; the one
you use is not touched.   venv/bin/python tests/test_platform.py [name ...]"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import psutil

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
WINDOWS = os.name == "nt"
PY = sys.executable
MLP = [PY, os.path.join(ROOT, "bin", "mlp")]
TMP = tempfile.mkdtemp(prefix="mlp test ")             # (with a space on purpose)
with socket.socket() as _s:
    _s.bind(("127.0.0.1", 0))
    PORT = _s.getsockname()[1]
for k in ("MLP_JOB_ID", "MLP_SESSION_ID", "MLP_WHY"):
    os.environ.pop(k, None)
os.environ.update(MLP_PORT=str(PORT), MLP_HOME=os.path.join(TMP, "data"), MLP_URL="http://127.0.0.1:%d" % PORT,
                  PYTHONIOENCODING="utf-8")
from coordinator import ctl, oslayer  # noqa: E402

TICK = "import sys, time\nwhile 1:\n open(sys.argv[1], 'a').write('x'); time.sleep(0.05)\n"
BUSY = "import time\ne = time.time() + float(__import__('sys').argv[1])\nwhile time.time() < e: pass\n"
# a parent that starts a child of its own and then only waits: both have to be frozen and ended together
TREE = "import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', %r, sys.argv[1]]).wait()\n" % TICK


def until(what, seconds=15.0):
    end = time.time() + seconds
    while time.time() < end:
        if what():
            return True
        time.sleep(0.1)
    return False


def alive(pid):
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def size(path):
    return os.path.getsize(path) if os.path.exists(path) else 0


def moves(path, seconds=1.0):
    a = size(path)
    time.sleep(seconds)
    return size(path) > a


def job(label):
    for j in ctl.request("GET", "/state")[1]["jobs"]:
        if j.get("label") == label and j.get("state") != "finished":
            return j
    return None


class Run(object):
    """`mlp run` of a small program under a label, ended at the end of the test."""

    def __init__(self, label, code, *args, **opt):
        self.label, self.file = label, os.path.join(TMP, label.replace(" ", "-") + ".ticks")
        self.p = subprocess.Popen(MLP + ["run", "--cpu", str(opt.get("cpu", 0.5)), "--ram", "0.2", "--label", label, "--why",
                                         "Tests the coordinator on this system", "--", PY, "-c", code] + (list(args) or [self.file]),
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def __enter__(self):
        assert until(lambda: (job(self.label) or {}).get("pid"), 40), "the job did not start: %s" % (
            self.p.stdout.read() if self.p.poll() is not None else "still waiting")
        self.id, self.pid = job(self.label)["id"], job(self.label)["pid"]
        return self

    def __exit__(self, *_a):
        try:
            self.do("stop")             # (Cancel reaches `mlp run` with its next heartbeat, up to 20 s later)
        except OSError:
            pass
        try:
            self.p.wait(15)
        except subprocess.TimeoutExpired:
            self.p.kill()

    def do(self, action):
        return ctl.request("POST", "/jobs/%s/%s" % (self.id, action), {})


# ----------------------------------------------------------------------------------------------------------------
def test_doctor():
    assert ctl.doctor() == 0


def test_whole_tree_is_paused_and_stopped():
    with Run("Tree job", TREE) as r:
        assert until(lambda: size(r.file) > 3), "the grandchild did not start"
        r.do("pause")
        assert until(lambda: not moves(r.file, 0.5), 10), "the grandchild goes on although the job is paused"
        r.do("resume")
        assert until(lambda: moves(r.file, 0.5), 10), "the grandchild was not continued"
        pids = oslayer.win32.group_pids(r.pid) if WINDOWS else [p.pid for p in psutil.process_iter() if _pgid(p.pid) == r.pid]
        assert len(pids) >= 2, pids
        r.do("stop")
        r.p.wait(30)
        assert until(lambda: not any(alive(p) for p in pids), 10), "something of the job is left"


def _pgid(pid):
    try:
        return os.getpgid(pid)
    except OSError:
        return None


def test_a_paused_job_can_be_cancelled():
    with Run("Paused then cancelled", TICK) as r:
        until(lambda: size(r.file) > 3)
        r.do("pause")
        until(lambda: not moves(r.file, 0.4), 10)
        r.do("cancel")
        r.p.wait(40)
        assert until(lambda: not alive(r.pid), 5)


def test_a_crash_of_the_coordinator_leaves_nothing_frozen():
    """Its watchdog continues what was frozen, and the next coordinator finds the running job again."""
    with Run("Survivor", TICK) as r:
        until(lambda: size(r.file) > 3)
        ctl.request("PUT", "/settings", {"cpu_cap_pct": 10})            # slows the job by stopping it again and again
        busy = [subprocess.Popen([PY, "-c", BUSY, "25"]) for _ in range(max(1, (os.cpu_count() or 2) // 2))]
        try:
            assert until(lambda: (ctl.request("GET", "/state")[1].get("cpu_cap") or {}).get("active"), 25), "the cap did not act"
            time.sleep(1.0)
        finally:
            for b in busy:
                b.kill()
        psutil.Process(ctl.running_pid()).kill()
        assert until(lambda: moves(r.file, 0.5), 10), "the job stayed frozen after the crash"
        assert ctl.start(), "it did not start again"
        ctl.request("PUT", "/settings", {"cpu_cap_pct": 0})
        assert until(lambda: (job("Survivor") or {}).get("state") == "running", 30), job("Survivor")
        assert moves(r.file)


def test_the_cpu_cap_slows_a_job():
    n = max(1, (os.cpu_count() or 2) - 1)
    code = "import subprocess, sys\nps = [subprocess.Popen([sys.executable, '-c', %r, '60']) for _ in range(%d)]\nfor p in ps: p.wait()\n" % (BUSY, n)
    with Run("Busy job", code, "x", cpu=n) as r:
        time.sleep(1.5)
        full = _cpu_of(r.pid, 3)
        ctl.request("PUT", "/settings", {"cpu_cap_pct": 25})
        try:
            time.sleep(6)
            slow = _cpu_of(r.pid, 6)
        finally:
            ctl.request("PUT", "/settings", {"cpu_cap_pct": 0})
        print("       (%.0f%% of a core, then %.0f%% with the cap)" % (full, slow))
        assert slow < full * 0.75, "the cap made no difference: %.0f%% -> %.0f%%" % (full, slow)
        time.sleep(2)
        assert _cpu_of(r.pid, 2) > slow, "it stayed slow without the cap"


def _cpu_of(leader, seconds):
    """CPU use of the job in % of one core."""
    def used():
        ids = oslayer.win32.group_pids(leader) if WINDOWS else [p for p in psutil.pids() if _pgid(p) == leader]
        t = 0.0
        for p in ids or []:
            try:
                c = psutil.Process(p).cpu_times()
                t += c.user + c.system
            except psutil.Error:
                pass
        return t
    a, t0 = used(), time.time()
    time.sleep(seconds)
    return 100.0 * (used() - a) / (time.time() - t0)


def test_killing_mlp_does_not_kill_the_job():
    with Run("Orphan", TICK) as r:
        until(lambda: size(r.file) > 3)
        psutil.Process(r.p.pid).kill()
        r.p.wait(10)
        time.sleep(1)
        assert moves(r.file), "the command went down with `mlp run`"
        r.do("stop")
        assert until(lambda: not alive(r.pid), 30), "the orphan could not be stopped"


def test_exit_codes_and_output():
    for code in (0, 3):
        p = subprocess.run(MLP + ["run", "--cpu", "0.5", "--ram", "0.2", "--label", "Exit code", "--why", "Tests exit codes", "--",
                                  PY, "-c", "import sys; sys.stdout.buffer.write('caf\\u00e9 \\u2192'.encode()); raise SystemExit(%d)" % code],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        assert p.returncode == code, (p.returncode, p.stderr)
        assert "caf\u00e9 \u2192" in p.stdout.decode("utf-8"), p.stdout
    p = subprocess.run(MLP + ["run", "--label", "Missing program", "--why", "Tests a program that is not there", "--",
                              "no-such-program-here"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    assert p.returncode == 127, (p.returncode, p.stderr)
    p = subprocess.run(MLP + ["status"], stdout=subprocess.PIPE, timeout=30)
    assert p.returncode == 0 and b"GB free" in p.stdout, p.stdout


def test_hook():
    out = subprocess.run([PY, os.path.join(ROOT, "coordinator", "ctl.py"), "hook"], stdout=subprocess.PIPE, timeout=30).stdout
    said = json.loads(out.decode("utf-8"))["hookSpecificOutput"]
    assert said["hookEventName"] == "SessionStart" and "mlp run" in said["additionalContext"]


def test_awake():
    if oslayer.LINUX and not shutil.which("systemd-inhibit"):
        return print("       (skipped: no systemd-inhibit)")
    say = lambda *a: subprocess.run(MLP + ["awake"] + list(a), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30).stdout.decode()  # noqa
    first = say("-m", "5")
    time.sleep(0.7)
    if oslayer.LINUX and "off" in say("--status"):
        return print("       (skipped: no logind session here)")
    assert "min left" in say("--status"), (first, say("--status"))
    say("--off")
    assert "off" in say("--status")


def test_windows_details():
    if not WINDOWS:
        return
    w = oslayer.win32
    p = w.spawn_group([PY, "-c", "import time; time.sleep(60)"])
    assert w.getpgid(p.pid) == p.pid and w.group_pids(p.pid)[0] is not None
    w.killpg(p.pid, w.SIGSTOP)
    w.killpg(p.pid, w.SIGSTOP)                  # twice: one continue has to be enough
    assert all(w.is_suspended(x) for x in w.group_pids(p.pid))
    w.killpg(p.pid, w.SIGCONT)
    assert not any(w.is_suspended(x) for x in w.group_pids(p.pid))
    assert w.background(p.pid, True) and w.is_background(p.pid)
    w.background(p.pid, False)
    assert not w.is_background(p.pid)
    assert w.footprint(os.getpid()) > 1 << 20
    w.killpg(p.pid, w.SIGKILL)
    assert p.wait(10) == w.KILLED
    try:
        w.killpg(p.pid, 0)
        raise AssertionError("an empty group still answers")
    except ProcessLookupError:
        pass
    # what a job's own program has suspended (Git Bash does that to every new child for a moment) is not woken by us
    code = ("import subprocess, sys, time\nq = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], creationflags=4)\n"
            "print(q.pid, flush=True)\ntime.sleep(60)")
    p = w.spawn_group([PY, "-c", code], stdout=subprocess.PIPE)
    kid = int(p.stdout.readline())
    assert kid in w.group_pids(p.pid) and w.is_suspended(kid)
    w.killpg(p.pid, w.SIGSTOP)
    w.killpg(p.pid, w.SIGCONT)
    assert w.is_suspended(kid) and not w.is_suspended(p.pid)
    w.killpg(p.pid, w.SIGKILL)
    # npm and others are .cmd files, run by cmd.exe: their arguments have to arrive unchanged
    cmd = os.path.join(TMP, "show args.cmd")
    with open(cmd, "w") as f:
        f.write('@"%s" -c "import sys; print(sys.argv[1:])" %%*\n' % PY)
    want = ["react@^18", "a&b", "two words", "x"]
    p = subprocess.run(MLP + ["run", "--label", "Batch file", "--why", "Tests the arguments of batch files", "--", cmd] + want,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
    assert repr(want) in p.stdout.decode("utf-8", "replace"), p.stdout
    print("       (GPU %s %%, memory %r)" % (w.gpu_pct(), w.pressure()))


def test_stop_and_restart():
    pid = ctl.running_pid()
    assert ctl.stop() and not alive(pid)
    log = open(os.path.join(ctl.data_dir(), "logs", "coordinator.log"), encoding="utf-8", errors="replace").read()
    assert "Traceback" not in log, log[-3000:]
    assert ctl.start() and ctl.running_pid() != pid


def main():
    names = sys.argv[1:]
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and (not names or any(a in n for a in names))]
    failed = []
    try:
        assert ctl.start(30), "the coordinator did not start"
        ctl.request("PUT", "/settings", {"ram_headroom_gb": 0.5})
        for name, f in tests:
            t = time.time()
            try:
                f()
                print("ok     %s (%.0f s)" % (name, time.time() - t), flush=True)
            except Exception as e:                      # (one failure must not hide the others)
                import traceback
                failed.append(name)
                print("FAILED %s: %s: %s" % (name, type(e).__name__, e), flush=True)
                traceback.print_exc()
                if not ctl.healthy():
                    ctl.start(30)
    finally:
        ctl.stop()
        log = os.path.join(ctl.data_dir(), "logs", "coordinator.log")
        if failed and os.path.exists(log):
            print("---- coordinator.log\n" + open(log, encoding="utf-8", errors="replace").read()[-6000:])
        shutil.rmtree(TMP, ignore_errors=True)
    print("%d of %d passed" % (len(tests) - len(failed), len(tests)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
