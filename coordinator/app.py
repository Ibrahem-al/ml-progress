"""FastAPI app: HTTP API, SSE, background loops, sleep watcher bridge, publisher + relay."""
import asyncio
import atexit
import hashlib
import json
import logging
import math
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from . import oslayer
from . import sysmon
from . import core as core_mod
from .core import Core, ApiError, BASE, LOG_DIR, PORT, DB_PATH, ISOLATED, now
from .db import DB

LOG = logging.getLogger("mlp")
WEB_DIST = os.path.join(BASE, "web", "dist")
SLEEPWATCH = os.path.join(BASE, "sleepwatch", "sleepwatch")
FANWATCH = os.path.join(BASE, "sleepwatch", "fanwatch")     # prints one JSON line of fan readings every 5 s
FANWATCH_RESTART_S = 60                                     # a fan monitor that dies is started again at most this often
ALLOWED_HOSTS = {"127.0.0.1:%d" % PORT, "localhost:%d" % PORT}
ALLOWED_ORIGINS = {"http://127.0.0.1:%d" % PORT, "http://localhost:%d" % PORT}
if os.environ.get("MLP_DEV") == "1":   # Vite dev server for dashboard work only; 5173 is any project's default port
    ALLOWED_ORIGINS |= {"http://localhost:5173", "http://127.0.0.1:5173"}
KEYCHAIN_SERVICE = "mlprogress-publish"
MAX_BODY = 2 * 1024 * 1024              # request bodies above this get 413
MAX_JSON_DEPTH = 64                     # arrays/objects nested deeper than this get 400
MAX_SNAPSHOT_BYTES = 4 * 1024 * 1024    # the public site does not take more: refuse before sending
# no page may frame the dashboard (clickjacking), and browsers must not guess content types
SECURITY_HEADERS = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'",
                    "X-Content-Type-Options": "nosniff"}
# what malformed input raises deep in the code (wrong JSON types, numbers SQLite cannot hold): a 400
BAD_INPUT = (TypeError, ValueError, OverflowError, sqlite3.InterfaceError)

core_mod.check_instance()
db = DB(DB_PATH)
core = Core(db)
app = FastAPI(title="ML Progress coordinator", docs_url=None, redoc_url=None, openapi_url=None)
clients = set()
# On the way out (see request_shutdown): the SSE streams end, and nothing is slowed for the fan limit any more.
_stopping = {"v": False}
_loop = {"v": None}                 # the event loop (set at startup), for what an exit signal has to run on it


def _finite(o):
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {k: _finite(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_finite(v) for v in o]
    return o


def dumps(o):
    try:
        return json.dumps(o, separators=(",", ":"), default=str, allow_nan=False)
    except ValueError:
        # a stored NaN/Infinity (e.g. in a panel spec) must not take /state, SSE and publish down
        return json.dumps(_finite(o), separators=(",", ":"), default=str, allow_nan=False)


def jresp(o, status=200):
    return JSONResponse(content=json.loads(dumps(o)), status_code=status)


async def jthread(fn, *args):
    """JSON response for something slow to build (the full state, the public snapshot): built and
    encoded in a worker thread, so heartbeats, progress reports and the guard are not held up."""
    return Response(await asyncio.to_thread(lambda: dumps(fn(*args))), media_type="application/json")


# --------------------------------------------------------------------------- security: local only
def cross_site(request):
    """Browsers say where a request comes from (curl and Python clients send no such header). A
    request made by another site is refused; only a plain top-level page load (a link to the
    dashboard clicked elsewhere) is let through: it reads nothing back and cannot be framed."""
    h = request.headers
    if h.get("sec-fetch-site") != "cross-site":
        return False
    if h.get("origin") in ALLOWED_ORIGINS:      # the Vite dev server (MLP_DEV=1) is another site by this header
        return False
    return not (request.method == "GET" and h.get("sec-fetch-mode") == "navigate" and h.get("sec-fetch-dest") == "document")


def refused(request):
    """Not a local request: wrong Host (DNS rebinding), a foreign Origin, or made by another site."""
    origin = request.headers.get("origin")
    return (request.headers.get("host", "") not in ALLOWED_HOSTS or bool(origin and origin not in ALLOWED_ORIGINS)
            or cross_site(request))


def bad_input(request, e):
    LOG.warning("bad input on %s %s: %s: %s", request.method, request.url.path, type(e).__name__, e, exc_info=e)
    return jresp({"error": "bad input: %s" % (str(e)[:200] or type(e).__name__)}, 400)


@app.middleware("http")
async def local_only(request: Request, call_next):
    if refused(request):
        resp = PlainTextResponse("forbidden: the coordinator only accepts local requests", status_code=403)
    else:
        try:
            cl = request.headers.get("content-length", "")
            if cl.isdigit() and int(cl) > MAX_BODY and request.method in ("GET", "DELETE", "HEAD"):
                raise ApiError(413, "request body larger than 2 MB")
            resp = await call_next(request)
        except ApiError as e:
            resp = jresp({"error": e.msg}, e.status)
        except BAD_INPUT as e:
            resp = bad_input(request, e)
        except Exception:
            LOG.exception("%s %s", request.method, request.url.path)
            resp = jresp({"error": "internal error (see logs/coordinator.log)"}, 500)
    for k, v in SECURITY_HEADERS.items():
        resp.headers[k] = v
    return resp


@app.exception_handler(ApiError)
async def api_error(request, e):
    return jresp({"error": e.msg}, e.status)


for _exc in BAD_INPUT:
    app.add_exception_handler(_exc, lambda request, e: bad_input(request, e))


async def body(request):
    """The request body as JSON. More than 2 MB is refused with 413 (the rest is read and thrown
    away, up to a limit, so the client gets the answer instead of a reset connection)."""
    cl = request.headers.get("content-length", "")
    over = cl.isdigit() and int(cl) > MAX_BODY
    chunks, n = [], 0
    async for chunk in request.stream():
        n += len(chunk)
        over = over or n > MAX_BODY
        if over:
            chunks = []
            if n > 16 * MAX_BODY:
                break
        else:
            chunks.append(chunk)
    if over:
        raise ApiError(413, "request body larger than 2 MB")
    raw = b"".join(chunks)
    if not raw.strip():
        return {}
    try:
        b = json.loads(raw, parse_constant=lambda c: None)      # NaN/Infinity are not JSON: store null
    except RecursionError:      # thousands of levels: the parser itself gives up (this used to be a 500)
        raise ApiError(400, "JSON nested too deeply (more than %d levels)" % MAX_JSON_DEPTH)
    except ValueError:
        return raw.decode("utf-8", "replace").strip().strip('"')
    # (a body with fewer brackets than the limit cannot be nested deeper than it: most are not walked at all)
    if isinstance(b, (dict, list)) and raw.count(b"[") + raw.count(b"{") > MAX_JSON_DEPTH and too_deep(b):
        raise ApiError(400, "JSON nested too deeply (more than %d levels)" % MAX_JSON_DEPTH)
    return b


def too_deep(o, limit=MAX_JSON_DEPTH):
    """Is a parsed JSON value nested deeper than `limit`? (Without recursion: what parses can still be
    hundreds of levels deep, and the code that stores, scrubs and encodes it does recurse.)"""
    stack = [(o, 1)]
    while stack:
        v, d = stack.pop()
        if d > limit:
            return True
        for x in (v.values() if isinstance(v, dict) else v):
            if isinstance(x, (dict, list)):
                stack.append((x, d + 1))
    return False


def obj(b):
    if not isinstance(b, dict):
        raise ApiError(400, "expected a JSON object")
    return b


# --------------------------------------------------------------------------- health / state / stream
@app.get("/health")
async def health():
    return PlainTextResponse("ok")


@app.get("/state")
async def state(compact: bool = False):
    return await jthread(core.build_state, True) if compact else await jthread(core.build_state)


@app.get("/stream")
async def stream(request: Request, compact: bool = False):
    q = asyncio.Queue(maxsize=4)
    q.compact = compact
    clients.add(q)

    async def gen():
        try:
            yield "retry: 2000\nevent: state\ndata: %s\n\n" % await asyncio.to_thread(lambda: dumps(core.build_state(compact)))
            while not _stopping["v"]:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=15)
                    if msg is None:         # the coordinator is stopping (_on_stopping): the stream ends here
                        break
                    yield msg
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            clients.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def request_shutdown():
    """The exit signal has arrived (coordinator/__main__.py calls this from the signal handler, before
    uvicorn starts waiting for open connections). A dashboard's SSE stream never ends by itself: the
    server used to close its port and then wait for the streams for good, still slowing jobs for the
    fan limit, while stop.sh said "stopped". Only a flag is set here (a signal handler must not take
    locks); the rest runs on the event loop."""
    _stopping["v"] = True
    loop = _loop["v"]
    if loop is not None:
        try:
            loop.call_soon_threadsafe(_on_stopping)
        except RuntimeError:        # the loop is closed already
            pass


def _on_stopping():
    """On the event loop: every SSE stream is told to end (also one whose queue is full), and whatever
    the fan limit slowed is continued and back at normal priority before the process goes."""
    for q in list(clients):
        while True:
            try:
                q.put_nowait(None)
                break
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    break
    try:
        core.heat_shutdown()
    except Exception:
        LOG.exception("fan limit: release on exit")


def broadcast(msg, compact=None):
    if _stopping["v"]:
        return
    is_state = msg.startswith("event: state")
    for q in list(clients):
        if compact is not None and getattr(q, "compact", False) != compact:
            continue
        if q.full():
            if not is_state:
                continue    # slow client: drop this 2 s sys sample rather than evict a state frame
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        q.put_nowait(msg)


# --------------------------------------------------------------------------- sessions
@app.post("/sessions")
async def r_sessions(request: Request):
    return jresp(core.register_session(obj(await body(request))))


@app.get("/sessions")
async def r_sessions_list():
    return await jthread(lambda: core.build_state()["sessions"])


@app.post("/sessions/{sid}/heartbeat")
async def r_hb(sid: str, request: Request):
    return jresp(core.heartbeat(sid, await body(request)))


@app.get("/sessions/{sid}/inbox")
async def r_inbox(sid: str, peek: int = 1):
    return jresp(core.inbox(sid, peek=bool(peek)))


@app.delete("/sessions/{sid}")
async def r_end(sid: str):
    return jresp(core.end_session(sid))


@app.post("/sessions/{sid}/priority")
async def r_prio(sid: str, request: Request):
    b = await body(request)
    return jresp(core.set_priority(sid, b.get("priority") if isinstance(b, dict) else b))


@app.post("/sessions/{sid}/notes")
async def r_note(sid: str, request: Request):
    b = await body(request)
    return jresp(core.add_note(sid, b.get("text") if isinstance(b, dict) else b))


@app.post("/sessions/{sid}/commands")
async def r_cmd(sid: str, request: Request):
    return jresp(core.add_command(sid, obj(await body(request))))


@app.post("/sessions/{sid}/pause")
async def r_spause(sid: str):
    return jresp(core.pause_session(sid))


@app.post("/sessions/{sid}/resume")
async def r_sresume(sid: str):
    return jresp(core.resume_session(sid))


@app.post("/capacity")
async def r_capacity(request: Request):
    return jresp(core.set_capacity(obj(await body(request))))


# --------------------------------------------------------------------------- tabs
@app.post("/tabs")
async def r_tabs(request: Request):
    return jresp(core.create_tab(obj(await body(request))))


@app.get("/tabs")
async def r_tabs_list():
    return await jthread(lambda: core.build_state()["tabs"])


@app.get("/tabs/{tid}")
async def r_tab(tid: str):
    core.tab(tid)
    return await jthread(lambda: next((t for t in core.build_state()["tabs"] if t["id"] == tid), None))


@app.delete("/tabs/{tid}")
async def r_tab_del(tid: str):
    core.tab(tid)
    for t in ("recaps", "decisions", "baselines", "panels"):
        db.x("DELETE FROM %s WHERE tab_id=?" % t, (tid,))
    db.x("DELETE FROM tabs WHERE id=?", (tid,))
    core.changed()
    return jresp({"ok": True})


@app.put("/tabs/{tid}/idea")
async def r_idea(tid: str, request: Request):
    return jresp(core.set_idea(tid, await body(request)))


@app.put("/tabs/{tid}/plan")
async def r_plan(tid: str, request: Request):
    return jresp(core.set_plan(tid, await body(request)))


@app.put("/tabs/{tid}/health")
async def r_health(tid: str, request: Request):
    return jresp(core.set_health(tid, await body(request)))


@app.put("/tabs/{tid}/facts")
async def r_facts(tid: str, request: Request):
    return jresp(core.set_facts(tid, await body(request)))


@app.post("/tabs/{tid}/recap")
async def r_recap(tid: str, request: Request):
    return jresp(core.add_recap(tid, await body(request)))


@app.post("/decisions")
async def r_decisions(request: Request):
    return jresp(core.add_decision(obj(await body(request))))


# --------------------------------------------------------------------------- jobs
@app.post("/jobs")
async def r_jobs(request: Request):
    return jresp(core.create_job(obj(await body(request))))


@app.get("/job-history")
async def r_history(kind: str = "finished", q: str = "", outcome: str = "", cursor: str = "",
                    limit: int = 30, tab_id: str = ""):
    return await jthread(core.job_history, kind, q, outcome, cursor, limit, tab_id)


@app.post("/jobs/cleanup")
async def r_cleanup(request: Request):
    b = obj(await body(request))
    # A missing or malformed confirmation never applies changes.
    return jresp(core.archive_orphans(dry_run=b.get("apply") is not True))


@app.post("/jobs/{jid}/restore")
async def r_restore(jid: str):
    return jresp(core.restore_archived(jid))


@app.put("/jobs/{jid}/explanation")
async def r_explain(jid: str, request: Request):
    return jresp(core.explain_job(jid, obj(await body(request))))


@app.get("/jobs")
async def r_jobs_list(state: str = None, before: float = None, limit: int = None):
    if state is None and before is None and limit is None:
        return await jthread(lambda: core.build_state()["jobs"])
    return jresp(core.jobs_page(state, before, limit))     # history, paged (see Core.jobs_page)


@app.get("/jobs/{jid}")
async def r_job(jid: str):
    # one row, same shape as in the state; no need to build the whole state for it
    return jresp(core.job_view(core.job(jid)))


@app.get("/jobs/{jid}/details")
async def r_details(jid: str, before: int = None, limit: int = 20):
    return await jthread(core.job_details, jid, before, limit)


@app.post("/jobs/{jid}/pause")
async def r_pause(jid: str, request: Request):
    b = await body(request)
    reason = b.get("reason", "user") if isinstance(b, dict) else "user"
    return jresp(core.request_pause(jid, reason))


@app.post("/jobs/{jid}/stop")
async def r_stop(jid: str, request: Request):
    b = await body(request)
    reason = b.get("reason", "user") if isinstance(b, dict) else "user"
    return jresp(core.request_stop(jid, reason))


@app.post("/jobs/{jid}/resume")
async def r_resume(jid: str):
    return jresp(core.request_resume(jid))


@app.post("/pause-all")
async def r_pause_all():
    return jresp(core.pause_all())


@app.post("/resume-all")
async def r_resume_all():
    return jresp(core.resume_all())


@app.post("/jobs/{jid}/state")
async def r_state(jid: str, request: Request):
    return jresp(core.report_state(jid, await body(request)))


@app.post("/jobs/{jid}/progress")
async def r_progress(jid: str, request: Request):
    return jresp(core.progress(jid, obj(await body(request))))


@app.get("/jobs/{jid}/control")
async def r_control(jid: str):
    return jresp(core.control(core.job(jid)))


@app.post("/jobs/{jid}/stop-after-epoch")
async def r_sae(jid: str):
    return jresp(core.stop_after_epoch(jid))


@app.post("/jobs/{jid}/stop-after-save")
async def r_sas(jid: str):
    # "Stop after next save": pauses the job and frees its RAM right after its next checkpoint lands
    return jresp(core.stop_after_save(jid))


@app.post("/jobs/{jid}/cancel")
async def r_cancel(jid: str):
    return jresp(core.cancel(jid))


# --------------------------------------------------------------------------- leases
@app.post("/leases")
async def r_leases(request: Request):
    return jresp(core.request_lease(obj(await body(request))))


@app.get("/leases")
async def r_leases_list():
    rows = db.q("SELECT * FROM leases WHERE status IN ('granted','queued') ORDER BY created_at")
    for l in rows:
        l["waiting_since"] = l["created_at"] if l["status"] == "queued" else None
    return jresp(rows)


@app.post("/leases/{lid}/claim")
async def r_lease_claim(lid: str, request: Request):
    return jresp(core.claim_lease(lid, obj(await body(request))))


@app.delete("/leases/{lid}")
async def r_lease_del(lid: str):
    return jresp(core.release_lease(lid))


# --------------------------------------------------------------------------- records
@app.post("/events")
async def r_events(request: Request):
    return jresp(core.add_event(obj(await body(request))))


@app.get("/events")
async def r_events_list(limit: int = 100, tab_id: str = None):
    if tab_id:
        return jresp(db.q("SELECT * FROM events WHERE tab_id=? ORDER BY id DESC LIMIT ?", (tab_id, limit)))
    return jresp(db.q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)))


@app.post("/metrics")
async def r_metrics(request: Request):
    return jresp(core.add_metrics(await body(request)))


@app.get("/metrics")
async def r_metrics_list(run: str = None, name: str = None, tab_id: str = None, limit: int = 5000):
    sql, args = "SELECT * FROM metrics WHERE 1=1", []
    for col, v in (("run", run), ("name", name), ("tab_id", tab_id)):
        if v:
            sql += " AND %s=?" % col
            args.append(v)
    return jresp(db.q(sql + " ORDER BY step LIMIT ?", args + [limit]))


@app.post("/versions")
async def r_versions(request: Request):
    return jresp(core.add_version(obj(await body(request))))


@app.post("/baselines")
async def r_baselines(request: Request):
    return jresp(core.add_baseline(obj(await body(request))))


@app.post("/panels")
async def r_panels(request: Request):
    return jresp(core.upsert_panel(obj(await body(request))))


@app.delete("/panels/{pid}")
async def r_panel_del(pid: str):
    db.x("DELETE FROM panels WHERE panel_id=?", (pid,))
    core.changed()
    return jresp({"ok": True})


@app.get("/settings")
async def r_settings():
    return jresp(core.settings())


@app.put("/settings")
async def r_settings_put(request: Request):
    return jresp(core.update_settings(await body(request)))


# --------------------------------------------------------------------------- sleep (watcher + test)
@app.post("/system/sleep")
async def r_sleep():
    waiting = core.on_sleep()
    deadline = time.time() + 20          # the OS gives the watcher ~30 s before it must allow sleep
    try:    # a slow network at lid-close must not eat the time Mac jobs get to checkpoint (watcher gives up at 22 s)
        await asyncio.wait_for(relay_push(force_mac=True), timeout=6)
    except Exception:
        pass
    while time.time() < deadline:
        # only a job with a process (mlp.py polls every 3 s) can confirm in time; a job its session runs
        # by hand has no pid and would hold every sleep for the full 20 s
        left = [j for j in waiting if (core.job(j, must=False) or {}).get("state") == "pausing"
                and (core.job(j, must=False) or {}).get("pid")]
        if not left:
            break
        await asyncio.sleep(0.25)
    core.finish_sleep(waiting)
    states = {j: (core.job(j, must=False) or {}).get("state") for j in waiting}
    return jresp({"ok": True, "jobs": states})


@app.post("/system/wake")
async def r_wake():
    n = core.on_wake("wake notification")
    asyncio.ensure_future(relay_push(force_mac=True))
    return jresp({"ok": True, "resumed": n})


# --------------------------------------------------------------------------- publishing (manual only)
def keychain_token():
    if not core_mod.ALLOW_KEYCHAIN:     # test instance: never read the real publish token
        return None
    return os.environ.get("MLP_PUBLISH_TOKEN") or oslayer.read_secret(KEYCHAIN_SERVICE, "mlprogress", core_mod.DATA)


_token_cache = {"v": None, "t": 0}


def get_token():
    if _token_cache["v"] is None or time.time() - _token_cache["t"] > 600:
        _token_cache["v"], _token_cache["t"] = keychain_token(), time.time()
        if _token_cache["v"]:
            core.secrets.add(_token_cache["v"])     # never published, wherever it may have been pasted
    return _token_cache["v"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Requests to the public site carry the publish token. urllib would re-send the Authorization
    header to wherever a redirect points, so no redirect is followed: a 3xx is an error."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def http_json(method, url, payload=None, token=None, timeout=20):
    if token and not url.lower().startswith("https://"):
        raise ValueError("refusing to send the publish token to a non-https address")
    data = None if payload is None else dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "ml-progress-coordinator")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with _opener.open(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


def site():
    return core.settings()["public_site_url"]


PUBLISHER_EVENTS = ("Published snapshot to the public site", "Publishing failed")


def snapshot_hash(snap):
    """What auto-publish compares to decide whether anything changed. Left out: everything that moves
    on an idle dashboard (timestamps of heartbeats and reports, free RAM and the other Mac numbers)
    and the publisher's own activity lines, which used to make every publish look like a change."""
    s = {k: v for k, v in snap.items() if k not in ("generated_at", "server", "mac", "rev")}
    s["guard"] = {k: v for k, v in (snap.get("guard") or {}).items() if k in ("mode", "status", "headroom_gb")}
    s["sessions"] = [{k: v for k, v in x.items() if k != "last_heartbeat"} for x in snap.get("sessions") or []]
    s["jobs"] = [{k: v for k, v in x.items() if k != "last_progress_at"} for x in snap.get("jobs") or []]
    s["cloud"] = {b: ({k: v for k, v in c.items() if k != "reported_at"} if c else None)
                  for b, c in (snap.get("cloud") or {}).items()}
    s["events"] = [e for e in snap.get("events") or [] if not str(e.get("msg") or "").startswith(PUBLISHER_EVENTS)]
    return hashlib.sha256(dumps(s).encode()).hexdigest()


_publish_lock = threading.Lock()    # one snapshot at a time, from building it to the relay's answer


def _next_rev(above=0):
    """The next snapshot revision: always higher than the last one (kept in kv, so a restart goes on
    from there) and than `above`, and never lower than the clock in ms, so that a database restored
    from a backup does not start below what the public site already holds."""
    rev = max(int(db.kv_get("publish_rev", 0) or 0), int(above or 0)) + 1
    rev = max(rev, int(time.time() * 1000))
    db.kv_set("publish_rev", rev)
    return rev


def _publish_blocking(url, token, manual):
    """Worker thread. The lock is held from before the snapshot is built until the relay has answered:
    snapshots reach the public site one at a time and in the order they were built, each with a higher
    revision than the one before (the relay refuses a lower one), so an older snapshot can never
    replace a newer one, e.g. put a deleted tab back."""
    p = core.publish
    with _publish_lock:
        snap = core.public_snapshot()
        h = snapshot_hash(snap)
        if not manual and h == p.get("last_hash"):
            return {"ok": True, "skipped": "unchanged"}
        size = len(dumps(snap).encode())
        if size > MAX_SNAPSHOT_BYTES:
            res = {"ok": False, "status": 413,
                   "error": "the snapshot is %.1f MB, over the 4 MB the public site accepts; nothing was sent. "
                            "Shrink or mark private the largest panels, tables or tabs." % (size / 1048576.0)}
            p.update(last_ok=False, last_error=res["error"])
        else:
            try:
                rev = snap["rev"] = _next_rev()
                try:
                    http_json("POST", url + "/api/snapshot", {"snapshot": snap, "rev": rev}, token)
                except urllib.error.HTTPError as e:
                    if e.code != 409:
                        raise
                    # The site holds a higher revision than this database knows of (it was restored from
                    # a backup, or another coordinator published). This snapshot is the current state:
                    # go on from the site's number and try once more.
                    try:
                        theirs = int(json.loads(e.read() or b"{}").get("rev") or 0)
                    except Exception:
                        theirs = 0
                    LOG.warning("publish: the public site holds revision %s, ours was %s; publishing again above it", theirs, rev)
                    rev = snap["rev"] = _next_rev(above=max(rev, theirs))
                    http_json("POST", url + "/api/snapshot", {"snapshot": snap, "rev": rev}, token)
                p.update(last_at=now(), last_ok=True, last_error="", last_hash=h)
                res = {"ok": True, "bytes": size, "rev": rev}
            except Exception as e:  # noqa
                p.update(last_ok=False, last_error=relay_error(e))
                res = {"ok": False, "error": p["last_error"], "status": 502}
        db.kv_set("publish_status", p)
        core.event("%s" % PUBLISHER_EVENTS[0] if res["ok"] else "%s: %s" % (PUBLISHER_EVENTS[1], res["error"]),
                   level="info" if res["ok"] else "warn", source="user" if manual else "claude")
        return res


def relay_error(e):
    """A 401 from the public site means the publish token was rotated: forget the cached one, so the
    new token is read from the Keychain on the next request instead of 10 minutes later."""
    if isinstance(e, urllib.error.HTTPError) and e.code == 401:
        _token_cache["v"] = None
    return str(e)[:300]


async def publish_now(manual=True):
    """-> {ok: True, bytes, rev} | {ok: True, skipped} | {ok: False, error, status}. `status` is the HTTP
    status POST /publish answers with. Built and sent in a worker thread, one publish at a time."""
    url, token = site(), await asyncio.to_thread(get_token)
    p = core.publish
    if not url or not token:
        p.update(last_ok=False, last_error="not configured: set the public site URL and store the publish token (see public-site/README.md)")
        core.changed()
        return {"ok": False, "error": p["last_error"], "status": 400}
    return await asyncio.to_thread(_publish_blocking, url, token, manual)


@app.post("/publish")
async def r_publish():
    res = await publish_now(manual=True)
    return jresp({k: v for k, v in res.items() if k != "status"}, res.get("status", 200))


@app.get("/publish/preview")
async def r_preview():
    return await jthread(core.public_snapshot)


# --------------------------------------------------------------------------- control relay sync (cloud jobs)
_relay = {"last_mac_push": 0, "last_drain": 0, "last_full": time.time(), "push_failures": 0, "drain_failures": 0}
_relay_lock = threading.Lock()      # one control push at a time (held in the worker thread)
RELAY_REFRESH_S = 12 * 3600         # control docs expire at the relay after 30 days: re-push them
RELAY_PUSH_RETRY_MAX_S = 300        # cap exponential backoff at 5 min on sustained relay push failures
RELAY_DRAIN_EVERY_S = 60            # normal drain cadence while a cloud job is live
RELAY_DRAIN_RETRY_MAX_S = 300       # cap exponential backoff at 5 min on sustained relay drain failures


def _relay_push_wait_s():
    n = max(1, int(_relay.get("push_failures") or 1))
    return min(RELAY_PUSH_RETRY_MAX_S, RELAY_PUSH_RETRY_S * (2 ** min(n - 1, 6)))


def _relay_push_backing_off():
    failed_at = _relay.get("push_failed")
    if failed_at is None:
        return False
    return time.monotonic() - failed_at < _relay_push_wait_s()


def _relay_record_push_failure():
    _relay["push_failed"] = time.monotonic()
    _relay["push_failures"] = int(_relay.get("push_failures") or 0) + 1


def _relay_record_push_ok():
    _relay.pop("push_failed", None)
    _relay["push_failures"] = 0


def _relay_drain_interval_s():
    n = max(0, int(_relay.get("drain_failures") or 0))
    return min(RELAY_DRAIN_RETRY_MAX_S, RELAY_DRAIN_EVERY_S * (2 ** min(n, 4)))


FINAL_DRAIN_S = 7 * 86400          # the relay's lists expire after this (LIST_TTL): a final drain is not waited for longer


def cloud_jobs_live():
    """Cloud jobs whose progress we drain: not released, or released but being resumed (re-pushed), or
    only taken to be released because they were silent (Core.check_silent): for a day such a job is
    still listened for, so that one that was merely cut off is heard when it reports again. And finished
    ones (cancelled, done) whose lists at the relay may still hold what they sent before the end
    (jobs.final_drain): until a complete drain finds nothing for them (relay_drain, Core.final_drained),
    their late progress, metrics and events are applied (never a state change, see Core.progress)."""
    live = [j for j in core.active_jobs(cloud=True)
            if not j["released"] or j["desired"] == "running"
            or (j.get("presumed_gone") and (j["updated_at"] or 0) > time.time() - 86400)]
    # Archived notebooks can still have buffered results. A fresh report revives them.
    return live + core.archived_listen_jobs() + core.db.q("SELECT * FROM jobs WHERE state='finished' AND final_drain=1 AND backend IN ('colab','kaggle') "
                            "AND COALESCE(ended_at, updated_at, 0) > ? ORDER BY created_at", (time.time() - FINAL_DRAIN_S,))


def _relay_mac(force_mac):
    """-> (a live cloud job depends on the Mac being seen, the 'Mac seen' heartbeat is due now)."""
    live = [j for j in cloud_jobs_live() if j["state"] != "finished" and not j.get("archived_at")]
    mac_needed = any(j["needs_mac"] for j in live) or bool(core.settings()["pause_cloud_on_sleep"] and live)
    return mac_needed, bool(mac_needed and (force_mac or time.time() - _relay["last_mac_push"] > 60))


def _relay_push_blocking(url, token, force_mac):
    """Worker thread. The lock is held for the whole HTTP call and the payload is built only after
    the lock is taken, from the state at that moment: pushes reach the relay one at a time, each
    carrying everything known when it starts, so an older control doc can never land after a newer
    one (not even when the caller stopped waiting for a slow push, as /system/sleep does)."""
    with _relay_lock:
        # Take the marks before reading the jobs, not after the request: a job that changes again
        # while the request is in flight is marked again and pushed next round.
        dirty = set(core.relay_dirty)
        core.relay_dirty.difference_update(dirty)
        mac_needed, beat = _relay_mac(force_mac)
        if not dirty and not beat:
            return True
        jobs = {}
        for jid in dirty:
            j = core.job(jid, must=False)
            if j and j["token_hash"] and not j.get("archived_at"):
                jobs[j["token_hash"]] = core.relay_control_doc(j)
        payload = {"control": {"jobs": jobs}}
        if mac_needed or force_mac:
            payload["control"]["mac"] = {"last_seen": now(), "asleep": not core.mac_awake}
        try:
            http_json("POST", url + "/api/snapshot", payload, token)
            if "mac" in payload["control"]:
                _relay["last_mac_push"] = time.time()
            _relay_record_push_ok()
            return True
        except Exception as e:  # noqa
            core.relay_dirty.update(dirty)      # push again later
            _relay_record_push_failure()
            LOG.warning("relay push failed: %s", relay_error(e))
            return False


async def relay_push(force_mac=False):
    """Push control docs for changed cloud jobs. Writes only on change (plus a 60 s 'Mac seen'
    heartbeat while a cloud job depends on the Mac being awake, and a full refresh every 12 h).
    -> False when something was to be pushed and could not be (no relay, no publish token, the relay
    did not take it: it stays marked and is tried again), else True."""
    url = site()
    if not url:
        return not core.relay_dirty
    if time.time() - _relay["last_full"] > RELAY_REFRESH_S:
        _relay["last_full"] = time.time()
        core.relay_dirty.update(j["id"] for j in core.active_jobs(cloud=True))
    if not core.relay_dirty and not _relay_mac(force_mac)[1]:
        return True
    token = await asyncio.to_thread(get_token)
    if not token:
        _relay_record_push_failure()
        return False
    return await asyncio.to_thread(_relay_push_blocking, url, token, force_mac) is not False


DRAIN_MAX_BYTES = 2 * 1000 * 1000      # asked for per drain request
DRAIN_MAX_PAGES = 100                  # per round; the next round goes on where this one stopped
DRAIN_MAX_S = 30                       # ...and so does a round that takes longer than this (a backlog after a long
                                       # sleep): control pushes and the 'Mac seen' heartbeat share this loop


async def relay_drain():
    """Fetch buffered cloud progress (only while a cloud job is live). The relay keeps what it hands out
    until it is acknowledged: a page of at most 2 MB is read (`start` says where in the job list to go
    on, so every job gets its turn however many there are), applied (each item once, see
    Core.apply_relay_items), and only then acknowledged, by the number of items read per list, so that
    items the job appended meanwhile stay. A response or an acknowledgement that gets lost costs
    nothing: the same items come again and are skipped. An older relay (no `read` in its answer) has
    already deleted what it returned: one request, everything applied, no acknowledgement."""
    url = site()
    live = cloud_jobs_live()
    if not live:
        return
    if not url:
        core.drain_pass(False)      # a drain that cannot run: what earlier drains showed says nothing about now
        return
    token = await asyncio.to_thread(get_token)
    if not token:
        core.drain_pass(False)
        return
    by_hash = {j["token_hash"]: j["id"] for j in live if j["token_hash"]}
    hashes = sorted(by_hash)
    k = _relay.get("drain_from", 0) % max(1, len(hashes))      # where the last round had to stop (0: it finished)
    hashes = hashes[k:] + hashes[:k]
    start, complete, t0, failed_http = 0, False, time.monotonic(), False
    whole = True        # no page of this round said that the relay could not read a job's buffer (`failed`)
    had = set()         # jobs for which this round fetched anything (a finished one is drained again next round)
    for _page in range(DRAIN_MAX_PAGES):
        if time.monotonic() - t0 > DRAIN_MAX_S:
            break
        try:
            res = await asyncio.to_thread(http_json, "POST", url + "/api/progress-drain",
                                          {"jobs": hashes, "max_bytes": DRAIN_MAX_BYTES, "start": start}, token)
        except Exception as e:  # noqa
            failed_http = True
            LOG.warning("relay drain failed: %s", relay_error(e))
            break
        if not isinstance(res, dict):
            break
        read = res.get("read") if isinstance(res.get("read"), dict) else None
        acks, clean = {}, True
        # A job whose buffer the relay could not read is not in `items`, and what it sent is still
        # there: such a round proves nothing about a job being silent, whatever else it fetched.
        nfail = res.get("failed")
        if isinstance(nfail, (int, float)) and not isinstance(nfail, bool) and nfail > 0:
            whole = False
        for h, items in (res.get("items") or {}).items():
            jid = by_hash.get(h)
            if not jid or not isinstance(items, list):
                continue
            if items:
                had.add(h)
            if await _apply_drained(jid, items):
                if read is not None and isinstance(read.get(h), dict):
                    acks[h] = read[h]
            else:
                clean = False       # (never acknowledged: its items are fetched again)
        if read is None:            # older relay
            complete = clean and whole
            break
        if acks:
            try:
                await asyncio.to_thread(http_json, "POST", url + "/api/progress-drain", {"ack": acks}, token)
            except Exception as e:  # noqa
                failed_http = True
                LOG.warning("relay drain: acknowledgement failed (the items come again and are skipped): %s", relay_error(e))
                break
        nxt = res.get("next")
        if nxt is None:
            complete = clean and whole
            break
        if not isinstance(nxt, int) or isinstance(nxt, bool) or not 0 <= nxt < len(hashes) or not clean or \
                (nxt <= start and not acks):
            break                   # an answer that makes no sense, a failed job, or no way forward
        start = nxt
    _relay["drain_failures"] = int(_relay.get("drain_failures") or 0) + 1 if failed_http else 0
    _relay["drain_from"] = 0 if complete else (k + start) % max(1, len(hashes))
    core.drain_pass(complete, jobs=list(by_hash.values()))      # (the jobs this pass asked the relay about)
    if complete:
        # a complete round that found nothing for a finished job: its lists are empty, its final drain is done
        core.final_drained([jid for h, jid in by_hash.items() if h not in had])


async def _apply_drained(jid, items):
    """One job's drained items. The metrics items (nearly all of the volume: ~90 us per metric row)
    are inserted in a worker thread, one transaction per item, so the event loop keeps answering.
    State, progress and event items change jobs, which the HTTP handlers do too: they are applied
    here on the loop, in line with them. -> False if something could not be applied (do not ack)."""
    items = [it for it in items if isinstance(it, dict)]
    mets = [it for it in items if it.get("kind") == "metrics"]
    ok = core.apply_relay_items(jid, [it for it in items if it.get("kind") != "metrics"], "p")
    await asyncio.sleep(0)
    if mets:
        ok = await asyncio.to_thread(core.apply_relay_items, jid, mets, "m") and ok
    return ok


# --------------------------------------------------------------------------- background loops
async def loop_fast():
    """Sample, guard, throttle, schedule and push sys every second while limiting usage, else every two."""
    last_wall, last_mono = time.time(), oslayer.awake_clock()
    n = 0
    while True:
        await asyncio.sleep(1.0 if core.throttle_active() else 2.0)
        try:
            wall, mono = time.time(), oslayer.awake_clock()      # this clock stops during sleep, the wall clock does not
            if (wall - last_wall) - (mono - last_mono) > 20:
                core.on_wake("clock gap of %ds" % (wall - last_wall))
            last_wall, last_mono = wall, mono
            core.check_awake()
            sample = await asyncio.to_thread(sysmon.sample, gpu_fast=core.gpu_cap["limit_pct"] > 0)
            core.guard_tick(sample)
            heat_step()
            core.schedule()
            n += 1
            if n % 3 == 0:
                core.check_jobs()
            if n % 5 == 0:
                core.reap()
            if n % 30 == 0:
                core.periodic_checks()
            if clients:
                broadcast("event: sys\ndata: %s\n\n" % dumps({"mac": core.mac_view(), "guard": core.guard,
                                                                "heat": core.heat, "cpu_cap": core.cpu_cap,
                                                                "gpu_cap": core.gpu_cap, "ts": wall}))
        except Exception:
            LOG.exception("fast loop")


async def loop_broadcast():
    while True:
        await asyncio.sleep(0.25)
        if core.dirty and clients:
            core.dirty = False
            try:
                # Build at most one frame of each requested size, independent of tab count.
                for compact in {getattr(q, "compact", False) for q in clients}:
                    payload = await asyncio.to_thread(lambda: dumps(core.build_state(compact)))
                    broadcast("event: state\ndata: %s\n\n" % payload, compact=compact)
            except Exception:
                LOG.exception("broadcast")
        elif core.dirty and not clients:
            core.dirty = False


RELAY_PUSH_EVERY_S = 0.5     # how soon a changed control doc goes to the relay
RELAY_PUSH_RETRY_S = 5       # ...and how long to wait after a push that could not be made


async def loop_relay():
    """A change a cloud job has to hear about (Pause, Resume, Cancel, the keep-warm time) goes to the
    relay within half a second, whatever the slow loop is doing. It used to wait for the slow loop's
    next round: 5 s, or as long as a drain round took (up to DRAIN_MAX_S and more on a slow network).
    In that time the relay still handed out the old control doc: a notebook relaunched right after
    Resume read "paused" and held (and, with a short keep-warm time, released its runtime again). Only
    marked jobs are pushed here; the 'Mac seen' heartbeat and the 12 h refresh stay with the slow loop,
    and so does trying again after a push that could not be made (no token, relay unreachable)."""
    while True:
        await asyncio.sleep(RELAY_PUSH_EVERY_S)
        if not core.relay_dirty or _relay_push_backing_off():
            continue
        try:
            ok = await relay_push()
        except Exception:
            LOG.exception("relay loop")
            ok = False
        if not ok:      # (no relay configured: nothing is ever pushed, and nothing needs looking at twice a second)
            await asyncio.sleep(min(_relay_push_wait_s(), RELAY_PUSH_RETRY_S))


async def loop_slow():
    """Relay 'Mac seen' heartbeat and refresh (control docs of changed jobs go out from loop_relay),
    progress drain (60 s, only with live cloud jobs, backing off on consecutive failures), Kaggle
    relaunches, hourly housekeeping. Nothing here publishes a snapshot: that happens only when Publish
    is pressed (POST /publish)."""
    while True:
        await asyncio.sleep(5)
        try:
            core.housekeeping()         # retention; does nothing more than once an hour
        except Exception:
            LOG.exception("housekeeping")
        try:
            if not _relay_push_backing_off():
                await relay_push()
            if time.time() - _relay["last_drain"] >= _relay_drain_interval_s():
                _relay["last_drain"] = time.time()
                await relay_drain()
            kaggle_dispatch()
        except Exception:
            LOG.exception("slow loop")


_kaggle_running = set()


def _kaggle_wanted(jid, gen=None):
    """The job still waits for its re-push: not paused, cancelled or finished since it was queued
    (and, with `gen`, not resumed again since: that is another launch)."""
    j = core.job(jid, must=False)
    if not (j and j["backend"] == "kaggle" and j["state"] == "resuming" and j["desired"] == "running"):
        return None
    return j if gen is None or int(j.get("launch_gen") or 0) == gen else None


async def kaggle_repush(jid):
    """Re-push one Kaggle notebook. The job is read again right before the push and right after it:
    a pause or cancel that arrived in between wins, and a failed push never touches a job that is no
    longer waiting for it (it used to turn a cancelled, finished job into needs_relaunch)."""
    j = _kaggle_wanted(jid)
    if jid in _kaggle_running or not j:
        return
    gen = int(j.get("launch_gen") or 0)     # this task pushes this launch and no other (see Core.kaggle_push)
    _kaggle_running.add(jid)
    try:
        ok, msg = await asyncio.to_thread(core.kaggle_push, jid, gen)     # up to 5 min: never on the slow loop
    except Exception as e:  # noqa
        ok, msg = False, str(e)
    finally:
        _kaggle_running.discard(jid)
    try:
        j = _kaggle_wanted(jid, gen)
        if j is None or ok is None:         # called off, or a newer Resume owns the job now
            return
        if ok == "wait":                    # not admitted any more (backend off, lease gone): back in the line
            core.kaggle_wait(jid, gen, msg)
            return
        if not ok:
            core._job_update(j, {"state": "needs_relaunch"}, "Kaggle re-push failed for '%s': %s" % (j["label"], msg), level="warn")
            core.release_job_leases(jid, "job stopped")
        else:
            core.event("Kaggle notebook for '%s' re-pushed with its previous output attached; it reports the step "
                       "it resumes from when it starts" % j["label"],
                       session_id=j["session_id"], tab_id=j["tab_id"], private=bool(j["private"]), job_id=jid)
    except Exception:
        LOG.exception("kaggle re-push of %s", jid)


def kaggle_dispatch():
    """Start a task per queued Kaggle re-push and return at once, so relay heartbeats, control pushes
    and drains keep their rhythm while `kaggle kernels pull/push` runs."""
    for jid in list(core.pending_kaggle):
        if jid in _kaggle_running:
            continue        # a newer Resume while a push is under way: it stays queued until that one is done
        core.pending_kaggle.discard(jid)
        asyncio.ensure_future(kaggle_repush(jid))


async def loop_sleepwatch():
    """Run the Swift power watcher; it calls /system/sleep and /system/wake itself."""
    while True:
        # the watcher posts to :7777, so a test instance never runs it
        if not os.path.exists(SLEEPWATCH) or os.environ.get("MLP_NO_SLEEPWATCH") or ISOLATED:
            await asyncio.sleep(60)
            continue
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            proc = await asyncio.create_subprocess_exec(SLEEPWATCH, str(os.getpid()),
                                                        stdout=open(os.path.join(LOG_DIR, "sleepwatch.log"), "ab"),
                                                        stderr=asyncio.subprocess.STDOUT)
            await proc.wait()
        except Exception:
            LOG.exception("sleepwatch")
        await asyncio.sleep(5)


_throttler = {"thread": None}


def heat_step():
    """One tick of the fan limit. On its own: if it fails, everything it slowed is let go, and the rest of
    the 2 s loop (the scheduler, the job checks) carries on. -> it worked."""
    if _stopping["v"]:
        return True                 # on the way out: everything was let go (_on_stopping), nothing is slowed again
    try:
        core.heat_tick()
        throttle_kick()
        return True
    except Exception:
        LOG.exception("fan limit")
        try:
            core.heat_release_all("an error in the fan limit; see logs/coordinator.log")
        except Exception:
            LOG.exception("fan limit: release")
        return False


def _throttle_run():
    """The fan limit's slices (levels 2-5): stop, wait, continue, in a thread of its own, so that a busy
    event loop can never leave a job stopped. It ends when there is nothing to slice."""
    try:
        while core.throttle_cycle():
            pass
    except Exception:
        LOG.exception("fan limit slices")


def throttle_kick():
    t = _throttler["thread"]
    if core.throttle_plan and (t is None or not t.is_alive()):
        t = _throttler["thread"] = threading.Thread(target=_throttle_run, name="mlp-fan-limit", daemon=True)
        t.start()


def heat_stop():
    """On the way out: everything the fan limit slowed is continued and back at normal priority, and the
    slicing thread has finished its slice (it continues what it stopped) before the process goes."""
    try:
        core.heat_shutdown()
        t = _throttler["thread"]
        if t is not None and t.is_alive():
            t.join(timeout=core_mod.HEAT_SLICE_S + 3)
        core.heat_shutdown()
    except Exception:
        LOG.exception("fan limit shutdown")


async def loop_fanwatch():
    """Run the fan monitor (sleepwatch/fanwatch: one JSON line every 5 s, it exits when this process
    dies) and hand its lines to the core. The pipe is read by the event loop's own I/O, nothing blocks
    and nothing polls. If it dies it is started again, at most once a minute. A test instance does not
    start it (MLP_ALLOW_FANWATCH=1 does)."""
    while True:
        t0 = time.monotonic()
        if not core_mod.ALLOW_FANWATCH or not os.path.exists(FANWATCH):
            await asyncio.sleep(FANWATCH_RESTART_S)
            continue
        try:
            proc = await asyncio.create_subprocess_exec(FANWATCH, str(os.getpid()), "--interval", "2",
                                                        stdin=asyncio.subprocess.DEVNULL,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError:      # a line longer than the reader's buffer: dropped, the next one is read
                    continue
                if not line:
                    break
                core.fan_sample(line)
            await proc.wait()
        except Exception:
            LOG.exception("fanwatch")
        await asyncio.sleep(max(1.0, FANWATCH_RESTART_S - (time.monotonic() - t0)))


@app.on_event("shutdown")
async def shutdown():
    heat_stop()


atexit.register(heat_stop)


@app.on_event("startup")
async def startup():
    db.x("UPDATE sessions SET last_heartbeat=? WHERE status='active'", (now(),))  # restart grace
    core.on_startup()       # relay marks and queued Kaggle pushes only lived in memory
    try:
        core.housekeeping(force=True)   # retention: once at startup, then hourly from the slow loop
    except Exception:
        LOG.exception("housekeeping")
    core.event("Coordinator started (pid %d)" % os.getpid())
    core.heat_live = True       # the real thing: keep a watchdog for whatever the fan limit slows
    _loop["v"] = asyncio.get_running_loop()
    for coro in (loop_fast(), loop_broadcast(), loop_slow(), loop_relay(), loop_sleepwatch(), loop_fanwatch()):
        asyncio.ensure_future(coro)


# --------------------------------------------------------------------------- website
if os.path.isdir(WEB_DIST):
    app.mount("/", StaticFiles(directory=WEB_DIST, html=True), name="web")
else:
    @app.get("/")
    async def placeholder():
        return HTMLResponse("<body style='background:#0b0d10;color:#ddd;font-family:sans-serif'>"
                            "<h1>ML Progress</h1><p>Coordinator running; dashboard not built yet "
                            "(in the ML Progress folder: cd web &amp;&amp; npm ci &amp;&amp; npm run build).</p></body>")
