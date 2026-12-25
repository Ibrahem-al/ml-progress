"""Run every Python test suite, in parallel, each on its own port and temp folder.

    venv/bin/python tests/run_all.py                 # everything
    venv/bin/python tests/run_all.py --jobs 4 orphans coordinator   # only suites whose name contains a word

The long suite (test_coordinator.py) is cut into parts that run side by side. Nothing here talks to a
live coordinator. Exit code 0 = all passed. Output of failing parts is printed at the end.
"""
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PARTS = 16


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def suites():
    out = []
    for f in sorted(os.listdir(HERE)):
        if not (f.startswith("test_") and f.endswith(".py")):
            continue
        path = os.path.join(HERE, f)
        if f != "test_coordinator.py":
            out.append((f[:-3], [path]))
            continue
        with open(path, encoding="utf-8") as fh:
            names = re.findall(r"^def (test_\w+)\(", fh.read(), re.M)
        for i in range(PARTS):
            out.append(("%s %d/%d" % (f[:-3], i + 1, PARTS), [path] + names[i::PARTS]))
    return out


def run(item):
    name, cmd = item
    env = {k: v for k, v in os.environ.items() if k not in ("MLP_URL", "MLP_JOB_ID", "MLP_SESSION_ID", "MLP_HOME", "MLP_DB")}
    env.update(MLP_TEST_PORT=str(free_port()), PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    t0 = time.time()
    with tempfile.TemporaryFile() as out:
        p = subprocess.Popen([sys.executable] + cmd, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out)
        try:
            code = p.wait(timeout=900)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
            code = "timeout"
        out.seek(0)
        text = out.read().decode("utf-8", "replace")
    print("%-28s %-8s %5.1f s" % (name, "ok" if code == 0 else "FAILED", time.time() - t0), flush=True)
    return name, code, text


def main():
    args = sys.argv[1:]
    jobs = 8         # (they mostly wait: little CPU)
    if "--jobs" in args:
        i = args.index("--jobs")
        jobs = int(args[i + 1])
        del args[i:i + 2]
    todo = [s for s in suites() if not args or any(a in s[0] for a in args)]
    with ThreadPoolExecutor(jobs) as ex:
        results = list(ex.map(run, todo))
    bad = [r for r in results if r[1] != 0]
    for name, code, text in bad:
        print("\n===== %s (exit %s)\n%s" % (name, code, text[-6000:]))
    print("\n%d of %d parts passed" % (len(results) - len(bad), len(results)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
