"""Start, stop and check the coordinator: `mlp server start|stop|restart|status`, the session-start hook of agent
programs, and `mlp doctor`. Standard library only (plus psutil through oslayer when something has to be stopped).

The operating system keeps the coordinator running after an install: launchd on a Mac, a systemd user service on Linux,
an entry in the user's own Run key on Windows. A test instance (another MLP_PORT / MLP_HOME) is started directly."""
import http.client
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from coordinator import oslayer  # noqa: E402

DEFAULT_HOME = os.path.join(os.path.expanduser("~"), ".ml-progress")
LABEL = "com.mlprogress.coordinator"
UNIT = "ml-progress.service"


def port():
    return int(os.environ.get("MLP_PORT", "7777"))


def data_dir():
    return os.path.abspath(os.path.expanduser(os.environ.get("MLP_HOME") or DEFAULT_HOME))


def is_default():
    """The one real instance of this user, run from its installed copy (not a checkout, not a test)."""
    return port() == 7777 and data_dir() == os.path.abspath(DEFAULT_HOME) and \
        os.path.realpath(ROOT) == os.path.realpath(DEFAULT_HOME)


def venv_python(windowless=False):
    name = ("Scripts", "pythonw.exe" if windowless else "python.exe") if oslayer.WINDOWS else ("bin", "python")
    p = os.path.join(ROOT, "venv", *name)
    return p if os.path.exists(p) else None


def request(method, path, body=None, timeout=5):
    """-> (status, parsed JSON or text). Raises OSError when nothing answers."""
    c = http.client.HTTPConnection("127.0.0.1", port(), timeout=timeout)
    try:
        c.request(method, path, None if body is None else json.dumps(body), {"Content-Type": "application/json"})
        r = c.getresponse()
        raw = r.read().decode("utf-8", "replace")
    except http.client.HTTPException as e:
        raise OSError(str(e))
    finally:
        c.close()
    try:
        return r.status, json.loads(raw)
    except ValueError:
        return r.status, raw


def healthy(timeout=1.5):
    try:
        status, text = request("GET", "/health", timeout=timeout)
        return status == 200 and str(text).strip() == "ok"
    except OSError:
        return False


def _wait(until, seconds):
    end = time.time() + seconds
    while time.time() < end:
        if until():
            return True
        time.sleep(0.25)
    return False


# ---- starting
def _pid_file():
    return os.path.join(data_dir(), "run", "coordinator.json")


def write_pid_file(pid=None):
    """The coordinator says who it is when it starts (called by coordinator/__main__.py; for the C++ one by _spawn)."""
    import psutil
    me = {"pid": pid or os.getpid(), "started": psutil.Process(pid).create_time(), "port": port()}
    tmp = _pid_file() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(me, f)
    os.replace(tmp, _pid_file())


def running_pid():
    """The pid of this instance's coordinator, checked by its start time and command line; else None."""
    import psutil
    try:
        with open(_pid_file()) as f:
            d = json.load(f)
        p = psutil.Process(int(d["pid"]))
        same = abs(p.create_time() - float(d["started"])) < 2 and d.get("port") == port()
        return p.pid if same and any(w in " ".join(p.cmdline()) for w in ("coordinator", "mlpd")) else None
    except (OSError, ValueError, KeyError, TypeError, psutil.Error):
        return None


def _service_start(again=False):
    """Hand the start to the operating system if it looks after the coordinator. -> it does."""
    if not is_default():
        return False
    q = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    try:
        if oslayer.MACOS:
            plist = os.path.expanduser("~/Library/LaunchAgents/%s.plist" % LABEL)
            if not os.path.exists(plist):
                return False
            who = "gui/%d" % os.getuid()
            if subprocess.run(["/bin/launchctl", "print", "%s/%s" % (who, LABEL)], **q).returncode == 0:
                return subprocess.run(["/bin/launchctl", "kickstart"] + (["-k"] if again else []) + ["%s/%s" % (who, LABEL)],
                                      **q).returncode == 0
            return subprocess.run(["/bin/launchctl", "bootstrap", who, plist], **q).returncode == 0
        if oslayer.LINUX and os.path.exists(os.path.expanduser("~/.config/systemd/user/" + UNIT)):
            return subprocess.run(["systemctl", "--user", "restart" if again else "start", UNIT], **q).returncode == 0
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def _spawn():
    exe, native = venv_python(windowless=True), os.path.join(ROOT, "native", "mlpd")
    if exe is None:
        return None
    log = open(os.path.join(data_dir(), "logs", "coordinator.log"), "ab")
    args = [exe, "-m", "coordinator"] if not os.path.exists(native) else [native]
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    for k in ("MLP_JOB_ID", "MLP_SESSION_ID", "MLP_URL"):
        env.pop(k, None)
    if oslayer.WINDOWS:
        return oslayer.win32.spawn_detached(args, cwd=ROOT, env=env, stdout=log, stderr=log)
    p = subprocess.Popen(args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True, close_fds=True)
    if args == [native]:
        write_pid_file(p.pid)
    return p


def start(wait=15.0):
    """Make sure the coordinator runs. Safe to call from many programs at once. -> it answers."""
    if healthy():
        return True
    os.makedirs(data_dir(), mode=0o700, exist_ok=True)
    for d in ("run", "logs"):
        os.makedirs(os.path.join(data_dir(), d), exist_ok=True)
    lock = os.path.join(data_dir(), "run", "start.lock")
    try:
        if time.time() - os.path.getmtime(lock) > 60:       # left behind by a start that was cut short
            os.remove(lock)
    except OSError:
        pass
    try:
        os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except OSError:                                         # somebody else is starting it at this moment
        return _wait(healthy, wait)
    try:
        if not _service_start() and _spawn() is None:
            return False
        return _wait(healthy, wait)
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass


def stop():
    """Stop it and keep it stopped until the next start or login. -> it is gone."""
    pid = running_pid()
    if is_default():
        q = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        try:
            if oslayer.MACOS:
                subprocess.run(["/bin/launchctl", "bootout", "gui/%d/%s" % (os.getuid(), LABEL)], **q)
            elif oslayer.LINUX:
                subprocess.run(["systemctl", "--user", "stop", UNIT], **q)
        except (OSError, subprocess.SubprocessError):
            pass
    gone = lambda: running_pid() is None  # noqa
    if pid and not gone():
        try:
            oslayer.kill(pid, oslayer.SIGTERM)      # it lets go of everything it has slowed or stopped, then exits
            if not _wait(gone, 8):
                oslayer.kill(pid, oslayer.SIGKILL)
        except OSError:
            pass
    return _wait(lambda: gone() and not healthy(0.5), 8)


# ---- the hook
HOOK_TEXT = (
    "This {pc} has a shared compute coordinator (ML Progress, http://127.0.0.1:{port}). Wrap ANY command likely to use >2 CPU "
    "cores, >2 GB RAM, the GPU or >1 minute (builds, parallel tests, browser loops, renders, encodes, ML) with "
    "`mlp run --cpu N --ram G --label \"<short title>\" --why \"<what runs and why it matters>\" -- <cmd>` (or use mlp.py in "
    "long training scripts). Give each job a plain purpose without paths or credentials. Answer heartbeat "
    "explanation_requests with `mlp explain <job_id> \"<purpose>\"`. If a job waits for a lease, let it wait: do not start the "
    "work outside `mlp run`. Release leases only after the work has ended and end your own sessions. Slow things down with "
    "`mlp cap <pct>`{fan}. `mlp awake -m <min>` keeps the {pc} awake{shot}. "
    "Pass these rules to subagents.")


def hook():
    """For an agent program's session-start hook: start the coordinator if need be and hand the agent its rules."""
    start(wait=3.0)
    text = HOOK_TEXT.format(pc=oslayer.PC, port=port(), fan=" or `mlp fan <quiet|balanced|full>`" if oslayer.MACOS else "",
                            shot="" if oslayer.LINUX else ", `mlp screen shot -o <file.png>` takes a screenshot")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}))
    return 0


# ---- doctor
_COUNTER = """import sys, time
n = 0
while True:
    n += 1
    with open(sys.argv[1], 'a') as f:
        f.write('x')
    time.sleep(0.05)
"""


def doctor(quick=False):
    """Prove that this installation works, with a small real job: run, freeze, continue, stop. Prints one line each."""
    import shutil
    import tempfile
    bad = []

    def check(ok, what, hint=""):
        print("%s %s%s" % ("ok    " if ok else "FAILED", what, "" if ok or not hint else "\n       " + hint), flush=True)
        if not ok:
            bad.append(what)
        return ok

    if not check(start(), "the coordinator answers on http://127.0.0.1:%d" % port(),
                 "see %s" % os.path.join(data_dir(), "logs", "coordinator.log")):
        return 1
    st = request("GET", "/state?compact=1")[1]
    m = st.get("mac") or {}
    check(bool(m.get("ram_total_gb")) and bool(m.get("cores")), "it reads this %s: %s cores, %s of %s GB RAM free, GPU %s" % (
        oslayer.PC, m.get("cores"), m.get("ram_available_gb"), m.get("ram_total_gb"),
        "?" if m.get("gpu_pct") is None else "%s%%" % m["gpu_pct"]))
    try:
        status, page = request("GET", "/")
        check(status == 200 and "<script" in str(page), "the dashboard is there")
    except OSError as e:
        check(False, "the dashboard is there", str(e))
    if quick:
        return 1 if bad else 0

    py, cli = venv_python() or sys.executable, os.path.join(ROOT, "bin", "mlp")
    env = dict(os.environ, MLP_URL="http://127.0.0.1:%d" % port())
    env.pop("MLP_JOB_ID", None)
    env.pop("MLP_SESSION_ID", None)
    run = lambda *cmd: [py, cli, "run", "--cpu", "0.5", "--ram", "0.2", "--label", "Installation check",  # noqa
                        "--why", "Checks that jobs can be run, paused and stopped on this computer", "--"] + list(cmd)
    rc = subprocess.run(run(py, "-c", "raise SystemExit(7)"), env=env, stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE, timeout=300)
    check(rc.returncode == 7, "`mlp run` runs a command and returns its exit code",
          "exit code %s: %s" % (rc.returncode, rc.stderr.decode("utf-8", "replace")[-400:]))

    tmp = tempfile.mkdtemp(prefix="mlp-doctor-")
    ticks = os.path.join(tmp, "ticks")
    before = {j["id"] for j in request("GET", "/state?compact=1")[1].get("jobs") or []}
    p = subprocess.Popen(run(py, "-c", _COUNTER, ticks), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    size = lambda: os.path.getsize(ticks) if os.path.exists(ticks) else 0  # noqa
    jid = None
    try:
        def moves(seconds=1.2):
            a = size()
            time.sleep(seconds)
            return size() > a
        if check(_wait(lambda: size() > 3, 60), "a job gets its place and starts", "is the memory guard tripped? see `mlp status`"):
            new = [j for j in request("GET", "/state?compact=1")[1].get("jobs") or []
                   if j["id"] not in before and j.get("label") == "Installation check" and j.get("state") == "running"]
            jid = new[0]["id"] if new else None
            if check(bool(jid) and _wait(lambda: bool(request("GET", "/jobs/" + jid)[1].get("pid")), 10), "it is on the dashboard"):
                request("POST", "/jobs/%s/pause" % jid, {})
                time.sleep(1.0)
                check(not moves(), "Pause freezes it")
                request("POST", "/jobs/%s/resume" % jid, {})
                time.sleep(0.5)
                check(moves(), "Resume continues it")
                request("POST", "/jobs/%s/stop" % jid, {})
                try:
                    p.wait(timeout=45)
                except subprocess.TimeoutExpired:
                    pass
                check(p.poll() is not None and not moves(0.6), "Stop ends it")
    finally:
        if jid:
            try:
                request("POST", "/jobs/%s/cancel" % jid, {})
            except OSError:
                pass
        if p.poll() is None:
            p.terminate()
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n%s" % ("Everything works." if not bad else "%d check(s) failed." % len(bad)))
    return 1 if bad else 0


def main(argv):
    act = argv[0] if argv else "status"
    if act == "hook":
        return hook()
    if act == "start":
        ok = start()
        print("ML Progress is running: http://127.0.0.1:%d" % port() if ok else "The coordinator did not start; see %s"
              % os.path.join(data_dir(), "logs", "coordinator.log"))
        return 0 if ok else 1
    if act == "stop":
        ok = stop()
        print("Stopped." if ok else "It is still running.")
        return 0 if ok else 1
    if act == "restart":
        stop()
        return main(["start"])
    if act == "doctor":
        return doctor(quick="--quick" in argv)
    ok = healthy()
    print("running: http://127.0.0.1:%d" % port() if ok else "not running")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
