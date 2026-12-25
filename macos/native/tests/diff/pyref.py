"""The Python coordinator (coordinator/ of this repo, unmodified) plus the POST /_test endpoint that mlpd has with MLP_TEST=1.

    MLP_TEST=1 MLP_HOME=<temp dir> MLP_DB=<temp dir>/state.db MLP_PORT=78xx python pyref.py

Everything is added from outside: the `time` module the coordinator's modules see, sysmon.sample, and the
background loops (same bodies as in coordinator/app.py, cut out of their `while True`, so that /_test can run
one round at a time). Without a call to /_test it behaves like `python -m coordinator`.
"""
import asyncio
import logging
import os
import sys
import time

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "..")
sys.path.insert(0, os.path.abspath(REPO))
if os.environ.get("MLP_TEST") != "1" or os.environ.get("MLP_PORT", "7777") in ("7777", "7778") or \
        not os.environ.get("MLP_HOME") or not os.environ.get("MLP_DB"):
    sys.exit("pyref: needs MLP_TEST=1, MLP_HOME, MLP_DB and MLP_PORT (never 7777 or 7778)")
for _k in [k for k in os.environ if k.startswith("MLP_ALLOW_")]:
    del os.environ[_k]          # never the Keychain, kaggle or the fan monitor

import uvicorn  # noqa: E402
from coordinator import core as core_mod, db as db_mod, oslayer, sysmon  # noqa: E402

assert core_mod.ISOLATED and not (core_mod.ALLOW_KEYCHAIN or core_mod.ALLOW_KAGGLE or core_mod.ALLOW_FANWATCH)
os.makedirs(core_mod.LOG_DIR, exist_ok=True)
os.makedirs(core_mod.RUN_DIR, exist_ok=True)
logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("mlp").setLevel(logging.INFO)


class Clock(object):
    """The `time` module with offsets: clock_add moves both clocks, wall_add only the wall clock."""

    def __init__(self):
        self.both = self.wall = 0.0

    def time(self):
        return time.time() + self.both + self.wall

    def monotonic(self):
        return time.monotonic() + self.both

    def __getattr__(self, name):
        return getattr(time, name)


clock = Clock()
core_mod.time = clock
db_mod.time = clock
oslayer.time = clock
TEST = {"auto": True, "sample": None}
_real_sample = sysmon.sample


def sample(gpu_fast=False):
    s = TEST["sample"]
    s = _real_sample(gpu_fast) if s is None else dict(s)
    s["ts"] = clock.time()
    return s


sysmon.sample = sample

import coordinator.app as app_mod  # noqa: E402
from coordinator.app import app, core, body, jresp, obj  # noqa: E402

app_mod.time = clock
_fast = {"wall": None, "mono": None, "n": 0, "lock": None}


async def fast_body():
    """One round of app.loop_fast: the lines between its `try:` and `except`."""
    a = app_mod
    try:
        wall, mono = clock.time(), clock.monotonic()
        if (wall - _fast["wall"]) - (mono - _fast["mono"]) > 20:
            core.on_wake("clock gap of %ds" % (wall - _fast["wall"]))
        _fast["wall"], _fast["mono"] = wall, mono
        core.check_awake()
        s = await asyncio.to_thread(sysmon.sample, gpu_fast=core.gpu_cap["limit_pct"] > 0)
        core.guard_tick(s)
        a.heat_step()
        core.schedule()
        _fast["n"] += 1
        n = _fast["n"]
        if n % 3 == 0:
            core.check_jobs()
        if n % 5 == 0:
            core.reap()
        if n % 30 == 0:
            core.periodic_checks()
        if a.clients:
            a.broadcast("event: sys\ndata: %s\n\n" % a.dumps({"mac": core.mac_view(), "guard": core.guard, "heat": core.heat,
                                                             "cpu_cap": core.cpu_cap, "gpu_cap": core.gpu_cap, "ts": wall}))
    except Exception:
        a.LOG.exception("fast loop")


async def loop_fast():
    _fast["wall"], _fast["mono"] = clock.time(), clock.monotonic()
    _fast["lock"] = asyncio.Lock()
    while True:
        await asyncio.sleep(1.0 if core.throttle_active() else 2.0)
        if TEST["auto"]:
            async with _fast["lock"]:
                await fast_body()


def gated(loop_fn):
    """loop_slow / loop_relay with their sleeps held back while auto is false."""
    class Sleepy(object):
        def __getattr__(self, name):
            return getattr(asyncio, name)

        @staticmethod
        async def sleep(s):
            await asyncio.sleep(s)
            while not TEST["auto"]:
                await asyncio.sleep(0.2)
    import types
    g = dict(loop_fn.__globals__)
    g["asyncio"] = Sleepy()
    return types.FunctionType(loop_fn.__code__, g, loop_fn.__name__, loop_fn.__defaults__, loop_fn.__closure__)


app_mod.loop_fast = loop_fast
app_mod.loop_slow = gated(app_mod.loop_slow)
app_mod.loop_relay = gated(app_mod.loop_relay)
# (loop_broadcast stays: it only sends the state to open streams)


@app.post("/_test")
async def r_test(request: app_mod.Request):
    b = obj(await body(request))
    if "auto" in b:
        TEST["auto"] = bool(b["auto"])
    clock.both += float(b.get("clock_add") or 0)
    clock.wall += float(b.get("wall_add") or 0)
    if "sample" in b:
        TEST["sample"] = b["sample"]
    if "fan" in b:
        core.fan_sample(b["fan"])
    async with _fast["lock"]:
        for _ in range(int(b.get("tick") or 0)):
            await fast_body()
    for _ in range(int(b.get("slow") or 0)):
        core.housekeeping(force=True)
    return jresp({"ok": True, "now": core_mod.now(), "guard": core.guard, "heat": core.heat,
                  "cpu_cap": core.cpu_cap, "gpu_cap": core.gpu_cap})


app.router.routes.insert(0, app.router.routes.pop())        # /_test before the dashboard's files, which take every path that is left


class Server(uvicorn.Server):          # as in coordinator/__main__.py
    def handle_exit(self, sig, frame):
        try:
            app_mod.request_shutdown()
        finally:
            uvicorn.Server.handle_exit(self, sig, frame)


if __name__ == "__main__":
    Server(uvicorn.Config(app, host="127.0.0.1", port=core_mod.PORT, log_level="warning", access_log=False,
                          loop="asyncio", http="h11", ws="none", lifespan="on", timeout_keep_alive=30,
                          timeout_graceful_shutdown=3)).run()
