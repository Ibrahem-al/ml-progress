#!/usr/bin/env python3
"""Every check of the native coordinator on build/mlpd, in five lanes side by side (about 5 cores; the times are printed):

    ../../venv/bin/python tests/all.py [--db <a state.db>] [name parts...]        (run `make` first)

Isolated: own ports and temp homes; the coordinator you use and ~/.ml-progress are never touched. Without --db the checks that want a
filled database get a made-up one (tests/sample_db.py). Logs: <temp>/mlpd-all/<name>.log. Exit status 1 when anything fails or takes too long."""
import os, shutil, signal, subprocess, sys, tempfile, threading, time

N = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(os.path.dirname(N))
os.chdir(N)
signal.signal(signal.SIGINT, signal.default_int_handler); signal.signal(signal.SIGQUIT, signal.SIG_DFL)    # (started with `&` a shell has them ignored, and everything started here would inherit that)
only = sys.argv[1:]
DB = None
if only[:1] == ["--db"]:
    DB, only = os.path.abspath(only[1]), only[2:]
T = os.path.join(tempfile.gettempdir(), "mlpd-all")
PY = os.path.join(REPO, "venv", "bin", "python")
M = os.path.join(N, "build", "mlpd")
for need, how in ((PY, "make the repo's venv: python3 -m venv venv && venv/bin/pip install psutil fastapi uvicorn"), (M, "run make"), (os.path.join(N, "build", "mlp-run"), "run make")):
    if not os.path.exists(need):
        sys.exit("%s is missing: %s" % (need, how))
ENV = {k: v for k, v in os.environ.items() if not k.startswith("MLP_")}
ENV["PYTHONDONTWRITEBYTECODE"] = "1"
CXX = "clang++ -std=c++20 -Os -ffp-contract=off -fno-rtti -Wno-everything"
shutil.rmtree(T, ignore_errors=True)
os.makedirs(T + "/o")
if DB is None:
    DB = T + "/sample.db"
    subprocess.run([PY, "tests/sample_db.py", DB], env=ENV, check=True)
CORE = "$(ls build/*.o | grep -v /main.o)"
LIBS = "-Wl,-dead_strip -lsqlite3 -framework IOKit -framework CoreFoundation"


def prog(name, extra="", core=CORE):
    return "%s %s -o %s/%s tests/%s.cpp %s %s" % (CXX, extra, T, name, name, core, LIBS)


THROTTLE = ("for f in $(cd src; ls *.cpp | grep -v 'main\\|app\\|http\\|sys\\|proc'); do %s -c src/$f -o %s/o/$f.o || exit 1; done; "
            "%s -Ddiscover_agent_children=discover_real -Dcpu_seconds=cpu_seconds_real -c src/proc.cpp -o %s/o/proc.o && "
            "%s -DHAVE_CONF tests/throttle_check.cpp %s/o/*.o -o %s/throttle_check %s") % (CXX, T, CXX, T, CXX, T, T, LIBS)
# name, command, most seconds. A lane runs in order; the lanes run at the same time, so tests of different lanes must not share a port.
LANES = [[
    ("restarts", f"{PY} tests/restart_check.py {M}", 600),
    ("odd", f"{PY} tests/odd_check.py {M} {DB}", 600),
], [
    ("faults", f"{PY} tests/fault_check.py {M} {N}/build/mlp-run", 240),
    ("app", f"{PY} tests/app_check.py {M} {DB}", 420),
    ("server", f"{PY} tests/server_check.py {N}/build", 180),
    ("launchd", f"{PY} tests/server_check.py {N}/build --launchd", 120),
], [
    ("diff", f"{PY} tests/diff/run.py --bin {M} --jobs 2", 600),
    ("fuzz", f"{PY} tests/diff/fuzz.py --bin {M} --seeds 7000-7059 --jobs 2", 420),
], [
    ("legacy", f"tests/diff/legacy.sh {M}", 300),
    ("wrapper", f"{PY} run/check.py", 240),
    ("cli", f"PY={PY} run/cli_tests.sh", 300),
    ("jobs", f"mkdir -p {T}/b && cp build/*.o {T}/b/ && {prog('jobs_check')} && cp {T}/jobs_check {T}/b/ && {PY} tests/jobs_check.py {T}/b", 300),
], [
    ("edge", f"{PY} tests/edge_check.py {M} {N}/build/mlp-run", 120),
    ("update", f"{PY} tests/update_check.py {M}", 120),
    ("menubar", f"clang -fobjc-arc -Wno-everything tests/menubar_check.m -framework AppKit -o {T}/menubar_check && {T}/menubar_check", 60),
    ("base", f"{prog('base_check')} && {T}/base_check {DB} > {T}/base.cc && {PY} tests/base_check.py {DB} > {T}/base.py && cmp {T}/base.cc {T}/base.py && wc -l {T}/base.cc", 120),
    ("util", f"{prog('util_check', '-DWITH_CORE', '$(ls build/*.o | grep -v /main.o | grep -v /util.o)')} && mkdir -p {T}/util && "
             f"MLP_HOME={T}/util MLP_DB={DB} MLP_PORT=7851 {PY} tests/util_check.py {T}/util_check patterns uc fuzz text time public:0-2", 420),
    ("progress", f"{prog('progress_check')} && {PY} tests/progress_check.py {T}/progress_check", 300),
    ("leases", f"{prog('leases_check')} && {PY} tests/leases_check.py {T}/leases_check", 300),
    ("records", f"B={T}/r {PY} tests/records_check.py {DB}", 300),
    ("throttle", f"{THROTTLE} && {PY} tests/throttle_check.py {T}/throttle_check", 420),
]]
bad, lock, t0 = [], threading.Lock(), time.time()


def lane(checks):
    for name, cmd, most in checks:
        if only and not any(o in name for o in only):
            continue
        t, log = time.time(), "%s/%s.log" % (T, name)
        with open(log, "wb") as f:
            p = subprocess.Popen(["/bin/bash", "-c", cmd], env=ENV, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT)
            try:
                rc = p.wait(most)
            except subprocess.TimeoutExpired:
                rc = "over %d s" % most      # (Ctrl-C to the test itself, not only to the shell: its `finally` ends the servers it started)
                subprocess.run(["pkill", "-INT", "-P", str(p.pid)]); p.send_signal(signal.SIGINT)
                try:
                    p.wait(20)
                except subprocess.TimeoutExpired:
                    p.kill(); p.wait()
        last = open(log, errors="replace").read().strip().splitlines()[-1:] or [""]
        with lock:
            print("%s %-12s %4.0f s  %s" % ("ok  " if rc == 0 else "FAIL", name, time.time() - t, last[0][:150] if rc == 0 else "status %s, %s" % (rc, log)), flush=True)
            if rc != 0:
                bad.append(name)


threads = [threading.Thread(target=lane, args=(x,)) for x in LANES]
[t.start() for t in threads]
[t.join() for t in threads]
print("ALL PASSED" if not bad else "FAILED: " + ", ".join(bad), "in %.0f s" % (time.time() - t0))
sys.exit(bool(bad))
