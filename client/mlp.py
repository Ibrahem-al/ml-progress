"""mlp.py - ML Progress job helper. Works on macOS, Windows, Linux, Google Colab and Kaggle.

Dependencies: Python stdlib (+ `requests` if installed; falls back to urllib). torch/numpy optional.

    import mlp
    ctl = mlp.init(label="resnet18-cifar", explanation="Train ResNet18 on CIFAR-10 with cosine LR",
                   checkpoint_dir="./ckpt", session_id=SID, tab_id=TID,
                   total_steps=10000, resume_cmd="python train.py")        # on this computer (talks to 127.0.0.1:7777)
    # cloud: mlp.init(..., backend="kaggle", relay_url="https://<site>.vercel.app", job_token=TOKEN,
    #                 checkpoint_dir="/kaggle/working/ckpt")              # or /content/drive/MyDrive/... on Colab
    # checkpoint_dir defaults to ./checkpoints/<label>; private=True registers the job private
    state = {"model": model, "optimizer": opt, "scheduler": sched, "scaler": scaler,
             "step": 0, "epoch": 0, "batch": 0}
    ctl.restore(state)                    # loads the latest checkpoint into the live objects, if any
    sampler = mlp.ResumableSampler(len(ds), seed=0, state=state)  # exact dataloader position on resume
    while state["epoch"] < EPOCHS:
        for batch in loader:              # loader built with sampler=sampler
            ...train...
            ctl.log(loss=loss.item())     # metrics (batched, sent to the dashboard)
            ctl.step(state)               # once per step: increments state["step"], state["batch"];
                                          # checkpoints by compute time; handles pause/resume/cancel
        ctl.epoch_end(state, metric=val_acc, mode="max")   # saves, keeps best (every save honours stop-after-save)
    ctl.finish(state)

Long phases: checkpoints happen only inside these hooks. Inside anything long that runs between two of them
(a validation pass, building a dataset, a long eval), call `ctl.checkpoint_if_due(state)` every few minutes:
it saves when a save is due and honours pause/stop requests, like step(). mlp.py also saves early when the
time since the last save + the longest recent step + the time a save takes would pass 15 minutes, and
warns once (a dashboard event) when one step takes longer than 3 minutes.

Checkpoints record the job label and a run id, and each gets a sidecar `<file>.json` (label, run_id, step,
sha256). One run owns a checkpoint_dir (`.mlp_owner.json`): a second run with another run id (e.g. another
session using the same label) is refused with an error while the owner is live (saved within 2 checkpoint
intervals) unless init(..., allow_foreign=True); restore() never adopts another run's checkpoint, and best.pt
and pruning touch only this run's files. restore() refuses a checkpoint saved under another label or run (it
warns and training starts fresh) unless restore(state, allow_foreign=True); checkpoints from older mlp.py
versions, without that record, are accepted from checkpoint_dir itself. On Kaggle, when checkpoint_dir holds
no checkpoint, restore() copies the newest one from this notebook's own previous output (only the mount
/kaggle/input/<notebook>/<same path below /kaggle/working>; the notebook is named by the control doc's
`kaggle_slug`, init(kaggle_slug="user/notebook") or MLP_KAGGLE_SLUG, never guessed) and resumes from it, but
only a file whose sidecar matches this job's label and run id and whose sha256 matches: nothing there is
unpickled before. The first progress report says which step the run resumed from (`resumed_from_step`, 0 for a
fresh start). If restore() finds nothing although the coordinator knows the job got further
(`expected_step` > 0), the run holds before training until the user presses Resume again (`fresh_start`). If it
restores a step below the control's `min_restore_step` (the oldest step the job may resume from without the user's
OK; null when unknown or once the user accepted), it holds before training the same way, until Resume
(`accept_older`); a control that can't be read is replaced by the kept one for this.
A job the coordinator knows to be paused is held in init()/restore(), before the first step. The job file keeps
the last control received (with the time it was last confirmed), any hold in progress and when the job was last seen
paused: an existing job (Mac: its job id is known; cloud: a job file of this job) that can't reach the coordinator /
relay at start (or that the relay answers "unknown job") retries for 2 minutes with backoff, then holds if that kept
control said paused or a hold was pending, or if it is missing, more than 10 minutes old or older than the last
pause seen (until a control is read); else it trains with a warning event. A brand-new job may start without any
control (a warning). A Mac job the coordinator lost (a reset) is registered again, and paused at once if it was held.
The run id in the job file is adopted only by the same job (the same job id, or for cloud jobs the same job token,
recorded as a fingerprint, never the token). The owner file records the writing process (pid, start time, host):
a second live process for the same run is refused unless allow_foreign.
Pause: when the coordinator (or relay) asks, step() saves, reports `paused`, then blocks until resume
(or, if asked to free memory / the Colab keep-warm window ends, saves and exits cleanly so the job
can be relaunched with `resume_cmd`). A relaunched process reattaches to the same job automatically.
Kaggle jobs are never released for keep-warm: a paused Kaggle job keeps its runtime until Resume, cancel, a stop
or Kaggle's own session limit. A Colab runtime is released only when its checkpoint is safe outside it:
checkpoint_dir inside the mounted Google Drive (/content/drive) and the last checkpoint reading back as saved (size,
sha256); otherwise it stays paused ("checkpoint is not on Google Drive; not releasing the runtime"). Step times
measured while the coordinator slows the job down (control `throttle` > 0, the fan limit) are not used for the
long-step warning, but still count, at their full length, for the early save (the bound must hold while slowed).
In an interactive notebook (an IPython kernel), a stop or keep-warm exit ends the cell, not the kernel: the report
says so (`process_alive`).

SIGTERM (the coordinator's guard force-stopping a job that did not answer, `kill`, a shutdown): the next
step()/epoch_end() saves and exits cleanly, like a request to save and stop. The handler is installed
only from the main thread and only if SIGTERM still has its default handler; a second SIGTERM ends the
process at once.

Cloud jobs talk to the relay with the job token in an `Authorization: Bearer` header (/api/job/control,
/api/job/progress), never in the URL (there is no fallback to the older token-in-path routes: a relay without
/api/job/ must be redeployed). Redirects are never followed (the token must not go elsewhere). When the relay's
buffer for the job is full (429, your computer hasn't collected it), metrics wait in a bounded on-disk spool of the run,
<checkpoint_dir>/.mlp_spool-<run_id>.jsonl (at most 200 MB, oldest dropped with a warning naming how many), and are
sent later; more than 5000 metrics between two sends also go there (never dropped in memory). A run never touches
another run's spool; one that an earlier run of the same job left is delivered by the next run. Events go at most 20
items per request (the relay's limit), and those the relay refuses (its events list is full) wait in
<checkpoint_dir>/.mlp_events-<run_id>.jsonl. finish() waits for a report in flight, delivers the metrics backlog
(retrying for up to 2 minutes), then reports finished; what could not be delivered is reported as "N metrics not
delivered" and stays in the spool file.

Self-test: python mlp_selftest.py   (kill -9 mid-run, resume, compare with an uninterrupted run)
"""
import collections
import glob
import hashlib
import json
import math
import os
import pickle
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import warnings
warnings.filterwarnings("ignore", message=".*OpenSSL.*")
try:
    import requests as _rq
except Exception:  # pragma: no cover
    _rq = None
import urllib.request
from urllib.parse import urlsplit

__all__ = ["init", "step", "log", "epoch_end", "finish", "checkpoint_if_due", "Controller", "ResumableSampler"]

DEFAULT_URL = os.environ.get("MLP_URL", "http://127.0.0.1:7777")
JOB_FILE = "mlp_job.json"
CKPT_RE = re.compile(r"^ckpt-(\d+)(?:-[0-9a-f]{12})?\.pt$")   # ckpt-<step>.pt, or ckpt-<step>-<run id>.pt
MAX_CKPT_MIN = 15.0          # never more than 15 min of work lost to a crash or a forced stop
RELAY_CHUNK = 59000          # bytes of metrics per relay item, so each item stays below 60 KB (relay limit 64 KB)
RELAY_ITEMS = 20             # the relay keeps at most 20 items per request
RELAY_ITEM_MAX = 64 * 1024   # the relay drops an item whose JSON (with its received_at) is longer than this
MAX_LOSS_S = 60.0 * MAX_CKPT_MIN   # the bound: time since the last save + the next step + a save
LONG_STEP_S = 180.0          # a step (time between two hooks) longer than this gets one warning event
RECENT_STEPS = 20            # the longest of the last RECENT_STEPS steps is the "longest recent step"
KAGGLE_WORKING = "/kaggle/working"   # Kaggle's output dir: the next version sees it under KAGGLE_INPUT
KAGGLE_INPUT = "/kaggle/input"
OWNER_FILE = ".mlp_owner.json"     # which run owns checkpoint_dir
SPOOL_FILE = ".mlp_spool.jsonl"    # the shared metrics spool of an older mlp.py (taken over only if all of it is this run's)
SPOOL_FMT = ".mlp_spool-%s.jsonl"  # cloud: metrics the relay could not take yet, one spool per run
SPOOL_MAX = 200 * 1024 * 1024
SPOOL_BATCH = 4 * 1024 * 1024      # spooled bytes sent per round-trip (a few relay requests)
CONTROL_RETRY_S = 120.0            # how long a failing first control read is retried before training (an existing job)
CONTROL_STALE_S = 600.0            # a kept control older than this is not trained on without a new read
AUTH_HOLD = "waiting for its control"   # the hold of an existing job whose kept control can't be trusted
OLDER_HOLD = "older checkpoint"    # the hold of a restore below the control's min_restore_step
EVENTS_FILE = ".mlp_events.jsonl"  # the shared events file of an older mlp.py (taken over only if all of it is this run's)
EVENTS_FMT = ".mlp_events-%s.jsonl"   # cloud: events the relay refused (its events list is full), sent later; per run
COLAB_DRIVE = "/content/drive"     # where Colab mounts Google Drive: a released runtime keeps only what is there
EVENTS_MAX = 1000                  # events kept waiting at most (the oldest go first, counted)
MEM_METRICS = 5000                 # metrics held in memory between sends (cloud: more go to the disk spool)
FLUSH_S = 120.0                    # finish(): how long undelivered metrics are retried before 'finished' is sent
OTHER_HOST_LIVE_S = 180.0          # an owner file of this run written on another machine this recently: still live
HOST = socket.gethostname()
_ctl = None


def _now():
    return time.time()


def _finite(x):
    """Copy of x with NaN/inf floats replaced by None: strict JSON parsers (the relay) reject NaN."""
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {k: _finite(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_finite(v) for v in x]
    return x


def _relay_url_ok(url):
    """The job token is sent to the relay: https only. Plain http is allowed only for
    127.0.0.1 / localhost (tests with a local stub relay). The host is parsed, not prefix-matched."""
    try:
        u = urlsplit(url)
        host = u.hostname
    except ValueError:
        return False
    if u.scheme == "https":
        return bool(host)
    return u.scheme == "http" and host in ("127.0.0.1", "localhost")


def _item_size(m):
    """Upper bound of the length the relay measures for a one-metric item: compact JSON, ASCII-escaped,
    with the received_at it adds."""
    return len(json.dumps({"kind": "metrics", "metrics": [_finite(m)], "received_at": 1e12 + 0.123456},
                          separators=(",", ":"), default=str))


def _chunks(metrics, limit=RELAY_CHUNK):
    """Split metrics into lists whose JSON stays below `limit` bytes. A metric too big for any relay item
    (over its 64 KB limit on its own) is dropped with a warning: the relay would drop it silently."""
    out, cur, size = [], [], 0
    for m in metrics:
        n = len(json.dumps(m, default=str)) + 2
        if n > limit and _item_size(m) > RELAY_ITEM_MAX:
            sys.stderr.write("[mlp] dropped metric %r at step %s: %d bytes, over the relay's 64 KB limit "
                             "(a very long run or metric name?)\n" % (str(m.get("name"))[:60], m.get("step"), n))
            continue
        if cur and size + n > limit:
            out.append(cur)
            cur, size = [], 0
        cur.append(m)
        size += n
    if cur:
        out.append(cur)
    return out


def _status(e):
    return getattr(getattr(e, "response", None), "status_code", None) or getattr(e, "code", None)


def _err_json(e):
    """The JSON body of an HTTP error response (dict/list), or None (no response, or not JSON: e.g. a hosting
    platform's own "not found" page). Read once and kept on the exception."""
    if not hasattr(e, "_mlp_body"):
        body = None
        try:
            resp = getattr(e, "response", None)
            raw = resp.content if resp is not None else (e.read() if hasattr(e, "read") else None)
            body = json.loads(raw) if raw else None
        except Exception:
            body = None
        try:
            e._mlp_body = body
        except Exception:
            return body
    return e._mlp_body


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None              # urllib then raises HTTPError with the 3xx status


_opener = urllib.request.build_opener(_NoRedirect)


def _http(method, url, payload=None, timeout=10, headers=None):
    """Redirects are not followed (a 3xx raises): the relay gets the job token, which must not travel on."""
    data = None if payload is None else json.dumps(payload, default=str).encode()
    h = {"Content-Type": "application/json", "User-Agent": "mlp-client"}
    if headers:
        h.update(headers)
    if _rq is not None:
        r = _rq.request(method, url, data=data, timeout=timeout, headers=h, allow_redirects=False)
        if 300 <= r.status_code < 400:
            raise _rq.HTTPError("%d redirect not followed" % r.status_code, response=r)
        r.raise_for_status()
        return r.json() if r.content else {}
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    with _opener.open(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


def _safe_label(label):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(label)).strip("-.")[:80] or "job"


_FALLBACK_JOB_LABEL = "Managed training job"
_MAX_JOB_LABEL_LEN = 120
_MAX_EXPLANATION_LEN = 600
_URL_SECRET_PARAMS = {
    "sig", "signature", "token", "access_token", "key", "apikey", "api_key", "auth", "policy",
    "key-pair-id", "se", "sp", "sv", "sr", "skoid", "sktid", "code", "password", "secret",
}
_URL_SECRET_PREFIXES = ("x-amz-", "x-goog-")
_WEBHOOK_RE = re.compile(
    r"(?i)https://(?:hooks\.slack\.com/(?:services|workflows|triggers)"
    r"|(?:[\w-]+\.)?discord(?:app)?\.com/api/webhooks)/[^\s'\"<>)]+"
)
_URL_RE = re.compile(r"(?i)\bhttps?://[^\s'\"<>)]+")
_URL_USERINFO_RE = re.compile(r"(?i)^(https?://)[^/?#@\s]+@")
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}(?:\.[A-Za-z0-9_-]*)?")
_PREFIX_SECRET_RE = re.compile(
    r"\b(?:sk|pk|ghp|gho|ghs|ghu|ghr|github_pat|hf|xox[abprs]|AKIA|AIza)[-_A-Za-z0-9]{12,}"
)
_KEYVAL_SECRET_RE = re.compile(
    r"(?i)(\b[A-Za-z0-9_]*?(?:token|secret|password|passwd|api[_-]?key|auth[_-]?key|access[_-]?key|private[_-]?key))"
    r"([\"']?\s*[=:]\s*)(?!\[secret\])(?:\"[^\"]*\"|'[^']*'|\S+)"
)
_KEYQUOTE_SECRET_RE = re.compile(r"(?i)\b(secret|password|passwd)\s+(?:\"[^\"\n]*\"|'[^'\n]*')")
_HEX_SECRET_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z])")
_OPAQUE_SECRET_RE = re.compile(r"(?<![A-Za-z0-9_\-])[A-Za-z0-9_\-]{32,}(?![A-Za-z0-9_\-])")
_WORDY_RE = re.compile(r"[a-z]{6}")
_PATH_ROOTS = (
    r"(?:(?:/Users|/home|/private|/var/folders|/Volumes|/content/drive|/kaggle|/tmp|/opt)"
    r"|(?<![\w.\-])(?:/root|/content|/mnt|/workspace|/var|/etc|/Library|/usr|/Applications|/System|/data|/srv|/nix|/proc)"
    r"|~|\.\.|\.)/"
)
_WIN_DRIVE = r"(?<![A-Za-z0-9/])[A-Za-z]:(?:\\{1,2}|/(?!/))(?=[^\s\\/'\"),;])"
_QPATH_RE = re.compile(r"""(["'])(?:%s|%s)(?:(?!\1)[^\n])*\1""" % (_PATH_ROOTS, _WIN_DRIVE))
_PATH_RE = re.compile(r"(?:^|(?<=[\s(\"'=:,]))(?:%s(?:\\ |[^\s'\"),;])*)" % _PATH_ROOTS)
_WPATH_RE = re.compile(r"(?:^|(?<=[\s(\"'=:,]))(?:%s[^\s'\"),;]*)" % _WIN_DRIVE, re.I)
_SHELL_OPS_RE = re.compile(r"(?:&&|\|\||\s\|\s|\$\(|`|2>&1|>>|>/|\s<\s)")
_SHELL_WORD_RE = re.compile(r"^(?:cd|export|source|mkdir|rm|cp|mv|echo|sleep)\s|^(?:done|fi)$")
_CLI_BIN_RE = re.compile(
    r"^(?:python(?:\d+(?:\.\d+)?)?|pytest|bash|sh|zsh|fish|node|npm|npx|pnpm|yarn|uv|pip3?|cargo|rustc|"
    r"go|make|cmake|xcodebuild|swift|curl|wget|ffmpeg|ffprobe|blender|git|docker|kubectl|ssh|scp|rsync|"
    r"cat|grep|rg|find|awk|sed|perl|ruby|java|javac|gcc|clang|g\+\+|playwright|vitest|jest|eslint|tsc|"
    r"next|vite|env|sudo|nohup|timeout)\b",
    re.I,
)
_ENV_ASSIGN_START_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=\S+")
_FLAG_ASSIGN_RE = re.compile(r"(?:^|\s)--?[A-Za-z][A-Za-z0-9_-]*=\S+")
_FLAG_TOKEN_RE = re.compile(r"(?:^|\s)(?:--[A-Za-z][A-Za-z0-9_-]*|-[A-Za-z]{1,4})(?=\s|$)")
_SCRIPT_ARG_RE = re.compile(r"(?:\.(?:py|sh|zsh|bash|js|ts|cjs|mjs|rb|pl)\b|/)", re.I)
_FILLER_WORDS = {
    "a", "an", "the", "my", "this", "that", "some", "for", "of", "to", "in", "on", "with", "and", "or",
    "run", "running", "do", "doing", "exec", "execute", "job", "task", "cmd", "command", "script", "work",
    "process", "managed", "tracked", "background", "training", "temp", "tmp", "test", "testing", "default",
    "misc", "stuff", "thing", "foo", "bar", "wip", "none", "n/a", "untitled", "mlp", "local",
}


def _clean_ws(s):
    if s is None:
        return ""
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(s))
    return re.sub(r"\s+", " ", s).strip()


def _scrub_opaque(m):
    tok = m.group(0)
    if _WORDY_RE.search(tok):
        return tok
    classes = sum(bool(re.search(p, tok)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[_-]"))
    return "[secret]" if classes >= 2 else tok


def _scrub_url(m):
    u = _URL_USERINFO_RE.sub(r"\1[secret]@", m.group(0))
    for sep in ("?", "#"):
        if sep in u:
            head, tail = u.split(sep, 1)
            parts = []
            for piece in tail.split("&"):
                if "=" in piece:
                    k, v = piece.split("=", 1)
                    kl = k.strip().lower()
                    if v and (kl in _URL_SECRET_PARAMS or kl.startswith(_URL_SECRET_PREFIXES)):
                        parts.append(k + "=[secret]")
                    else:
                        parts.append(piece)
                else:
                    parts.append(piece)
            u = head + sep + "&".join(parts)
    return u


def _sanitize_plain(s):
    s = _clean_ws(s)
    if not s:
        return ""
    s = _WEBHOOK_RE.sub("[secret]", s)
    s = _URL_RE.sub(_scrub_url, s)
    s = _BEARER_RE.sub(r"\1 [secret]", s)
    s = _JWT_RE.sub("[secret]", s)
    s = _PREFIX_SECRET_RE.sub("[secret]", s)
    s = _KEYVAL_SECRET_RE.sub(r"\1\2[secret]", s)
    s = _KEYQUOTE_SECRET_RE.sub(r"\1 [secret]", s)
    s = _HEX_SECRET_RE.sub("[secret]", s)
    s = _OPAQUE_SECRET_RE.sub(_scrub_opaque, s)
    s = _QPATH_RE.sub(lambda m: m.group(1) + "[path]" + m.group(1), s)
    s = _PATH_RE.sub("[path]", s)
    s = _WPATH_RE.sub("[path]", s)
    return _clean_ws(s)


def _meaningful_text(s):
    cleaned = re.sub(r"\[(?:path|secret)\]", " ", s or "")
    return _clean_ws(re.sub(r"[\W_]+", " ", cleaned))


def _looks_like_raw_cmd(raw):
    s = _clean_ws(raw)
    if not s:
        return False
    if re.match(r"^(?:%s|%s)" % (_PATH_ROOTS, _WIN_DRIVE), s, re.I):
        return True
    if _ENV_ASSIGN_START_RE.match(s):
        return True
    if _SHELL_OPS_RE.search(s):
        return True
    parts = [p for p in re.split(r";\s+", s) if p]
    if len(parts) > 1 and (any(_SHELL_WORD_RE.match(p) or _looks_like_raw_cmd(p) for p in parts)
                           or all(_CLI_BIN_RE.match(p) for p in parts)):
        return True                                       # (a semicolon alone is just punctuation)
    if _FLAG_ASSIGN_RE.search(s):
        return True
    if len(_FLAG_TOKEN_RE.findall(s)) >= 2:
        return True
    if _CLI_BIN_RE.match(s):
        parts = s.split(None, 1)
        rest = parts[1] if len(parts) > 1 else ""
        if rest and (_FLAG_TOKEN_RE.search(" " + rest) or _SCRIPT_ARG_RE.search(rest)
                     or "=" in rest or rest.startswith(("'", '"'))):
            return True
    return False


def _truncate_plain(s, limit):
    s = _clean_ws(s)
    if len(s) <= limit:
        return s
    cut = s[:max(1, limit - 3)].rstrip()
    if " " in cut and len(cut) > limit // 2:
        cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:-")
    return cut + "..."


def _clean_explanation(raw):
    if raw is None:
        return None
    s = _clean_ws(raw)
    if not s or _looks_like_raw_cmd(s):
        return None
    cleaned = _truncate_plain(_sanitize_plain(s), _MAX_EXPLANATION_LEN)
    return cleaned if len(_meaningful_text(cleaned)) >= 3 else None


def _derive_label_from_explanation(expl, limit=96):
    s = _clean_ws(expl)
    if not s:
        return _FALLBACK_JOB_LABEL
    first = re.split(r"(?:[.!?]\s+|;\s+|\s+—\s+)", s, maxsplit=1)[0].strip().rstrip(".,;:")
    if 12 <= len(first) <= limit:
        return first
    return _truncate_plain(s, limit).rstrip(".,;:")


def _safe_job_label(raw_label, explanation, explicit=True):
    if explicit and raw_label and not _looks_like_raw_cmd(raw_label):
        cleaned = _truncate_plain(_sanitize_plain(raw_label), _MAX_JOB_LABEL_LEN)
        if len(_meaningful_text(cleaned)) >= 2:
            return cleaned
    if explanation:
        return _derive_label_from_explanation(explanation)
    return _FALLBACK_JOB_LABEL


def _is_adequate_job_label(label):
    mt = _meaningful_text(label)
    words = [w.lower() for w in mt.split() if len(w) >= 2]
    if len(words) < 2 or len(mt) < 8:
        return False
    return any(w not in _FILLER_WORDS for w in words)


def _has_ckpts(d):
    try:
        return any(CKPT_RE.match(f) for f in os.listdir(d))
    except OSError:
        return False


def _default_dir(label):
    """./checkpoints/<label>, so two runs started from one folder never share (and prune) checkpoints. An
    older mlp.py used ./checkpoints itself: if that holds this label's job file and the new folder has no
    checkpoint yet, the run keeps using it (a relaunch after an upgrade must not start from step 0)."""
    base = os.path.abspath("checkpoints")
    new = os.path.join(base, _safe_label(label))
    if not _has_ckpts(new):
        try:
            with open(os.path.join(base, JOB_FILE)) as f:
                if json.load(f).get("label") == label:
                    return base
        except Exception:
            pass
    return new


def _on_kaggle():
    return bool(os.environ.get("KAGGLE_KERNEL_RUN_TYPE"))


def _ismount(path):
    return os.path.ismount(path)


def _in_notebook():
    """An interactive IPython kernel (Jupyter, Colab) runs this code: a SystemExit ends the cell, not the process,
    which keeps its memory. IPython is never imported here: only looked at if already loaded."""
    m = sys.modules.get("IPython")
    try:
        ip = m.get_ipython() if m is not None else None
    except Exception:
        return False
    return ip is not None and getattr(ip, "kernel", None) is not None


def _file_id(run_id):
    """A run id as it appears in a per-run file name (it comes from a job file: never a path)."""
    s = str(run_id)
    return s if re.match(r"^[A-Za-z0-9_-]{1,64}$", s) else hashlib.sha256(s.encode()).hexdigest()[:16]


def _fsync_file(path):
    with open(path, "rb+") as f:        # (Windows flushes only a file that is open for writing)
        os.fsync(f.fileno())


def _replace(src, dst):
    """os.replace. On Windows it fails while anybody has the target open (a virus scanner, a reader): tried again for 3 s."""
    for i in range(31):
        try:
            return os.replace(src, dst)
        except PermissionError:
            if os.name != "nt" or i == 30:
                raise
            time.sleep(0.1)


def _copy_atomic(src, final, prefix):
    """src -> final through a temp file in final's folder (fsynced, then renamed: never a partial file)."""
    fd, tmp = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=os.path.dirname(final))
    os.close(fd)
    try:
        shutil.copyfile(src, tmp)
        _fsync_file(tmp)
        _replace(tmp, final)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _cwd():
    """The launch directory: the coordinator runs resume_cmd from it. None if it was deleted."""
    try:
        return os.getcwd()
    except OSError:
        return None


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _write_json_atomic(path, obj):
    tmp = os.path.join(os.path.dirname(path), ".%s.%d.tmp" % (os.path.basename(path), os.getpid()))
    with open(tmp, "w") as f:
        json.dump(obj, f)
        f.flush()
        os.fsync(f.fileno())
    _replace(tmp, path)


def _write_json_lines(path, rows):
    tmp = os.path.join(os.path.dirname(path), ".%s.%d.tmp" % (os.path.basename(path), os.getpid()))
    with open(tmp, "w") as f:
        for r in rows:
            f.write(json.dumps(r, default=str) + "\n")
        f.flush()
        os.fsync(f.fileno())
    _replace(tmp, path)


def _read_json(path):
    """A JSON object from a file, or None (missing, unreadable, not an object). JSON only: never unpickles."""
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _sidecar(path):
    return _read_json(path + ".json")


def _detect_backend():
    if os.path.isdir("/kaggle/working") or os.environ.get("KAGGLE_KERNEL_RUN_TYPE"):
        return "kaggle"
    if "google.colab" in sys.modules or os.path.isdir("/content") and os.environ.get("COLAB_RELEASE_TAG"):
        return "colab"
    return "mac"


def _token_id(token):
    """A fingerprint of a cloud job token, kept in the job and owner files: tells which job they belong to
    without the token itself."""
    return hashlib.sha256(("mlp-job-id:" + str(token)).encode()).hexdigest()[:16]


_win = {}


def _k32():
    """kernel32 with the types of the few calls used here (Windows only)."""
    if not _win:
        import ctypes
        from ctypes import wintypes as w
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, res, args in (("OpenProcess", w.HANDLE, (w.DWORD, w.BOOL, w.DWORD)), ("CloseHandle", w.BOOL, (w.HANDLE,)),
                                ("GetExitCodeProcess", w.BOOL, (w.HANDLE, ctypes.POINTER(w.DWORD))),
                                ("GetProcessTimes", w.BOOL, (w.HANDLE,) + (ctypes.POINTER(ctypes.c_uint64),) * 4),
                                ("CreateEventW", w.HANDLE, (ctypes.c_void_p, w.BOOL, w.BOOL, w.LPCWSTR)),
                                ("SetEvent", w.BOOL, (w.HANDLE,)), ("WaitForSingleObject", w.DWORD, (w.HANDLE, w.DWORD))):
            f = getattr(k, name)
            f.restype, f.argtypes = res, args
        _win.update(k=k, ctypes=ctypes, w=w)
    return _win["k"], _win["ctypes"], _win["w"]


def _win_start(pid):
    """_proc_start for Windows: the creation time in hexadecimal, "" if it can't be read, None if there is no such process."""
    k, c, w = _k32()
    h = k.OpenProcess(0x1000, False, pid)       # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return "" if c.get_last_error() == 5 else None      # 5: access denied, so it is there
    try:
        code, t = w.DWORD(), [c.c_uint64() for _ in range(4)]
        if k.GetExitCodeProcess(h, c.byref(code)) and code.value != 259:
            return None
        return "%x" % t[0].value if k.GetProcessTimes(h, *t) else ""
    finally:
        k.CloseHandle(h)


def _proc_start(pid):
    """The start time of process `pid` on this machine as a string (an identity: a reused pid has another one),
    "" if it is alive but its start time can't be read, None if there is no such process or it has exited and
    not been reaped yet (a zombie: a job killed with SIGKILL whose parent hasn't collected it). Stdlib only."""
    if os.name == "nt":                 # (os.kill(pid, 0) is no question there: it would end the process)
        try:
            return _win_start(int(pid))
        except (ValueError, TypeError, OverflowError):
            return ""
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return None
    except (PermissionError, OSError, ValueError, TypeError):
        pass                    # alive (owned by someone else) or a bad value: decided below
    try:
        with open("/proc/%d/stat" % int(pid)) as f:
            fields = f.read().rsplit(")", 1)[1].split()
        if fields[0] in ("Z", "X"):
            return None                 # exited, not reaped
        return "t" + fields[19]         # Linux: field 22, start time in clock ticks
    except (OSError, IndexError, ValueError, TypeError):
        pass
    try:
        out = subprocess.run(["ps", "-o", "stat=", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True,
                             timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            stat, _, start = out.stdout.strip().partition(" ")
            return None if stat.startswith("Z") else start.strip()
        if out.returncode == 1 and not out.stdout.strip():
            return None
    except Exception:
        pass
    return ""


# ----------------------------------------------------------------------------- serialisation
def _torch():
    return sys.modules.get("torch")


def _rng_state():
    st = {"python": random.getstate()}
    np = sys.modules.get("numpy")
    if np is not None:
        st["numpy"] = np.random.get_state()
    t = _torch()
    if t is not None:
        st["torch"] = t.get_rng_state()
        try:
            if t.cuda.is_available():
                st["cuda"] = t.cuda.get_rng_state_all()
        except Exception:
            pass
        try:
            if hasattr(t, "mps") and t.backends.mps.is_available():
                st["mps"] = t.mps.get_rng_state()
        except Exception:
            pass
    return st


def _set_rng_state(st):
    if not st:
        return
    if "python" in st:
        random.setstate(st["python"])
    np = sys.modules.get("numpy")
    if np is not None and "numpy" in st:
        np.random.set_state(st["numpy"])
    t = _torch()
    if t is not None:
        if "torch" in st:
            t.set_rng_state(st["torch"])
        try:
            if "cuda" in st and t.cuda.is_available():
                t.cuda.set_rng_state_all(st["cuda"])
        except Exception:
            pass
        try:
            if "mps" in st and hasattr(t, "mps") and t.backends.mps.is_available():
                t.mps.set_rng_state(st["mps"])
        except Exception:
            pass


def _pack(state, drop=()):
    out = {"__mlp__": 1, "objects": {}, "values": {}, "rng": _rng_state(), "saved_at": _now()}
    for k, v in state.items():
        if k in drop:
            continue
        if hasattr(v, "state_dict") and callable(v.state_dict):
            out["objects"][k] = v.state_dict()     # model / optimizer / scheduler / GradScaler
        else:
            out["values"][k] = v
    return out


def _dump(obj, path):
    t = _torch()
    with open(path, "wb") as f:
        if t is not None:
            t.save(obj, f)
        else:
            pickle.dump(obj, f, protocol=pickle.HIGHEST_PROTOCOL)
        f.flush()
        os.fsync(f.fileno())


def _load(path):
    t = _torch()
    if t is not None:
        try:
            return t.load(path, map_location="cpu", weights_only=False)
        except TypeError:
            return t.load(path, map_location="cpu")
        except Exception:
            pass
    with open(path, "rb") as f:
        return pickle.load(f)


# ----------------------------------------------------------------------------- dataloader position
class ResumableSampler(object):
    """Deterministic per-epoch shuffle that resumes mid-epoch from state['batch'] * batch_size.
    Use as `sampler=` in a torch DataLoader (or iterate it yourself). Pass batch_size if > 1."""

    def __init__(self, n, seed=0, state=None, batch_size=1, shuffle=True):
        self.n, self.seed, self.state, self.bs, self.shuffle = n, seed, state, batch_size, shuffle

    def __iter__(self):
        epoch = int((self.state or {}).get("epoch", 0))
        idx = list(range(self.n))
        if self.shuffle:
            random.Random(self.seed * 1000003 + epoch).shuffle(idx)
        start = int((self.state or {}).get("batch", 0)) * self.bs
        return iter(idx[start:])

    def __len__(self):
        return max(0, self.n - int((self.state or {}).get("batch", 0)) * self.bs)


# ----------------------------------------------------------------------------- controller
class Controller(object):
    def __init__(self, label=None, checkpoint_dir=None, session_id=None, tab_id=None, job_id=None,
                 backend=None, resume_cmd=None, total_steps=None, relay_url=None, job_token=None,
                 url=None, interval_min=None, keep=2, extras=(), needs_mac=False, offline=None, run=None,
                 private=None, allow_foreign=False, kaggle_slug=None, explanation=None):
        raw_expl = os.environ.get("MLP_WHY") if explanation is None else explanation
        self.explanation = _clean_explanation(raw_expl)
        self._label_explicit = bool(label is not None and str(label).strip())
        if self._label_explicit:
            self.label = str(label)
        elif self.explanation:
            self.label = _derive_label_from_explanation(self.explanation)
        else:
            self.label = "job"
        self.dir = os.path.abspath(os.path.expanduser(checkpoint_dir if checkpoint_dir is not None
                                                      else _default_dir(self.label)))
        os.makedirs(self.dir, exist_ok=True)
        self.backend = backend or _detect_backend()
        self.url = (url or DEFAULT_URL).rstrip("/")
        self.relay = (relay_url or os.environ.get("MLP_RELAY_URL") or "").rstrip("/")
        self.token = job_token or os.environ.get("MLP_JOB_TOKEN")
        self.cloud = self.backend in ("colab", "kaggle") and bool(self.relay and self.token)
        if self.cloud and not _relay_url_ok(self.relay):
            raise ValueError("mlp: the relay URL must start with https:// (the job token is sent to it); plain "
                             "http:// is accepted only for 127.0.0.1 or localhost")
        self.offline = bool(offline if offline is not None else os.environ.get("MLP_OFFLINE"))
        secs = os.environ.get("MLP_CKPT_SECONDS")
        mins = min(MAX_CKPT_MIN, float(interval_min or os.environ.get("MLP_CKPT_MIN") or 12))
        self.interval = min(float(secs), 60.0 * MAX_CKPT_MIN) if secs else 60.0 * mins
        self.keep, self.extras, self.drop_extras = keep, tuple(extras), False
        self.total_steps, self.run = total_steps, run or self.label
        self.session_id = session_id or os.environ.get("MLP_SESSION_ID") or None
        self.tab_id = tab_id
        self.poll_s = float(os.environ.get("MLP_POLL_SECONDS") or (60 if self.cloud else 3))
        self.control = {"desired": "running"}
        self.metrics_buf, self.latest = [], {}
        self.lock = threading.Lock()
        self.step_n, self.epoch = 0, 0
        self.compute_s, self._t_mark = 0.0, time.monotonic()
        self.since_ckpt = 0.0
        self.last_ckpt_at = None
        self.best = None
        self.paused_since = None
        self._pause_why = None       # the reason of the pause in progress (kept across a re-attachment)
        self._stop = threading.Event()
        self._reported_state = None
        self._gone = False           # the relay says this job is finished (410): save and exit
        self._term = False           # SIGTERM received: save at the next step and exit
        self._term_installed = False
        self._term_pid = None        # the process the SIGTERM handler was installed in
        self._attach_lock = threading.Lock()
        self._replacing = False      # registering a replacement for a job the coordinator doesn't know
        self._reattached = False     # attachment lost and re-registered once already (never twice)
        self._redirect_warned = False
        self._noroute_warned = False
        self._reg_polls = 0          # paused with no job attached: polls since the last registration try
        self.allow_foreign = bool(allow_foreign)
        self.kaggle_slug = kaggle_slug or os.environ.get("MLP_KAGGLE_SLUG") or None
        self._no_ckpt = False        # restore() found nothing: hold if the coordinator expected a checkpoint
        # metrics the relay could not take (buffer full / request failed), on disk, sent oldest first
        self._spool = None           # this run's spool (made once the run id is known, below)
        self._old_spools = []        # spools left by earlier runs of this same job, delivered too
        self._spool_next = 0.0       # after a 429, the spool waits until then (time.time())
        self._spool_turn = threading.Lock()   # held by the thread sending from the spool
        self._relay_full = False
        self._events_full = False
        self._events_on_disk = False
        # where the run starts from: None until restore() or the first step; reported once (first progress
        # report) as resumed_from_step, so the coordinator can tell a relaunch that lost its checkpoint
        self._resumed_from = None
        self._resume_sent = False
        self._events = []            # cloud: events waiting for the next relay request
        # step times: time between the end of one hook and the start of the next
        self._units = collections.deque(maxlen=RECENT_STEPS)
        self._last_hook = None       # None: the next interval is not a step (init, restore, resume)
        self._save_s = 0.0           # how long the last save took
        self._warned_long = False
        # run identity
        self._foreign_seen = False   # restore() refused another run's checkpoint in this folder
        self._own = set()            # checkpoints this run wrote or restored
        self._owner_at = 0.0         # when the owner file was last refreshed (monotonic)
        self.private_arg = bool(private)
        self.private_eff = True if private else None   # effective privacy of the job; None = unknown
        self.job_id = job_id or os.environ.get("MLP_JOB_ID")
        self.token_id = _token_id(self.token) if self.cloud else None
        self._jf_lock = threading.Lock()   # the job file is written from the training thread and the poller
        # control: the last one received, kept in the job file; whether one has been read from the
        # coordinator / relay in this process; a hold taken from the kept control while it can't be reached
        self._authoritative = False
        self._offline_hold = False
        self._no_ckpt_open = False    # restore() found nothing before any control was read: decided by the first one
        self._slowed = False          # a control with throttle > 0 was seen since the last hook
        self._ctl_saved, self._hold_saved = None, None
        self._paused_seen = None      # when this job was last seen paused (kept in the job file)
        self._authority_hold = False  # held only because the kept control can't be trusted (not a known hold)
        self._carry_hold = None       # Mac: a known hold still to be put on a replacement registration
        self._floor_open = False      # restore() is checking its step against min_restore_step
        self._last_saved = None       # (path, size, sha256) of the last checkpoint this process wrote
        self._send_lock = threading.RLock()   # one round-trip at a time (finish() waits for one in flight)
        self._finishing = False       # finish() has begun: the poller sends nothing more
        self._no_stop_hook = False    # inside the save of a pause / finish: "Stop after next save" is not acted on
        jf = self._read_jobfile()
        same = jf.get("label") == self.label
        if not self.job_id and jf.get("job_id") and same and \
                (not self.session_id or not jf.get("session_id") or jf.get("session_id") == self.session_id):
            self.job_id = jf["job_id"]          # relaunch: reattach to the same job (not another session's)
            self.session_id = self.session_id or jf.get("session_id")
        if same and jf.get("job_id") and jf.get("job_id") == self.job_id and not private:
            self.private_eff = jf.get("private")   # an older job file has none: unknown
        # The run identity. The job file's run id only for the same label and session (two sessions using
        # one label share the folder and its job file, not the run) AND the same job: the job file's job is this
        # job (Mac: the same job id, or none on both sides; cloud: the same job token fingerprint; a cloud job file
        # from before the fingerprint, which holds no job id, counts as this job's). An explicitly different job
        # starts a new run identity, and the owner check applies to it. A cloud job without a usable job file (a
        # new Kaggle version: /kaggle/working starts empty) derives its run id from its job token, so every version
        # of the job has the same run id and can trust its own previous output; never the token itself.
        sess_ok = not self.session_id or not jf.get("session_id") or jf.get("session_id") == self.session_id
        if self.cloud:
            ident_ok = jf.get("token_id") == self.token_id if jf.get("token_id") else not jf.get("job_id")
        else:
            ident_ok = (jf.get("job_id") or None) == (self.job_id or None)
        mine = same and sess_ok and ident_ok
        self._jf_conflict = bool(same and jf.get("run_id") and not ident_ok)   # the folder's job file is another job's
        self._run_src = "new"
        if mine and jf.get("run_id"):
            self.run_id, self._run_src = str(jf["run_id"]), "jobfile"
        elif self.cloud:
            self.run_id = hashlib.sha256(("mlp-run-id:" + str(self.token)).encode()).hexdigest()[:12]
            self._run_src = "token"
        else:
            self.run_id = uuid.uuid4().hex[:12]
        if not mine and self.cloud and _on_kaggle():
            jf = self._kaggle_prev_jobfile()    # a new Kaggle version: the previous version's job file, if visible
            mine = bool(jf)
        if mine and isinstance(jf.get("control"), dict):
            self._ctl_saved = dict(jf["control"])
            self._hold_saved = jf.get("hold") if isinstance(jf.get("hold"), str) else None
        if mine and isinstance(jf.get("paused_seen"), (int, float)) and not isinstance(jf.get("paused_seen"), bool):
            self._paused_seen = float(jf["paused_seen"])
        if self.explanation is None and mine and isinstance(jf.get("explanation"), str):
            self.explanation = _clean_explanation(jf.get("explanation"))
        # an existing job. Mac: its job id is known (MLP_JOB_ID, job_id=, or its job file): the coordinator
        # may hold a pause for it. Cloud: a job file of this job (history). Anything else is brand-new.
        self._existing = bool(self.job_id) if not self.cloud else bool(mine and jf)
        self._claim_owner()             # raises before anything is registered or written if another run owns it
        if self.cloud:
            self._open_spools()
        self._reg = (resume_cmd, needs_mac)
        self._sweep_tmp()
        self._thread = threading.Thread(target=self._poller, name="mlp-poller", daemon=True)
        self._load_events()
        if not self.cloud and not self.offline:
            self._attach(resume_cmd, needs_mac)
            if self._existing and not self._authoritative:
                self._startup_control()     # the coordinator can't be reached: retry, then the kept control
        elif self.cloud:
            self._first_control()      # before training: a job relaunched into a pause must not start
        self._write_jobfile()
        ck = self.latest_checkpoint()
        if ck:
            try:
                self.last_ckpt_at = os.path.getmtime(ck)
            except OSError:
                pass
        # a known hold (desired paused, stop, cancel) is honoured before the first step, on every backend
        if (self.cloud or (self.job_id and not self.offline)) and self._should_pause():
            self._hold_at_start()
        self._thread.start()
        self._install_sigterm()

    def _first_control(self):
        """Cloud, before training: read the control doc (retrying, see _startup_control). The relay's own
        "unknown job" answer (a JSON 404) means no control doc: for a brand-new job, no pause either. For an existing
        job it says nothing about a pause the relay lost: its kept control decides, as when unreachable."""
        c = self._poll_control()
        if c is None and not self._unknown_is_final():
            self._startup_control()
        return c

    def _unknown_is_final(self):
        """The relay answered "unknown job" for a brand-new job: nothing to wait for."""
        return self.cloud and not self._existing and self._relay_unknown()

    def _kept_untrusted(self):
        """Why the kept control of an existing job can't be trained on without a new read, or None: there
        is none; it is older than CONTROL_STALE_S (it is refreshed at least once a minute while the job runs); or the
        job was seen paused after it was kept."""
        p = self._ctl_saved
        if not p:
            return "no control of it is kept"
        try:
            at = float(p.get("at") or 0)
        except (TypeError, ValueError):
            at = 0.0
        age = _now() - at
        if age > CONTROL_STALE_S:
            return "its last known control is %d min old" % (age // 60)
        if self._paused_seen and at < self._paused_seen:
            return "it was paused after its last known control"
        return None

    def _startup_control(self):
        """Before training, the control could not be read. Retry for up to CONTROL_RETRY_S, with
        backoff. Still nothing: use the control kept in the job file. If it said paused, or a hold was in progress when
        the job last ran, hold (the hold retries until a newer control arrives: _wait_paused). An existing job whose
        kept control is missing, older than 10 minutes or older than the last time the job was seen paused holds
        too, until a control is read. Otherwise train, with a warning event. A brand-new job has nothing kept: it
        trains (cloud: after the retries; Mac: such a job is not retried at all)."""
        waited, delay = 0.0, 5.0
        while not self._authoritative and waited < CONTROL_RETRY_S and not self._unknown_is_final():
            d = min(delay, CONTROL_RETRY_S - waited)
            time.sleep(d)
            waited += d
            delay = min(delay * 2, 30.0)
            if self.cloud:
                self._poll_control()
            else:
                self._attach(self._reg[0], self._reg[1], quiet=True)
        if self._authoritative or self._unknown_is_final():
            return
        where = "the relay" if self.cloud else "the coordinator"
        what = "answers" if not (self.cloud and self._relay_unknown()) else "has its control again"
        p = self._ctl_saved
        if p:
            with self.lock:
                self.control = dict(p)
        why = self._kept_untrusted() if self._existing else None
        if p and (p.get("desired") == "paused" or self._hold_saved):
            self._offline_hold = True
            self._authority_hold = self._hold_saved == AUTH_HOLD and p.get("desired") != "paused"
            self._event("'%s': could not read its control from %s for %d s; its last known control says it is held (%s): "
                        "holding until %s %s" % (self.label, where, int(waited), self._hold_saved or p.get("reason") or "paused",
                                                 where, what), level="warn")
        elif why:
            self._offline_hold = self._authority_hold = True
            self._event("'%s': could not read its control from %s for %d s, and %s: holding before training until %s %s"
                        % (self.label, where, int(waited), why, where, what), level="warn")
        else:
            self._event("'%s': could not read its control from %s for %d s; training starts %s (a pause or cancel "
                        "is seen at the next successful poll)" % (self.label, where, int(waited),
                                                                  "with its last known control" if p else "without it"),
                        level="warn")

    def _kaggle_prev_jobfile(self):
        """A new Kaggle version starts with an empty /kaggle/working: the previous version's job file of this job
        (same label and job token fingerprint), from this notebook's own previous output, or {}."""
        try:
            rel = os.path.relpath(os.path.realpath(self.dir), os.path.realpath(KAGGLE_WORKING))
        except ValueError:
            return {}
        if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
            return {}
        for mnt in self._kaggle_mounts():
            d = _read_json(os.path.join(mnt, rel, JOB_FILE)) or {}
            if d.get("label") == self.label and d.get("token_id") == self.token_id:
                return d
        return {}

    # -- control ------------------------------------------------
    def _set_control(self, c):
        """A control just read from the coordinator or the relay (authoritative): used at once, kept in the job
        file when what matters in it changed."""
        if not isinstance(c, dict) or not c:
            return
        with self.lock:
            self.control = c
        first = not self._authoritative
        self._authoritative = True
        self._offline_hold = self._authority_hold = False
        if c.get("desired") == "paused":
            self._paused_seen = _now()
        th = c.get("throttle")
        if isinstance(th, (int, float)) and not isinstance(th, bool) and th > 0:
            self._slowed = True
        if first and self._no_ckpt_open:
            # restore() found nothing before any control was read: decided now. Only an expected_step beyond this
            # process's own step counts: on a Mac the first control answers the job's own progress report, and its
            # expected_step is then that report's step (a brand-new job must not hold on its own progress).
            self._no_ckpt_open = False
            exp = c.get("expected_step")
            if not (self._awaiting_fresh() and isinstance(exp, (int, float)) and exp > self.step_n):
                self._no_ckpt = False
        keep = {k: c.get(k) for k in ("desired", "reason", "fresh_start", "expected_step", "accept_older", "min_restore_step")}
        old = dict(self._ctl_saved or {})
        try:
            at = float(old.pop("at", 0) or 0)
        except (TypeError, ValueError):
            at = 0.0
        # expected_step and min_restore_step follow the job's own progress: a change of them alone is written at most
        # once a minute. `at` is when the kept control was last confirmed: refreshed at least once a minute while
        # controls arrive, so a relaunch can tell a recent kept control from an old one.
        only_step = bool(old) and all(keep.get(k) == old.get(k) for k in keep if k not in ("expected_step", "min_restore_step"))
        if (keep != old and not only_step) or _now() - at >= 60:
            self._ctl_saved = dict(keep, at=round(_now(), 1))
            self._write_jobfile()

    def _set_hold(self, reason):
        """A hold in progress (or none): kept in the job file, so a relaunch that can't reach the coordinator or
        the relay holds too. The time a hold starts is kept too (the job was seen paused then)."""
        if reason:
            self._paused_seen = _now()
        if reason != self._hold_saved or reason:
            self._hold_saved = reason
            self._write_jobfile()

    def _known_hold(self):
        """A hold this job is known to be under: the pause in progress, a hold kept in the job file, or a
        kept control that says paused. A hold only waiting for a control to be read is not one. -> reason or None."""
        if self._pause_why and not self._authority_hold:
            return self._pause_why
        if self._hold_saved and self._hold_saved != AUTH_HOLD:
            return self._hold_saved
        p = self._ctl_saved or {}
        if p.get("desired") == "paused":
            return p.get("reason") or "user"
        return None

    def _relay_unknown(self):
        e = getattr(self, "_poll_err", None)
        return e is not None and _status(e) == 404 and isinstance(_err_json(e), dict)

    # -- folder ownership -------------------------------------------------
    def _owner_live(self, o):
        if o.get("released"):
            return False
        try:
            at = float(o.get("updated_at"))
        except (TypeError, ValueError):
            try:
                at = os.path.getmtime(os.path.join(self.dir, OWNER_FILE))
            except OSError:
                return False
        return _now() - at < 2 * self.interval

    def _other_writer(self, o):
        """Is the owner file `o` (of this same run) held by another live process? On this machine: its
        pid is alive with the start time recorded (a reused pid is not it); this process itself never is. On
        another machine (a Drive folder shared by two runtimes): written within OTHER_HOST_LIVE_S. An owner file
        from an older mlp.py (no host) or a released one: no."""
        if o.get("released") or not o.get("host"):
            return False
        if o.get("host") == HOST:
            pid = o.get("pid")
            if not isinstance(pid, int) or isinstance(pid, bool) or pid == os.getpid():
                return False
            st = _proc_start(pid)
            if st is None:
                return False
            return not (st and o.get("started") and st != o.get("started"))
        try:
            return _now() - float(o.get("updated_at")) < OTHER_HOST_LIVE_S
        except (TypeError, ValueError):
            return False

    def _ident(self):
        return ("t", self.token_id) if self.cloud else (("j", self.job_id) if self.job_id else None)

    def _claim_owner(self):
        """One run owns checkpoint_dir. Another run that is live (owner file refreshed within 2 checkpoint
        intervals) -> RuntimeError unless allow_foreign. A stale owner of the same label and session is this
        job's own earlier run that lost its job file: its run id is taken over, unless it belongs to another job
        (its job id / token fingerprint, or the folder's job file, says so). Any other stale owner: the folder is
        taken over, and that run's files stay untouched (never restored, overwritten or pruned). The same run
        held by another live process (two writers) -> RuntimeError unless allow_foreign."""
        o = _read_json(os.path.join(self.dir, OWNER_FILE))
        if o and o.get("run_id") and str(o["run_id"]) == self.run_id and self._other_writer(o) and not self.allow_foreign:
            raise RuntimeError(
                "mlp: run %s (job '%s') is already being written to %s by another live process (pid %s on %s). Stop "
                "that process first, use another checkpoint_dir, or pass allow_foreign=True."
                % (self.run_id, o.get("label"), self.dir, o.get("pid"),
                   "this machine" if o.get("host") == HOST else "another machine, saved %d s ago" % int(_now() - float(o.get("updated_at") or 0))))
        if o and o.get("run_id") and str(o["run_id"]) != self.run_id:
            if self._owner_live(o) and not self.allow_foreign:
                raise RuntimeError(
                    "mlp: checkpoint_dir %s is in use by another run (job '%s', run %s, session %s, saved %d s ago). "
                    "Use a separate checkpoint_dir for this run, or pass allow_foreign=True to share the folder "
                    "(its checkpoints are then never restored or pruned by this run)."
                    % (self.dir, o.get("label"), o.get("run_id"), o.get("session") or "none",
                       int(_now() - float(o.get("updated_at") or 0))))
            same_sess = not o.get("session") or not self.session_id or o.get("session") == self.session_id
            theirs = ("t", o["token_id"]) if o.get("token_id") else (("j", o["job_id"]) if o.get("job_id") else None)
            mine = self._ident()
            same_job = not self._jf_conflict and (mine is None or theirs is None or mine == theirs)
            if not self._owner_live(o) and self._run_src == "new" and o.get("label") == self.label and same_sess and same_job:
                self.run_id = str(o["run_id"])
            else:
                self._foreign_seen = True
        self._touch_owner(every=0, check=False)

    def _touch_owner(self, every=60, check=True, released=False):
        """Refresh the owner file (at each save, and every minute from the poller while the run is alive,
        paused included). check: if another live run took the folder over since (it was started with
        allow_foreign), raise instead of writing, unless this run has allow_foreign too. released: the run
        ended cleanly (finish): the folder is free for another run at once."""
        if every and time.monotonic() - self._owner_at < every:
            return
        path = os.path.join(self.dir, OWNER_FILE)
        if check:
            o = _read_json(path)
            if o and o.get("run_id") and str(o["run_id"]) != self.run_id and self._owner_live(o):
                self._foreign_seen = True
                if not self.allow_foreign:
                    raise RuntimeError("mlp: run %s (job '%s') took over checkpoint_dir %s; not writing to it"
                                       % (o.get("run_id"), o.get("label"), self.dir))
                return
            if o and str(o.get("run_id")) == self.run_id and (o.get("host"), o.get("pid")) != (HOST, os.getpid()) \
                    and self._other_writer(o):
                if not self.allow_foreign:     # another process of this run took the folder over: one writer only
                    raise RuntimeError("mlp: another process (pid %s) took over run %s in %s; not writing to it"
                                       % (o.get("pid"), self.run_id, self.dir))
                return
        if getattr(self, "_my_start", None) is None:
            self._my_start = _proc_start(os.getpid()) or ""
        try:
            _write_json_atomic(path, {"run_id": self.run_id, "label": self.label, "session": self.session_id,
                                      "job_id": self.job_id, "token_id": self.token_id, "pid": os.getpid(),
                                      "started": self._my_start, "host": HOST, "updated_at": _now(),
                                      "released": bool(released)})
            self._owner_at = time.monotonic()
        except OSError as e:
            sys.stderr.write("[mlp] could not write the owner file (%s)\n" % e)

    def _is_own(self, path):
        """A checkpoint of this run: its sidecar names this run; without a sidecar (older mlp.py), one this run
        wrote or restored, or any while no other run has been seen in the folder."""
        sc = _sidecar(path)
        if sc is not None:
            return str(sc.get("run_id")) == self.run_id
        return path in self._own or not self._foreign_seen

    # -- SIGTERM ----------------------------------------------------------------
    def _install_sigterm(self):
        """SIGTERM = save at the next step()/epoch_end() and exit cleanly (the same path as a request to
        save and stop), instead of dying with the work since the last checkpoint lost. Installed only
        from the main thread (Python allows no other) and only if nobody installed a handler of their
        own (the current one is the default)."""
        try:
            if threading.current_thread() is not threading.main_thread():
                return
            cur = signal.getsignal(signal.SIGTERM)
            # (a Controller made earlier in this process, e.g. a notebook cell run again, hands over)
            if cur is not signal.SIG_DFL and getattr(cur, "__func__", None) is not Controller._on_sigterm:
                return
            self._term_pid = os.getpid()
            signal.signal(signal.SIGTERM, self._on_sigterm)
            self._term_installed = True
            if os.name == "nt":
                self._install_win_term()
        except Exception:
            pass

    def _install_win_term(self):
        """Windows has no SIGTERM between programs. The coordinator asks with Ctrl+Break (a job it can reach through its
        console) or by setting an event named after this process; both end in the same handler."""
        if signal.getsignal(signal.SIGBREAK) is signal.SIG_DFL:
            signal.signal(signal.SIGBREAK, self._on_sigterm)
        if _win.get("event"):
            return                      # (one listener per process: it serves every Controller)
        k, _c, _w = _k32()
        h = _win["event"] = k.CreateEventW(None, True, False, "Global\\mlp-term-%d-%s" % (os.getpid(), _win_start(os.getpid())))
        if not h:
            return

        def listen():
            k.WaitForSingleObject(h, 0xFFFFFFFF)
            signal.raise_signal(signal.SIGTERM)
        threading.Thread(target=listen, name="mlp-terminate", daemon=True).start()

    def _on_sigterm(self, signum, frame):
        # Sets a flag and nothing else (no lock, no I/O): step() acts on it. A second SIGTERM, for a
        # process that never reaches its next step, ends it the usual way.
        # A process forked from this one (a DataLoader worker, multiprocessing) inherits the handler but
        # never calls step(): there SIGTERM keeps its usual meaning.
        if self._term or os.getpid() != self._term_pid:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGTERM)
            return
        self._term = True

    def _restore_sigterm(self):
        try:
            if self._term_installed and signal.getsignal(signal.SIGTERM) == self._on_sigterm:
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
            if os.name == "nt" and signal.getsignal(signal.SIGBREAK) == self._on_sigterm:
                signal.signal(signal.SIGBREAK, signal.SIG_DFL)
        except Exception:
            pass
        self._term_installed = False

    def _terminated(self):
        """SIGTERM while the coordinator wants this job running (`kill`, a shutdown, a cloud runtime
        being taken away): the state is saved. Report what the coordinator concludes by itself for a
        job whose process is gone, "needs relaunch": Resume relaunches it, nothing starts it again by
        itself (a 'paused, exited' report for a job that should be running would relaunch it at once)."""
        self._deliver(lambda: self._report("needs_relaunch"))
        self._exit(0, "SIGTERM: saved and stopped")

    # -- registration ---------------------------------------------------------
    def _read_jobfile(self):
        try:
            with open(os.path.join(self.dir, JOB_FILE)) as f:
                d = json.load(f)
                return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _write_jobfile(self):
        """The job file: which job this folder's run is attached to (cloud: a fingerprint of its job token, never
        the token), in which session, and the job's effective privacy (its own, its tab's or its session's;
        null = not established). After a coordinator reset the job is registered again from it, private unless
        known to be public. It also keeps the last control received and a hold in progress, so a
        relaunch that can't reach the coordinator or the relay does not train through a pause."""
        with self._jf_lock:
            d = {"job_id": self.job_id, "label": self.label, "session_id": self.session_id, "backend": self.backend,
                 "run_id": self.run_id, "private": self.private_eff, "token_id": self.token_id,
                 "control": self._ctl_saved, "hold": self._hold_saved, "paused_seen": self._paused_seen,
                 "explanation": self.explanation}
            tmp = os.path.join(self.dir, ".%s.%d.tmp" % (JOB_FILE, os.getpid()))
            try:
                with open(tmp, "w") as f:
                    json.dump(d, f)
                _replace(tmp, os.path.join(self.dir, JOB_FILE))
            except OSError as e:
                sys.stderr.write("[mlp] could not write the job file (%s)\n" % e)

    def _sweep_tmp(self):
        """A kill mid-save leaves a partial (possibly multi-GB) temp file behind; nothing else removes it.
        Only files untouched for 10 minutes go, so a save that is in progress is never removed."""
        for pat in (".ckpt-*.tmp", ".best-*.tmp"):
            for f in glob.glob(os.path.join(self.dir, pat)):
                try:
                    if _now() - os.path.getmtime(f) > 600:
                        os.unlink(f)
                except OSError:
                    pass

    def _attach(self, resume_cmd, needs_mac, quiet=False):
        # one registration at a time: the poller thread and an attachment-loss recovery on the training
        # thread must not both register a replacement (the second one finds job_id set and reattaches)
        with self._attach_lock:
            self._attach_locked(resume_cmd, needs_mac, quiet)

    def _registration_private(self):
        """A new job is private if asked (private=True). A replacement for a job the coordinator lost is
        private unless the old one was established as public: its privacy can't be asked any more."""
        if self.private_arg:
            return True
        if self._replacing:
            return self.private_eff is not False
        return False

    def _attach_locked(self, resume_cmd, needs_mac, quiet):
        try:
            if self.job_id:
                try:
                    self._set_control(_http("POST", "%s/jobs/%s/state" % (self.url, self.job_id),
                                            {"state": "running", "pid": os.getpid(), "self_pid": True, "cwd": _cwd()}))
                    self._reported_state = "running"
                except Exception as e:
                    # the job file names a job this coordinator doesn't know (other instance, reset DB):
                    # register a new one, otherwise every report gets a 404 and the job can't be paused
                    if _status(e) != 404:
                        raise
                    self.job_id = None
                    self._replacing = True
            if not self.job_id:
                if self._replacing:
                    self._check_session()
                priv = self._registration_private()
                job_label = _safe_job_label(self.label, self.explanation, explicit=self._label_explicit)
                if not self._replacing and not self.explanation and not _is_adequate_job_label(job_label):
                    sys.stderr.write('[mlp] tip: pass explanation="what this job is doing and why" '
                                     '(or set MLP_WHY) and a clear label to mlp.init(); '
                                     'avoid raw commands, args, paths, or secrets.\n')
                payload = {
                    "session_id": self.session_id, "tab_id": self.tab_id, "backend": self.backend, "label": job_label,
                    "resume_cmd": resume_cmd, "checkpoint_dir": self.dir, "pid": os.getpid(), "self_pid": True,
                    "total_steps": self.total_steps, "needs_mac": needs_mac, "private": priv, "cwd": _cwd(),
                }
                if self.explanation:
                    payload["explanation"] = self.explanation
                    if not self._label_explicit:
                        payload["label_from_explanation"] = True
                r = _http("POST", self.url + "/jobs", payload)
                self.job_id = r["job_id"]
                self._reported_state = "running"
                replaced, self._replacing = self._replacing, False
                if priv:
                    self.private_eff = True
                if replaced and self._known_hold():
                    # a registration says running; the job this one replaces was held (paused, or a hold in
                    # progress): the replacement is held at once, and this process holds until that is done
                    self._carry_hold = self._known_hold()
                    self._put_carried_hold()
            self._learn_privacy()
        except Exception as e:
            if not quiet:
                sys.stderr.write("[mlp] coordinator unreachable (%s); training continues, checkpoints still saved\n" % e)

    def _put_carried_hold(self):
        """Mac: put the known hold on a replacement registration (POST /jobs/{id}/pause; the coordinator
        registers every job running). Until that succeeds the process holds by itself (_should_pause) and tries
        again at each control read."""
        if not self._carry_hold or not self.job_id or self.cloud or self.offline:
            return
        try:
            c = _http("POST", "%s/jobs/%s/pause" % (self.url, self.job_id), {"reason": self._carry_hold}, timeout=5)
        except Exception:
            return
        self._carry_hold = None
        self._set_control(c)

    def _learn_privacy(self):
        """Read the attached job's effective privacy (its own flag, its tab's, its session's) while the
        coordinator still knows it; kept in the job file. A failed lookup leaves the value as it was."""
        if not self.job_id or self.offline or self.cloud:
            return
        try:
            j = _http("GET", "%s/jobs/%s" % (self.url, self.job_id), timeout=5)
            priv = bool(j.get("private"))
            sid, tid = j.get("session_id"), j.get("tab_id")
            if not priv and sid:
                listed = _http("GET", self.url + "/sessions", timeout=5)
                s = next((x for x in (listed if isinstance(listed, list) else [])
                          if isinstance(x, dict) and x.get("id") == sid), None)
                if s is None:
                    return
                priv = bool(s.get("private"))
            if not priv and tid:
                t = _http("GET", "%s/tabs/%s" % (self.url, tid), timeout=5)
                priv = bool((t or {}).get("private"))
            self.private_eff = priv or self.private_arg
        except Exception:
            pass

    def _check_session(self):
        """Before registering a replacement job: keep the session only if the coordinator still lists it and
        it hasn't ended (after a database reset it is unknown, and registering with it would fail every time).
        Its tab goes with it. Raises if the coordinator can't be asked (the registration is retried later)."""
        if not self.session_id:
            return
        listed = _http("GET", self.url + "/sessions", timeout=5)
        st = next((x.get("status") for x in (listed if isinstance(listed, list) else [])
                   if isinstance(x, dict) and x.get("id") == self.session_id), None)
        if st is None or st == "ended":
            sys.stderr.write("[mlp] session %s is %s; registering the job without it\n"
                             % (self.session_id, "unknown to the coordinator" if st is None else "ended"))
            self.session_id, self.tab_id = None, None

    def _attachment_lost(self, keep_pause=None):
        """The coordinator answered 404 for this job (it was reset, or this is another instance): register
        the job again, once per process, so it can be seen and paused. keep_pause (a reason): the process
        is paused, and the new job is held paused too (a fresh registration says running). True if
        re-registered."""
        with self._attach_lock:
            if self._reattached or not self.job_id:
                return False
            self._reattached = True
            old, self.job_id = self.job_id, None
            self._replacing = True
            self._reported_state = None          # if this registration fails, the poller keeps trying
        sys.stderr.write("[mlp] the coordinator doesn't know job %s any more; registering it again\n" % old)
        self._attach(self._reg[0], self._reg[1])
        if not self.job_id:
            return False
        self._after_register(keep_pause)
        return True

    def _after_register(self, keep_pause):
        """A replacement job was registered: record it, and if this process is paused, hold the new job paused
        at once (a fresh registration says running)."""
        self._write_jobfile()
        if keep_pause:
            try:
                self._set_control(_http("POST", "%s/jobs/%s/pause" % (self.url, self.job_id), {"reason": keep_pause}, timeout=5))
            except Exception:
                pass
            self._report("paused", reason=keep_pause)

    def _register_paused(self):
        """Paused, and no job attached (a replacement registration failed, e.g. the coordinator was busy):
        try again every 5th poll (about 10 s), creating the replacement already paused."""
        self._reg_polls += 1
        if self._reg_polls % 5 != 1:
            return
        self._attach(self._reg[0], self._reg[1], quiet=True)
        if self.job_id:
            sys.stderr.write("[mlp] registered again as job %s (held paused)\n" % self.job_id)
            self._after_register(self._pause_why or "user")

    # -- coordinator / relay communication ------------------------------------
    def _progress_payload(self, state=None):
        with self.lock:
            metrics, self.metrics_buf = self.metrics_buf, []
        p = {"total_steps": self.total_steps}
        if self._resumed_from is not None:
            # before restore() / the first step the step is not known yet: a report of step 0 would
            # overwrite the job's last known step (a relaunched job's real progress)
            p.update({"step": self.step_n, "epoch": self.epoch, "last_checkpoint_at": self.last_ckpt_at,
                      "compute_s": round(self._compute_now(), 1)})
            if not self._resume_sent:
                p["resumed_from_step"] = self._resumed_from
        if state:
            p["state"] = state
        return p, metrics

    def _vram_pct(self):
        t = _torch()
        try:
            if t is not None and t.cuda.is_available():
                free, total = t.cuda.mem_get_info()
                return round(100.0 * (total - free) / total, 1)
        except Exception:
            pass
        return None

    def _relay_call(self, method, what, payload=None, timeout=20):
        """GET control / POST progress at the relay, the job token in an Authorization header, never in a path.
        A plain 404 (not the relay's own JSON answer) means a relay deployed before these routes: it is not
        used through the older token-in-path routes (the token would end up in URLs and logs); it must be
        redeployed."""
        try:
            return _http(method, "%s/api/job/%s" % (self.relay, what), payload, timeout=timeout,
                         headers={"Authorization": "Bearer %s" % self.token})
        except Exception as e:
            st = _status(e)
            if st in (301, 302, 303, 307, 308) and not self._redirect_warned:
                self._redirect_warned = True
                sys.stderr.write("[mlp] the relay URL %s answers with a redirect (%s); redirects are not "
                                 "followed: use the address it redirects to as relay_url\n" % (self.relay, st))
            if st == 404 and not isinstance(_err_json(e), dict) and not self._noroute_warned:
                self._noroute_warned = True
                sys.stderr.write("[mlp] the relay at %s has no /api/job/ routes (deployed before them): this mlp.py "
                                 "does not use the older token-in-path routes; redeploy the relay (public-site)\n"
                                 % self.relay)
            raise

    def _send(self, state=None, extra=None, poller=False):
        """One round-trip; returns the control dict (or None if unreachable). The control is read before
        metrics are delivered (they never hold it up), and is updated even when delivering them fails. One
        round-trip at a time: the poller's and the training thread's never overlap, so finish() can't
        miss a batch in flight; once finish() has begun, the poller sends nothing more."""
        with self._send_lock:
            if poller and self._finishing:
                return None
            return self._send_locked(state, extra)

    def _send_locked(self, state, extra):
        p, metrics = self._progress_payload(state)
        if extra:
            p.update(extra)
        v = self._vram_pct()
        if v is not None:
            p["vram_pct"] = v
        if self.cloud and "resumed_from_step" in p and not p.get("state"):
            p["state"] = "running"     # the first report of this runtime (a relaunch): the dashboard shows it running
        events = []
        head_refused = False
        box = {"control": False}       # the control was read in this round-trip
        spooled = None                 # cloud: [(metric, spool offset after it)] sent from a spool
        src = None                     # the spool they come from: this run's, or one an earlier run of this job left
        draining = False               # this thread holds the spool's sending turn
        try:
            if self.cloud:
                with self.lock:
                    events, self._events = self._events, []
                src = self._spool if self._spool.pending() else next((o for o in self._old_spools if o.pending()), None)
                if src is not None:
                    # older metrics wait in a spool: newer ones queue behind them (order kept). One thread at a time
                    # sends from it. This run's spool goes first; then what earlier runs of the same job left
                    self._spool.append(metrics, self.run_id)
                    spooled, gen = [], None
                    if time.time() >= self._spool_next and self._spool_turn.acquire(False):
                        draining = True
                        spooled, gen = src.read(SPOOL_BATCH, src.run_id)
                    metrics = [m for m, _ in spooled]
                sent = metrics
                ctl, metrics, ev_back, head_refused = self._send_relay(p, metrics, events, box)
                events = []                # delivered, or put back just below
                if ev_back:
                    with self.lock:
                        self._events = (ev_back + self._events)[-EVENTS_MAX:]
                self._save_events(force=bool(ev_back))
                if spooled:
                    src.advance(_delivered_end(spooled, metrics), gen)
                elif metrics and spooled is None and not self._gone:
                    self._spool.append(metrics, self.run_id)
                if not metrics and sent and self._relay_full:
                    self._relay_full = False
                metrics = []           # what was not delivered is in the spool now (or was already)
            elif self.job_id and not self.offline:
                ctl, metrics = self._send_local(p, metrics, box)
            else:
                with self.lock:
                    self.metrics_buf = metrics + self.metrics_buf
                return None
            if metrics and not self._gone:
                with self.lock:
                    self.metrics_buf = metrics + self.metrics_buf
            if self.cloud and head_refused:
                return None             # the progress item (a state report) was refused: not delivered, retried
            if state:
                self._reported_state = state
            if "resumed_from_step" in p:
                self._resume_sent = True
            self._set_control(ctl)
            return ctl
        except Exception as e:
            if isinstance(e, _Kept):
                metrics = e.metrics            # what is still undelivered (the rest was delivered before it failed)
                if e.events is not None:
                    events = e.events
            if events:
                with self.lock:
                    self._events = (events + self._events)[-EVENTS_MAX:]
            if self.cloud and isinstance(e, _Kept):
                self._save_events()
            if metrics or spooled:   # keep metrics: on cloud in the spool (sent with a later request), else in memory
                if self.cloud:
                    if spooled is None:
                        self._spool.append(metrics, self.run_id)
                    elif spooled and isinstance(e, _Kept):
                        src.advance(_delivered_end(spooled, metrics), gen)   # the pages delivered before it failed
                else:
                    with self.lock:
                        self.metrics_buf = metrics + self.metrics_buf
            if self.cloud and not box["control"] and _status(e) is not None:
                # the relay answered but refused this report (e.g. too large): still read the control doc,
                # so a pause or cancel is not missed while reports fail
                self._poll_control()
            return None
        finally:
            if draining:
                self._spool_turn.release()

    def _send_relay(self, p, metrics, events, box):
        """-> (control, metrics to keep for the next send, events the relay refused, whether the progress item
        itself was refused). At most 20 items per request (the relay's limit; it ignores the rest): the progress
        item first, then the events waiting, then metrics in items below 60 KB each, in as many requests as needed
       . Every item is tracked by its index in its request: when a request fails, its items and all
        later ones are undelivered (raised as _Kept, with exactly those metrics and events; pages delivered before
        are not sent again). Backpressure (429): the relay names the refused items by their index
        (`refused`): their metrics go back for the next send (not this one: an item the relay refuses every time
        must not loop here), their events are kept for later, and a refused progress item (it carries a state) is
        not delivered; the items not sent yet are kept too. An older relay only answers how many items it stored
        (`buffered`), keeping the first ones of a request: a shortfall is the last items sent."""
        evq, chunks = list(events), _chunks(metrics)
        retry, ev_back, head_refused, ctl, first = [], [], False, {}, True
        while True:
            items, layout = [], []
            if first:
                items.append(dict(p, kind="progress"))
                layout.append(("p", None))
            n_ev = min(len(evq), RELAY_ITEMS - len(items))
            for ev in evq[:n_ev]:
                items.append(dict(ev, kind="event"))
                layout.append(("e", ev))
            evq = evq[n_ev:]
            room = RELAY_ITEMS - len(items)
            sent, chunks = chunks[:room], chunks[room:]
            for c in sent:
                items.append({"kind": "metrics", "metrics": c})
                layout.append(("m", c))
            full = False
            try:
                r = self._relay_call("POST", "progress", _finite({"items": items}), timeout=20)
            except Exception as e:
                st = _status(e)
                if st == 410:
                    r = self._finished_on_relay(e)
                elif st == 429 and isinstance(_err_json(e), dict):
                    # the job's metrics or events list at the relay is full (the Mac hasn't collected
                    # it). The rest of the request was stored; what was refused waits (metrics in the spool,
                    # events in memory and in the events file) and is retried after a poll interval.
                    r, full = _err_json(e), True
                    self._spool_next = time.time() + max(30.0, min(self.poll_s, 300.0))
                    if r.get("error") == "events buffer full":
                        if not self._events_full:
                            self._events_full = True
                            sys.stderr.write("[mlp] the relay's events list for this job is full (your computer has not "
                                             "collected it); events wait in %s\n" % self._events_path())
                    elif not self._relay_full:
                        self._relay_full = True
                        self._event("'%s': the relay's buffer for this job is full (your computer has not collected it); "
                                    "metrics wait on disk (%s) and are sent later"
                                    % (self.label, self._spool.path), level="warn")
                else:
                    if first:
                        raise
                    # a later page failed: it and everything after it is undelivered, the pages before are not
                    raise _Kept(e, retry + [m for k, w in layout if k == "m" for m in w] + [m for c in chunks for m in c],
                                ev_back + [w for k, w in layout if k == "e"] + evq)
            got = r.get("buffered") if isinstance(r, dict) else None
            idx = r.get("refused") if isinstance(r, dict) else None
            if full and isinstance(idx, list):
                lost = sorted(set(x for x in idx if isinstance(x, int) and not isinstance(x, bool) and 0 <= x < len(layout)))
            elif isinstance(got, int) and not isinstance(got, bool) and 0 <= got < len(items):
                lost = range(got, len(items))
            else:
                lost = []
            for i in lost:
                kind, what = layout[i]
                if kind == "m":
                    retry += what
                elif kind == "e":
                    ev_back.append(what)
                else:
                    head_refused = True
            if not full:
                self._events_full = False
            if not box["control"]:
                ctl = (r.get("control") if isinstance(r, dict) else None) or {}
                box["control"] = True
                self._set_control(ctl)                     # at once: later metrics requests may fail
            first = False
            if (not chunks and not evq) or self._gone or got == 0 or full:
                break
        ev_back += evq                  # not sent (the relay is full, or it took nothing): kept for later
        return ctl, retry + [m for c in chunks for m in c], ev_back, head_refused

    def _events_path(self):
        return os.path.join(self.dir, EVENTS_FMT % _file_id(self.run_id))

    def _only_this_run(self, path, off=0):
        """A shared spool or events file of an older mlp.py: does everything in it (past `off`) belong to this run?"""
        try:
            with open(path, "rb") as f:
                f.seek(off)
                for line in f:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue            # a partial last line (a crash mid-write)
                    if not isinstance(d, dict) or d.get("r") != self.run_id:
                        return False
            return True
        except OSError:
            return False

    def _open_spools(self):
        """Cloud: this run's metrics spool (.mlp_spool-<run_id>.jsonl), and the spools that earlier runs of
        this same job (the same job token fingerprint, recorded with each spool) left undelivered: they are delivered
        too, after this run's own. Another job's spool is never read, advanced or removed. The shared spool of an
        older mlp.py is taken over only when everything in it is this run's; otherwise it is left as it is."""
        self._spool = _Spool(self.dir, self._event, self.run_id, self.token_id, self.label)
        legacy = os.path.join(self.dir, SPOOL_FILE)
        if os.path.exists(legacy) and not os.path.exists(self._spool.path):
            try:
                with open(legacy + ".off") as f:
                    off = int(f.read().strip() or 0)
            except (OSError, ValueError):
                off = 0
            if self._only_this_run(legacy, off):
                try:
                    _replace(legacy, self._spool.path)
                    if os.path.exists(legacy + ".off"):
                        _replace(legacy + ".off", self._spool.offp)
                    self._spool.off = off
                    self._spool.write_meta()
                except OSError as e:
                    sys.stderr.write("[mlp] could not take over %s (%s)\n" % (legacy, e))
        if self.allow_foreign:
            return          # the folder may be shared with a live run of the same job: its spool is its own to send
        for mp in sorted(glob.glob(os.path.join(self.dir, ".mlp_spool-*.meta.json"))):
            m = _read_json(mp) or {}
            rid = m.get("run_id")
            if rid is None or str(rid) == self.run_id or not self.token_id or m.get("token_id") != self.token_id:
                continue
            sp = _Spool(self.dir, self._event, rid, self.token_id, m.get("label"))
            if sp.metap == mp and sp.pending():
                self._old_spools.append(sp)
                sys.stderr.write("[mlp] delivering the metrics an earlier run of this job (%s) left in %s\n" % (rid, sp.path))

    def _load_events(self):
        """Cloud: events the relay refused earlier (its events list was full), kept on disk; this run's only, in its
        own file (an older mlp.py's shared file is taken over only if everything in it is this run's)."""
        self._events_on_disk = False
        if not self.cloud:
            return
        path = self._events_path()
        legacy = os.path.join(self.dir, EVENTS_FILE)
        if os.path.exists(legacy) and not os.path.exists(path) and self._only_this_run(legacy):
            try:
                _replace(legacy, path)
            except OSError:
                pass
        try:
            with open(path) as f:
                kept = [json.loads(x) for x in f if x.strip()]
            self._events_on_disk = True
        except (OSError, ValueError):
            return
        evs = [d["e"] for d in kept if isinstance(d, dict) and d.get("r") == self.run_id and isinstance(d.get("e"), dict)]
        with self.lock:
            self._events = evs[-EVENTS_MAX:] + self._events

    def _save_events(self, force=False):
        """Cloud: keep the events waiting for the relay on disk (<checkpoint_dir>/.mlp_events-<run_id>.jsonl) once the
        relay has refused some, so a restarted runtime still sends them; removed when all are delivered."""
        if not self.cloud:
            return
        path = self._events_path()
        with self.lock:
            evs = list(self._events)
        try:
            if evs and (force or self._events_on_disk):
                _write_json_lines(path, [{"r": self.run_id, "e": ev} for ev in evs])
                self._events_on_disk = True
            elif not evs and self._events_on_disk:
                if os.path.exists(path):
                    os.unlink(path)
                self._events_on_disk = False
        except OSError as e:
            sys.stderr.write("[mlp] could not write the events file (%s)\n" % e)

    def _send_local(self, p, metrics, box):
        """-> (control, metrics to keep). The progress report (which returns the control) goes first, then
        the metrics: a batch the coordinator rejects can't hold up Pause or Cancel."""
        p["pid"], p["self_pid"] = os.getpid(), True
        err, ctl = None, None
        try:
            ctl = _http("POST", "%s/jobs/%s/progress" % (self.url, self.job_id), p, timeout=5)
            box["control"] = True
            self._set_control(ctl)                   # at once: posting metrics can take a while
        except Exception as e:
            if _status(e) == 404:   # the coordinator lost this job (reset): attach again, once
                self._attachment_lost()
            err = e
        if metrics and self.job_id:
            metrics = self._post_metrics(metrics)
        if err is not None:
            raise _Kept(err, metrics)
        return ctl, metrics

    def _post_metrics(self, metrics):
        """-> the metrics still to send. A batch the coordinator rejects (400/413/422) is split in halves;
        a single rejected metric is dropped with a warning. Anything else (coordinator unreachable, 5xx)
        keeps the rest for the next try."""
        todo = [metrics]
        while todo:
            batch = todo.pop(0)
            try:
                _http("POST", self.url + "/metrics", [dict(m, job_id=self.job_id, session_id=self.session_id,
                                                           tab_id=self.tab_id) for m in batch])
            except Exception as e:
                if _status(e) in (400, 413, 422):
                    if len(batch) > 1:
                        half = len(batch) // 2
                        todo[:0] = [batch[:half], batch[half:]]
                        continue
                    m = batch[0]
                    sys.stderr.write("[mlp] the coordinator refused metric %r at step %s (%s); dropped\n"
                                     % (str(m.get("name"))[:60], m.get("step"), _status(e)))
                    continue
                return batch + [m for b in todo for m in b]
        return []

    def _finished_on_relay(self, e):
        """The relay answered 410: the coordinator lists this job as finished. Training on would be
        invisible and could never be paused, so save and exit at the next step (via the cancel path)."""
        body = _err_json(e)
        ctl = (body.get("control") if isinstance(body, dict) else None) or {}
        if not self._gone:
            sys.stderr.write("[mlp] the coordinator lists this job as finished; saving and exiting "
                             "(register a new job to train again)\n")
        self._gone = True
        return {"control": dict(ctl, cancel=True, finished=True)}

    def _deliver(self, fn):
        """Send a terminal report (finished / released / exited): up to 3 tries before the process exits.
        No retries when there is nowhere to send it (offline, or never registered)."""
        if not self.cloud and (self.offline or not self.job_id):
            return fn()
        for i in range(3):
            r = fn()
            if r is not None:
                return r
            if i < 2:
                time.sleep(1.0 + i)
        return None

    def _event(self, msg, level="info"):
        """An event on the dashboard about this job (cloud: with the next relay request)."""
        sys.stderr.write("[mlp] %s\n" % msg)
        if self.cloud:
            with self.lock:
                self._events.append({"msg": msg, "level": level})
                over = len(self._events) - EVENTS_MAX
                if over > 0:
                    del self._events[:over]
            if over > 0:
                sys.stderr.write("[mlp] %d undelivered events dropped (more than %d waiting)\n" % (over, EVENTS_MAX))
        elif self.job_id and not self.offline:
            try:
                _http("POST", self.url + "/events", {"msg": msg, "level": level, "source": "claude", "job_id": self.job_id,
                                                     "session_id": self.session_id, "tab_id": self.tab_id}, timeout=5)
            except Exception:
                pass

    def _poller(self):
        last_priv = time.monotonic()
        while not self._stop.wait(self.poll_s):
            try:
                self._touch_owner()             # the folder stays this run's while it is alive (paused too)
            except Exception:
                pass                            # taken over by another run: the next save() raises
            if self.paused_since is None:
                if self._reported_state is None and not self.cloud and not self.offline:
                    # the coordinator was unreachable when the job started (e.g. it was restarting): keep
                    # trying, or the job stays unregistered (or shown as stopped) and can't be paused
                    self._attach(self._reg[0], self._reg[1], quiet=True)
                    if self.job_id:
                        self._write_jobfile()
                self._send(poller=True)
                if not self.cloud and not self.offline and self.job_id and time.monotonic() - last_priv > 600:
                    last_priv = time.monotonic()      # privacy can change (a session or tab made private)
                    before = self.private_eff
                    self._learn_privacy()
                    if self.private_eff != before:
                        self._write_jobfile()

    def _awaiting_fresh(self):
        """restore() found no checkpoint although the coordinator knows the job got further (expected_step >
        0): hold until the user confirms a fresh start (fresh_start in the control doc)."""
        if not self._no_ckpt:
            return False
        c = self.control or {}
        exp = c.get("expected_step")
        if c.get("fresh_start") or isinstance(exp, bool) or not isinstance(exp, (int, float)) or not exp > 0:
            return False
        return True

    def _below_floor(self):
        """restore() loaded a step below the control's min_restore_step (the lowest step this job may
        resume from without the user's OK): hold before the first training step, like the coordinator's own
        older-checkpoint hold, until the control allows it (accept_older or fresh_start, or a floor at or below the
        step: null when unknown). Only between restore() and the first step: the floor rises as the job trains."""
        if not self._floor_open or self._resumed_from is None:
            return False
        c = self.control or {}
        f = c.get("min_restore_step")
        if c.get("accept_older") or c.get("fresh_start") or isinstance(f, bool) or not isinstance(f, (int, float)):
            return False
        return self._resumed_from < f

    def _should_pause(self):
        c = self.control or {}
        if self._term or c.get("desired") == "paused" or c.get("exit_after_save") or c.get("cancel"):
            return True
        if self._offline_hold:          # unreachable, and the kept control says held or can't be trusted (113, 141)
            return True
        if self._carry_hold:            # a known hold not yet put on a replacement registration
            return True
        if self._awaiting_fresh() or self._below_floor():
            return True
        if self.cloud:
            mac_seen = c.get("mac_last_seen")
            mac_gone = mac_seen is not None and _now() - float(mac_seen) > 180
            if c.get("needs_mac") and (c.get("mac_asleep") or mac_gone):
                return True
            if c.get("pause_on_sleep") and (c.get("mac_asleep") or mac_gone):
                return True
        return False

    def _pause_reason(self):
        c = self.control or {}
        if c.get("desired") == "paused":
            return c.get("reason") or "user"
        if self._offline_hold and self._hold_saved:
            return self._hold_saved
        if self._offline_hold and self._authority_hold:
            return AUTH_HOLD
        if self._carry_hold:
            return self._carry_hold
        if self._awaiting_fresh():
            return "no checkpoint found"
        if self._below_floor():
            return OLDER_HOLD
        return "sleep"   # cloud job pausing itself because the Mac it depends on is asleep/unseen

    # -- time accounting -------------------------------------------------------
    def _compute_now(self):
        return self.compute_s + (time.monotonic() - self._t_mark if self.paused_since is None else 0.0)

    def _tick(self):
        t = time.monotonic()
        d = t - self._t_mark
        self._t_mark = t
        self.compute_s += d
        self.since_ckpt += d

    def _unit(self):
        """Start of a hook (step, epoch_end, checkpoint_if_due): the time since the end of the previous
        hook was one unit of work. The first one after init, restore() or a resume is not counted (model
        loading, warm-up). One warning event the first time a unit is longer than LONG_STEP_S."""
        if self._resumed_from is None:
            self._resumed_from = 0              # training started without restore(): a fresh start
        self._floor_open = False                # training has started: min_restore_step is no longer checked
        now = time.monotonic()
        if self._last_hook is not None:
            # a step slowed (or stopped) by the coordinator's fan limit still counts, at its raw
            # duration, for the 15-minute save bound (conservative: the next step may be slowed as much); it is only
            # left out of the long-step warning, which is about the work itself
            d = now - self._last_hook
            self._units.append(d)
            if d > LONG_STEP_S and not self._warned_long and not self._slowed:
                self._warned_long = True
                self._event("'%s': one step took %.1f min (more than %d min) at step %d. Checkpoints happen only "
                            "between steps, so a forced stop can lose that much on top of the last save; mlp.py "
                            "now saves earlier to keep within 15 min. Inside long phases call "
                            "ctl.checkpoint_if_due(state), or make steps shorter."
                            % (self.label, d / 60.0, int(LONG_STEP_S // 60), self.step_n), level="warn")

    def _hook_done(self):
        self._last_hook = time.monotonic()
        th = (self.control or {}).get("throttle")
        self._slowed = isinstance(th, (int, float)) and not isinstance(th, bool) and th > 0

    def _ckpt_due(self):
        """Save now if the interval has passed, or if waiting for the next hook (the longest recent step)
        and then saving would let more than MAX_LOSS_S of work be at risk."""
        longest = max(self._units) if self._units else 0.0
        return self.since_ckpt >= self.interval or self.since_ckpt + longest + self._save_s > MAX_LOSS_S

    # -- checkpoints -------------------------------------------------------------
    def checkpoints(self):
        """ckpt-<step>.pt files, oldest first; other names (ckpt-final.pt, copies) are ignored."""
        found = []
        for p in glob.glob(os.path.join(self.dir, "ckpt-*.pt")):
            m = CKPT_RE.match(os.path.basename(p))
            if m:
                found.append((int(m.group(1)), p))
        return [p for _, p in sorted(found)]

    def latest_checkpoint(self):
        c = self.checkpoints()
        return c[-1] if c else None

    def save(self, state, best=False):
        """Write a checkpoint. Right after it lands, an armed "Stop after next save" pauses the job and exits
        (_stop_after_save), except for the save of a pause or a finish (_save_no_stop: they end the run their own way)."""
        t0 = time.monotonic()
        state["step"] = self.step_n
        final = os.path.join(self.dir, "ckpt-%d.pt" % self.step_n)
        if os.path.exists(final) and not self._is_own(final):
            # another run's checkpoint at the same step (a folder taken over from a stale run): never replaced
            final = os.path.join(self.dir, "ckpt-%d-%s.pt" % (self.step_n, self.run_id))
        self._touch_owner(every=0)      # raises if another live run took the folder over meanwhile
        pk = _pack(state, drop=self.extras if self.drop_extras else ())
        pk["mlp"] = {"step": self.step_n, "epoch": self.epoch, "compute_s": self._compute_now(), "best": self.best,
                     "label": self.label, "run_id": self.run_id}
        fd, tmp = tempfile.mkstemp(prefix=".ckpt-", suffix=".tmp", dir=self.dir)
        os.close(fd)
        try:
            _dump(pk, tmp)
            sha = _sha256_file(tmp)
            _replace(tmp, final)              # atomic on the same filesystem
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        sc = {"label": self.label, "run_id": self.run_id, "step": self.step_n, "sha256": sha, "size": os.path.getsize(final)}
        _write_json_atomic(final + ".json", sc)
        self._own.add(final)
        self._last_saved = final
        self._fsync_dir()
        if best:
            bp = os.path.join(self.dir, "best.pt")
            if os.path.exists(bp) and not self._is_own(bp):
                bp = os.path.join(self.dir, "best-%s.pt" % self.run_id)    # best.pt is another run's: untouched
            _copy_atomic(final, bp, ".best-")   # fsynced before it replaces best.pt
            _write_json_atomic(bp + ".json", sc)
            self._own.add(bp)
            self._fsync_dir()
        for old in [p for p in self.checkpoints() if self._is_own(p)][:-self.keep]:
            try:
                os.unlink(old)
                self._own.discard(old)
                if os.path.exists(old + ".json"):
                    os.unlink(old + ".json")
            except OSError:
                pass
        took = time.monotonic() - t0
        self._save_s = took
        if took > 0.05 * self.interval and self.extras and not self.drop_extras:
            self.drop_extras = True             # saving too slow: drop extras rather than save less often
            sys.stderr.write("[mlp] checkpoint took %.1fs (>5%% of interval); dropping extras %s\n" % (took, self.extras))
        self.last_ckpt_at = _now()
        self.since_ckpt = 0.0
        if not getattr(self, "_no_stop_hook", False):
            self._stop_after_save()     # "Stop after next save": exits here (SystemExit) once this checkpoint is on disk
        return final

    def _save_no_stop(self, state):
        """save() for a pause or a finish: never acts on "Stop after next save" (no recursion into it). A flag, not
        an argument, so that a save() wrapped or overridden with the public signature keeps working."""
        self._no_stop_hook = True
        try:
            return self.save(state)
        finally:
            self._no_stop_hook = False

    def _stop_after_save_armed(self):
        c = self.control or {}
        return bool(c.get("stop_after_save") or c.get("stop_after_epoch"))     # (older coordinators: stop_after_epoch)

    def _stop_after_save(self):
        """"Stop after next save" (dashboard, `mlp stop-after-save`): right after a checkpoint has landed (a timed
        save in step() / checkpoint_if_due(), the save of epoch_end(), or a save() of the user's own), the job is
        reported paused (reason user, exited) and this process exits cleanly, freeing its CPU and RAM. Resume
        relaunches it from this checkpoint. Cancel takes priority; pause/finish saves skip it (_save_no_stop)."""
        if self._finishing or (self.control or {}).get("cancel") or not self._stop_after_save_armed():
            return
        with self._send_lock:       # like finish(): nothing of the poller's in flight, then the backlog, then the pause
            self._finishing = True
            self._flush_metrics()
            if not self.cloud:
                self._send()        # the new checkpoint and the last metrics reach the coordinator before the pause
            self._deliver(lambda: self._report("paused", reason="user", **self._exit_fields()))
        self._exit(0, "stopped after save (paused; Resume relaunches it from this checkpoint)")

    def _fsync_dir(self):
        try:
            dfd = os.open(self.dir, os.O_RDONLY)
            os.fsync(dfd)
            os.close(dfd)
        except OSError:
            pass

    def _kaggle_mounts(self):
        """Where Kaggle mounts this notebook's own previous output: /kaggle/input/<notebook> (or
        /kaggle/input/notebooks/<user>/<notebook>). The notebook comes from init(kaggle_slug=...),
        MLP_KAGGLE_SLUG or the control doc's kaggle_slug ("user/notebook"); without one, nothing is searched:
        other mounts are datasets or other notebooks, whose files must never be loaded."""
        slug = self.kaggle_slug or (self.control or {}).get("kaggle_slug")
        if not isinstance(slug, str) or not slug.strip("/"):
            return []
        parts = slug.strip("/").split("/")
        if len(parts) > 2 or not all(re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", x) for x in parts):
            return []
        name = parts[-1]
        mounts = [os.path.join(KAGGLE_INPUT, name)]
        if len(parts) == 2:
            mounts.append(os.path.join(KAGGLE_INPUT, "notebooks", parts[0], name))
        return [m for m in mounts if os.path.isdir(m)]

    def _kaggle_candidates(self):
        """Checkpoints in this notebook's own previous output (see _kaggle_mounts) at this run's path below
        KAGGLE_WORKING, newest first, each with a sidecar naming this job's label and run id (the files are not
        opened here; their sha256 is checked when copied). Empty if checkpoint_dir is not below KAGGLE_WORKING."""
        try:
            rel = os.path.relpath(os.path.realpath(self.dir), os.path.realpath(KAGGLE_WORKING))
        except ValueError:
            return []
        if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
            return []
        mounts = self._kaggle_mounts()
        if not mounts:
            self._event("'%s': no checkpoint in %s, and this notebook's own previous output is not known (pass "
                        "kaggle_slug=\"user/notebook\" to mlp.init or set MLP_KAGGLE_SLUG), so /kaggle/input is not "
                        "searched" % (self.label, self.dir), level="warn")
        found, seen = [], set()
        for mnt in mounts:
            root = os.path.realpath(mnt)
            for p in glob.glob(os.path.join(mnt, rel, "ckpt-*.pt")):
                m = CKPT_RE.match(os.path.basename(p))
                rp = os.path.realpath(p)
                if not m or rp in seen or not rp.startswith(root + os.sep):
                    continue            # a symlink out of the own output is not followed
                seen.add(rp)
                sc = self._trusted_sidecar(p, int(m.group(1)))
                if sc is not None:
                    found.append((int(m.group(1)), p, sc))
        return [(p, sc) for _, p, sc in sorted(found, key=lambda x: x[0], reverse=True)]

    def _trusted_sidecar(self, path, step=None):
        sc = _sidecar(path)
        if sc is None:
            sys.stderr.write("[mlp] not using %s: no sidecar (%s.json)\n" % (path, os.path.basename(path)))
            return None
        if sc.get("label") != self.label or str(sc.get("run_id")) != self.run_id or \
                (step is not None and sc.get("step") != step) or not isinstance(sc.get("sha256"), str):
            sys.stderr.write("[mlp] not using %s: its sidecar names another job or run\n" % path)
            return None
        return sc

    def _import_verified(self, src, sc, final):
        """Copy src to final (atomically) only if the copy's sha256 is the one in its sidecar; the sidecar
        goes with it. -> True if imported. The file is never opened as a checkpoint before."""
        fd, tmp = tempfile.mkstemp(prefix=".ckpt-", suffix=".tmp", dir=os.path.dirname(final))
        os.close(fd)
        try:
            shutil.copyfile(src, tmp)
            if _sha256_file(tmp) != sc["sha256"]:
                sys.stderr.write("[mlp] not using %s: its content does not match its sidecar's sha256\n" % src)
                return False
            _fsync_file(tmp)
            _replace(tmp, final)
            _write_json_atomic(final + ".json", sc)
            return True
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _import_checkpoint(self, src, sc):
        """Copy a checkpoint from the own previous Kaggle output into checkpoint_dir (verified), with its
        best.pt if this run has none yet and that one verifies too. Returns the local path or None."""
        final = os.path.join(self.dir, os.path.basename(src))
        if not self._import_verified(src, sc, final):
            return None
        best = os.path.join(os.path.dirname(src), "best.pt")
        if os.path.isfile(best) and not os.path.exists(os.path.join(self.dir, "best.pt")):
            bsc = self._trusted_sidecar(best)
            try:
                if bsc is not None:
                    self._import_verified(best, bsc, os.path.join(self.dir, "best.pt"))
            except OSError:
                pass
        self._fsync_dir()
        sys.stderr.write("[mlp] copied %s from the previous Kaggle run's output\n" % src)
        return final

    def restore(self, state, allow_foreign=False):
        """Load the newest readable checkpoint of this run into `state` (in place). Returns True if resumed.
        A checkpoint saved under another label or by another run is refused (a warning; older ones are still
        looked at, else training starts fresh) unless allow_foreign=True (then it is loaded, but this run keeps
        its own run id); checkpoints without that record (older mlp.py) are accepted. On Kaggle, when
        checkpoint_dir has none, the newest one in this notebook's own previous output whose sidecar matches
        (label, run id, sha256) is copied into checkpoint_dir first. Either way the next progress report says
        where the run started (resumed_from_step). If nothing was found although the coordinator knows the job
        reached a later step, this holds before training until the user confirms a fresh start (Resume); a
        known pause is held here too."""
        ok = self._restore_from(state, [(p, None) for p in reversed(self.checkpoints())], allow_foreign)
        if not ok and _on_kaggle():
            ok = self._restore_from(state, self._kaggle_candidates(), False)
        if ok:
            self._resumed_from, self._resume_sent = self.step_n, False
        elif self._resumed_from is None:
            self._resumed_from = 0
        self._no_ckpt = not ok
        self._last_hook = None
        self._send()
        # decided once, here, from the control known now: later on, expected_step is just the job's progress.
        # No control read yet (coordinator / relay unreachable): decided by the kept control if it holds one,
        # and by the first control that arrives otherwise.
        if not self._authoritative and self._no_ckpt and not (self._ctl_saved or {}).get("expected_step"):
            self._no_ckpt_open = True
        elif not self._awaiting_fresh():
            self._no_ckpt = False
        # : the step restored against the control's min_restore_step (the kept control's when none could
        # be read), decided here once: below it, the job holds before its first step until the control allows it
        self._floor_open = True
        self._floor_open = self._below_floor()
        if (self.cloud or (self.job_id and not self.offline)) and self._should_pause():
            self._hold_at_start()       # nothing new to save: what is on disk is what was just loaded
        return ok

    def _restore_from(self, state, candidates, allow_foreign):
        """candidates: [(path, None)] in checkpoint_dir, or [(path, sidecar)] verified Kaggle imports."""
        for path, ext_sc in candidates:
            if ext_sc is None:
                sc = _sidecar(path)
                if sc is not None and (sc.get("label") != self.label or str(sc.get("run_id")) != self.run_id) \
                        and not allow_foreign:
                    self._foreign_seen = True
                    sys.stderr.write("[mlp] not restoring %s: it belongs to job '%s' run %s, this is '%s' run %s "
                                     "(pass allow_foreign=True to restore() to use it anyway)\n"
                                     % (os.path.basename(path), sc.get("label"), sc.get("run_id"), self.label, self.run_id))
                    continue
            else:
                try:
                    path = self._import_checkpoint(path, ext_sc)
                except OSError as e:
                    sys.stderr.write("[mlp] could not copy %s (%s)\n" % (path, e))
                    path = None
                if path is None:
                    continue
            try:
                pk = _load(path)
                m = pk.get("mlp") or {}
                if not isinstance(m, dict):
                    m = {}
            except Exception as e:
                sys.stderr.write("[mlp] skipping unreadable checkpoint %s (%s)\n" % (path, e))
                continue
            owner, run = m.get("label"), m.get("run_id")
            if not allow_foreign and ((owner is not None and owner != self.label) or (run and str(run) != self.run_id)):
                self._foreign_seen = True
                sys.stderr.write("[mlp] not restoring %s: it was saved by job '%s' run %s, this is '%s' run %s "
                                 "(pass allow_foreign=True to restore() to use it anyway)\n"
                                 % (os.path.basename(path), owner, run, self.label, self.run_id))
                continue
            for k, sd in pk.get("objects", {}).items():
                if k in state and hasattr(state[k], "load_state_dict"):
                    state[k].load_state_dict(sd)
            state.update(pk.get("values", {}))
            _set_rng_state(pk.get("rng"))
            self.step_n = int(m.get("step", state.get("step", 0)))
            self.epoch = m.get("epoch", state.get("epoch", 0))
            self.compute_s = float(m.get("compute_s", 0.0))
            self.best = m.get("best")
            self.last_ckpt_at = pk.get("saved_at")
            self._t_mark = time.monotonic()
            self.since_ckpt = 0.0
            if not run or str(run) == self.run_id:
                self._own.add(path)     # another run's file (allow_foreign) stays theirs: never pruned
            sys.stderr.write("[mlp] resumed from %s (step %d)\n" % (os.path.basename(path), self.step_n))
            return True
        return False

    # -- the training-loop hooks ---------------------------------------------
    def log(self, step=None, **metrics):
        s = self.step_n if step is None else step
        spill = None
        with self.lock:
            for k, v in metrics.items():
                try:
                    v = float(v)
                except (TypeError, ValueError):
                    continue
                self.latest[k] = v
                self.metrics_buf.append({"run": self.run, "step": s, "name": k, "value": v, "source": "claude"})
            if len(self.metrics_buf) > MEM_METRICS:
                if self._spool is not None:
                    # cloud: never dropped in memory; the buffer goes to the disk spool, which is sent
                    # first (oldest first). Written outside the lock: the spool's warnings take it.
                    spill, self.metrics_buf = self.metrics_buf, []
                else:
                    self.metrics_buf = self.metrics_buf[-MEM_METRICS:]
        if spill:
            self._spool.append(spill, self.run_id)

    def step(self, state):
        self.step_n += 1
        state["step"] = self.step_n
        state["batch"] = int(state.get("batch", 0)) + 1
        self.epoch = state.get("epoch", self.epoch)
        self._tick()
        self._unit()
        if self._ckpt_due():
            self.save(state)
            self._send()
            self._stop_after_save()     # re-check with the fresh control doc returned by _send()
        if self._should_pause():
            self._pause(state)
        self._hook_done()

    def checkpoint_if_due(self, state):
        """For long phases between steps (a validation pass, building a dataset, a long eval): call it every
        few minutes inside them. Saves `state` when a save is due (the same rule as step(): the interval, or
        the 15-minute bound with the longest recent step), and honours pause / stop / cancel requests like
        step() does. It does not count a step. Returns True if it saved. A run resumed from such a save
        starts the phase again (state holds where training was, not where in the phase it was)."""
        self._tick()
        self._unit()
        saved = False
        if self._ckpt_due():
            self.save(state)
            self._send()
            self._stop_after_save()     # re-check with the fresh control doc returned by _send()
            saved = True
        if self._should_pause():
            self._pause(state)
        self._hook_done()
        return saved

    def epoch_end(self, state, metric=None, mode="min"):
        state["epoch"] = int(state.get("epoch", 0)) + 1
        state["batch"] = 0
        self.epoch = state["epoch"]
        self._tick()
        self._unit()
        best = False
        if metric is not None:
            m = float(metric)
            if self.best is None or (m < self.best if mode == "min" else m > self.best):
                self.best, best = m, True
        self.save(state, best=best)     # (stop-after-save is honoured inside save())
        self._send()
        self._stop_after_save()         # re-check with the fresh control doc returned by _send()
        if self._should_pause():
            self._pause(state)
        self._hook_done()

    def _flush_metrics(self):
        """Cloud, before 'finished': once the coordinator has the job as finished the relay takes
        nothing more from it (410), so the metrics still in memory and in the spool are delivered first,
        retrying for up to FLUSH_S (the relay may be full until the Mac collects it). What can't be delivered is
        reported as an event ("N metrics not delivered") and stays in the spool file in the output."""
        if not self.cloud:
            return
        with self._send_lock:           # no round-trip of the poller is in flight meanwhile (its batch is
            self._flush_locked()        # back in memory or in the spool once it is over)

    def _flush_locked(self):
        deadline = time.monotonic() + FLUSH_S     # wall time, requests included
        while True:
            with self.lock:
                mem = len(self.metrics_buf)
            if not mem and not self._spool.pending():
                return
            before = (mem, self._spool.off, self._spool.gen, self._spool._size())
            self._spool_next = 0.0
            self._send()
            with self.lock:
                mem = len(self.metrics_buf)
            if not mem and not self._spool.pending():
                return
            if self._gone or time.monotonic() >= deadline:
                break
            if (mem, self._spool.off, self._spool.gen, self._spool._size()) == before or self._relay_full:
                time.sleep(min(5.0, max(0.0, deadline - time.monotonic())))   # no progress (relay full or unreachable)
        with self.lock:
            left, self.metrics_buf = self.metrics_buf, []
        self._spool.append(left, self.run_id)
        n = self._spool.count(self.run_id)
        if n:
            self._event("'%s': %d metrics not delivered (the relay could not take them); they are kept in %s"
                        % (self.label, n, self._spool.path), level="warn")

    def finish(self, state=None, end_reason="done"):
        if self._resumed_from is None:
            self._resumed_from = 0
        if state is not None:
            self._save_no_stop(state)
        with self._send_lock:
            # serialized with the poller: from here on it sends nothing, and a round-trip of its that was in
            # flight is over (its batch is accounted for) before the backlog is flushed and 'finished' is sent
            self._finishing = True
            self._flush_metrics()
            if self.cloud:
                self._deliver(lambda: self._send(state="finished", extra={"end_reason": end_reason}))
            else:
                self._send(state="finished", extra={"end_reason": end_reason})
        if not self.cloud and self.job_id and not self.offline:
            def post():
                try:
                    return _http("POST", "%s/jobs/%s/state" % (self.url, self.job_id),
                                 {"state": "finished", "end_reason": end_reason})
                except Exception:
                    return None
            self._deliver(post)
        self._stop.set()
        self._restore_sigterm()
        try:
            self._touch_owner(every=0, released=True)    # finished: the folder is free for another run
        except Exception:
            pass
        if self._term:      # it arrived after the last step: everything is saved and reported, now obey it
            self._exit(0, "SIGTERM: finished and saved")

    # -- pause / resume ---------------------------------------------------------
    def _report(self, state, **kw):
        if self.cloud:
            return self._send(state=state, extra=kw)
        if not self.job_id or self.offline:
            return None
        try:
            body = dict(kw, state=state, pid=os.getpid(), self_pid=True)
            c = _http("POST", "%s/jobs/%s/state" % (self.url, self.job_id), body)
            self._set_control(c)
            return c
        except Exception as e:
            if _status(e) == 404 and state in ("paused", "running") and \
                    self._attachment_lost(keep_pause=(kw.get("reason") or "user") if state == "paused" else None):
                return self.control
            return None

    def _hold_at_start(self):
        """Before training (init, restore): the control asks for a pause, a stop or a cancel (e.g. a relaunched
        process the user paused again), or restore() found no checkpoint the coordinator expected. Nothing to
        save yet; report it and wait like a pause, or exit. The missing-checkpoint hold is not reported as a
        pause: the coordinator pauses the job itself on resumed_from_step 0."""
        c = self.control or {}
        reason = self._pause_reason()
        if c.get("cancel"):
            self._cancelled("the coordinator lists this job as finished" if self._gone else "cancelled before training started")
        if c.get("exit_after_save") or self._term:
            self._deliver(lambda: self._report("paused", reason=reason, **self._exit_fields()))
            self._exit(0, "asked to stop before training started (%s)" % reason)
        if self._awaiting_fresh() and c.get("desired") != "paused":
            self._event("'%s': no checkpoint found to resume from, although the job had reached step %s; holding "
                        "before training. Press Resume to start fresh from step 0." % (self.label, c.get("expected_step")),
                        level="warn")
            told = True
        elif self._below_floor() and c.get("desired") != "paused":
            # reported through resumed_from_step (the first progress report): the coordinator holds the job itself
            self._event("'%s': resumed from step %d, below step %s, the oldest checkpoint it may resume from without your "
                        "OK (more than 15 min of work would be lost); holding before training. Press Resume to continue "
                        "from step %d." % (self.label, self._resumed_from, c.get("min_restore_step"), self._resumed_from),
                        level="warn")
            told = True
        elif self._offline_hold and self._authority_hold:
            told = True                 # nothing to report: the job is not paused, its control is being waited for
        else:
            told = self._report("paused", reason=reason) is not None
        self._wait_paused(reason, told)

    def _exit_fields(self, **kw):
        """The fields of a report that ends this process's training (a guard / stop exit, a keep-warm release):
        exited, and in an interactive notebook process_alive too: the kernel, the process the
        coordinator knows, stays alive with its memory after the cell ends."""
        kw["exited"] = True
        if _in_notebook():
            kw["process_alive"] = True
        return kw

    def _cancelled(self, why):
        """Cancel: report finished (cancelled), give a Colab runtime back, exit."""
        self._deliver(lambda: self._report("finished", end_reason="cancelled"))
        self._release_runtime()
        self._exit(0, why)

    def _pause(self, state):
        self._tick()
        self._save_no_stop(state)
        c = self.control or {}
        if c.get("cancel"):
            self._cancelled("the coordinator lists this job as finished" if self._gone else "cancelled")
        reason = self._pause_reason()
        if self._term and c.get("desired") != "paused" and not c.get("exit_after_save"):
            self._terminated()
        if c.get("exit_after_save") or self._term:
            self._deliver(lambda: self._report("paused", reason=reason, **self._exit_fields()))
            self._exit(0, ("SIGTERM: saved and stopped (%s)" if self._term else "saved and stopped to free memory (%s)") % reason)
        told = self._report("paused", reason=reason) is not None
        self._wait_paused(reason, told)

    def _kaggle(self):
        return self.backend == "kaggle" or _on_kaggle()

    def _not_persistent(self):
        """Item 144: before a voluntary release of a Colab runtime (keep-warm), the checkpoint must survive the VM:
        checkpoint_dir inside the mounted Google Drive (COLAB_DRIVE is a mount point and the folder is in it), and the
        last checkpoint saved there reads back as written (its size and sha256 are the sidecar's). -> None if so,
        else the reason (the runtime is then kept, paused)."""
        if self.backend == "colab":
            root = os.path.realpath(COLAB_DRIVE)
            d = os.path.realpath(self.dir)
            if not _ismount(COLAB_DRIVE) or not d.startswith(root + os.sep):
                return "checkpoint is not on Google Drive; not releasing the runtime"
        own = [p for p in self.checkpoints() if self._is_own(p)]
        path = self._last_saved if self._last_saved and os.path.exists(self._last_saved) else (own[-1] if own else None)
        if path is None:
            # nothing saved and nothing trained in this runtime (a hold before the first step): nothing to lose
            return None if self.step_n == 0 else "no checkpoint saved; not releasing the runtime"
        sc = _sidecar(path) or {}
        try:
            size = os.path.getsize(path)
            ok = isinstance(sc.get("sha256"), str) and (sc.get("size") is None or sc.get("size") == size) and \
                _sha256_file(path) == sc["sha256"]
        except OSError:
            ok = False
        if not ok:
            return "the checkpoint %s could not be read back as saved (size / sha256); not releasing the runtime" \
                   % os.path.basename(path)
        return None

    def _wait_paused(self, reason, told):
        self.paused_since = time.monotonic()
        self._pause_why = reason
        self._set_hold(reason)
        sys.stderr.write("[mlp] paused (%s) at step %d; waiting for resume\n" % (reason, self.step_n))
        keep_warm = None
        keep_runtime = False            # the checkpoint is not safe outside this runtime: never released
        while True:
            time.sleep(2.0 if not self.cloud else self.poll_s)
            if not told:    # the 'paused' report was lost: repeat it, or the dashboard stays on "Pausing…"
                ctl = self._report("paused", reason=reason, paused=True)
                told = ctl is not None
            else:
                ctl = self._send(extra={"paused": True}) if self.cloud else self._poll_control()
            c = self.control or {}
            if c.get("cancel"):
                self._cancelled("cancelled while paused")
            if self._term and c.get("desired") != "paused" and not c.get("exit_after_save"):
                self._terminated()      # e.g. a cloud job waiting for the Mac: the coordinator wants it running
            if c.get("exit_after_save") or self._term:
                self._deliver(lambda: self._report("paused", reason=c.get("reason") or reason, **self._exit_fields()))
                self._exit(0, "%sstopped while paused (%s)" % ("SIGTERM: " if self._term else "", c.get("reason") or reason))
            if ctl is not None and not self._should_pause():
                break                                  # a Resume that arrived wins over the keep-warm release
            if not self.cloud and not self.job_id and not self.offline:
                self._register_paused()                # registration failed earlier: keep trying, held paused
            if self.cloud and not self._kaggle():
                # : a Kaggle job is never released for keep-warm (resuming a new Kaggle version from
                # its previous output is unproven): it keeps its runtime, paused, until Resume, cancel, a stop, or
                # Kaggle's own session limit. Colab: released after keep_warm_minutes.
                kw = c.get("keep_warm_minutes")       # 0 = release at once (was read as "unset" -> 20 min)
                keep_warm = 20.0 if kw is None else float(kw)
                if not keep_runtime and time.monotonic() - self.paused_since > keep_warm * 60:
                    why = self._not_persistent()
                    if why:
                        keep_runtime = True     # checked once per pause; it stays paused until Resume, cancel or a stop
                        self._event("'%s': %s" % (self.label, why), level="warn")
                    else:
                        self._deliver(lambda: self._report("paused", reason=reason, **self._exit_fields(released=True)))
                        self._release_runtime()
                        self._exit(0, "paused longer than keep_warm_minutes; runtime released")
        self.paused_since = None
        self._pause_why = None
        self._set_hold(None)
        self._no_ckpt = False           # a fresh start was confirmed (or a checkpoint was not expected)
        self._floor_open = False        # an older checkpoint was accepted (or the floor allows it now)
        self._t_mark = time.monotonic()
        self._last_hook = None          # the first step after a resume is not timed (warm-up)
        self._report("running")
        sys.stderr.write("[mlp] resumed at step %d\n" % self.step_n)

    def _poll_control(self):
        """Read the control doc alone (no progress report). Mac: a 404 while paused means the coordinator
        lost this job (reset): it is registered again and held paused."""
        if self.cloud:
            self._poll_err = None
            try:
                c = self._relay_call("GET", "control", timeout=10)
            except Exception as e:
                self._poll_err = e
                return None
            if not isinstance(c, dict):
                return None
            if c.get("finished") is True or c.get("state") == "finished":
                self._gone = True              # like a 410 on progress: save and exit, via the cancel path
                c = dict(c, cancel=True)
            self._set_control(c)
            return c
        if not self.job_id or self.offline:
            return None
        if self._carry_hold:
            self._put_carried_hold()
        try:
            c = _http("GET", "%s/jobs/%s/control" % (self.url, self.job_id), timeout=5)
        except Exception as e:
            if _status(e) == 404 and self.paused_since is not None and \
                    self._attachment_lost(keep_pause=self._known_hold()):
                return self.control
            return None
        self._set_control(c)
        return c

    def _release_runtime(self):
        if self.backend == "colab":
            try:
                from google.colab import runtime  # type: ignore
                runtime.unassign()
            except Exception:
                pass
        # Kaggle: exiting the script ends the kernel session and stops quota use.

    def _exit(self, code, why):
        sys.stderr.write("[mlp] exiting: %s (step %d)\n" % (why, self.step_n))
        self._stop.set()
        try:
            self._touch_owner(every=0, released=True)    # a clean exit: a relaunch may take the run over at once
        except Exception:
            pass
        sys.stdout.flush()
        sys.stderr.flush()
        raise SystemExit(code)


def _delivered_end(spooled, left):
    """spooled: [(metric, spool offset after it)] that were sent; left: what the relay did not take (always a
    suffix of them). -> the spool offset up to which everything was delivered (or dropped as oversized), or
    None if nothing was."""
    if not left:
        return spooled[-1][1] if spooled else None
    first = left[0]
    for i, (m, _) in enumerate(spooled):
        if m is first:
            return spooled[i - 1][1] if i > 0 else None
    return None


class _Spool(object):
    """Cloud metrics the relay could not take yet (its buffer for this job is full, or the request failed),
    one spool per run: <checkpoint_dir>/.mlp_spool-<run_id>.jsonl, oldest first, one {"r": run_id, "m":
    metric} per line. Lines before the offset kept in .mlp_spool-<run_id>.jsonl.off are delivered. Which job it
    belongs to (run id, job token fingerprint, label) is in .mlp_spool-<run_id>.meta.json, so a later run of the same
    job can deliver what is left. At most SPOOL_MAX bytes: the oldest lines are dropped then, with a warning event.
    Lines of another run are never sent. Its own lock: the poller and the training thread both send."""

    def __init__(self, d, warn, run_id, token_id=None, label=None):
        self.run_id = str(run_id)
        self.path = os.path.join(d, SPOOL_FMT % _file_id(run_id))
        self.offp = self.path + ".off"
        self.metap = self.path[:-len(".jsonl")] + ".meta.json"
        self.meta = {"run_id": self.run_id, "token_id": token_id, "label": label}
        self.warn = warn
        self.lock = threading.Lock()
        self.gen = 0                          # bumped whenever offsets change meaning (file rewritten/removed)
        try:
            with open(self.offp) as f:
                self.off = int(f.read().strip() or 0)
        except (OSError, ValueError):
            self.off = 0

    def _size(self):
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0

    def pending(self):
        with self.lock:
            return self._size() > self.off

    def _set_off(self, off):
        size = self._size()
        self.off = off
        try:
            if off >= size:                   # all delivered: start over with an empty file
                for f in (self.path, self.offp, self.metap):
                    if os.path.exists(f):
                        os.unlink(f)
                self.off = 0
                self.gen += 1
            elif off > 8 * 1024 * 1024 and off > size // 2:
                self._compact(size - off)     # most of the file is delivered: drop that part
            else:
                with open(self.offp + ".tmp", "w") as f:
                    f.write(str(off))
                _replace(self.offp + ".tmp", self.offp)
        except OSError as e:
            sys.stderr.write("[mlp] spool: %s\n" % e)

    def _compact(self, keep):
        """Rewrite the spool with only the last `keep` bytes of its undelivered lines (whole lines). -> the
        number of undelivered lines dropped."""
        tmp = self.path + ".tmp"
        dropped = 0
        with open(self.path, "rb") as src, open(tmp, "wb") as dst:
            start = max(self.off, self._size() - keep)
            src.seek(start)
            if start > self.off:
                src.seek(start - 1)
                if src.read(1) != b"\n":
                    src.readline()            # inside a line: skip to the next whole one
            cut = src.tell()
            src.seek(self.off)
            left = cut - self.off
            while left > 0:
                b = src.read(min(left, 1 << 20))
                if not b:
                    break
                dropped += b.count(b"\n")
                left -= len(b)
            src.seek(cut)
            shutil.copyfileobj(src, dst)
        _replace(tmp, self.path)
        if os.path.exists(self.offp):
            os.unlink(self.offp)
        self.off = 0
        self.gen += 1
        return dropped

    def write_meta(self):
        try:
            _write_json_atomic(self.metap, self.meta)
        except OSError as e:
            sys.stderr.write("[mlp] spool: %s\n" % e)

    def count(self, run_id):
        """Undelivered metrics of this run in the spool."""
        n = 0
        with self.lock:
            try:
                with open(self.path, "rb") as f:
                    f.seek(self.off)
                    for line in f:
                        try:
                            d = json.loads(line)
                        except ValueError:
                            continue
                        n += isinstance(d, dict) and d.get("r") == run_id and isinstance(d.get("m"), dict)
            except OSError:
                pass
        return n

    def append(self, metrics, run_id):
        if not metrics:
            return
        data = "".join(json.dumps({"r": run_id, "m": _finite(m)}, default=str) + "\n" for m in metrics).encode()
        with self.lock:
            try:
                size = self._size()
                if size - self.off + len(data) > SPOOL_MAX:
                    before = size - self.off
                    lost = 0
                    if len(data) > SPOOL_MAX:
                        n0 = data.count(b"\n")
                        data = data[len(data) - SPOOL_MAX:]
                        data = data[data.index(b"\n") + 1:] if b"\n" in data else b""
                        lost += n0 - data.count(b"\n")
                    if before > 0:
                        lost += self._compact(max(0, SPOOL_MAX - len(data)))
                    dropped = before - (self._size() - self.off)
                    self.warn("metrics spool over %d MB (the relay could not take them for a long time); dropped "
                              "the oldest %d metrics (%.2f MB)" % (SPOOL_MAX // (1024 * 1024), lost,
                                                                   max(0, dropped) / 1048576.0), level="warn")
                if not os.path.exists(self.metap):
                    self.write_meta()
                with open(self.path, "ab") as f:
                    f.write(data)
            except OSError as e:
                self.warn("could not write the metrics spool (%s); %d metrics lost" % (e, len(metrics)), level="warn")

    def read(self, budget, run_id):
        """-> ([(metric, offset after its line)] from the oldest undelivered line, about `budget` bytes,
        the spool generation they belong to)."""
        out, skip_to = [], None
        with self.lock:
            try:
                with open(self.path, "rb") as f:
                    f.seek(self.off)
                    used = 0
                    while used < budget:
                        line = f.readline()
                        if not line or not line.endswith(b"\n"):
                            break
                        used += len(line)
                        try:
                            d = json.loads(line)
                        except ValueError:
                            d = None
                        if isinstance(d, dict) and d.get("r") == run_id and isinstance(d.get("m"), dict):
                            out.append((d["m"], f.tell()))
                        elif out:
                            out[-1] = (out[-1][0], f.tell())     # another run's line (or a bad one): passed over
                        else:
                            skip_to = f.tell()
            except OSError:
                pass
            if not out and skip_to is not None:
                self._set_off(skip_to)
            return out, self.gen

    def advance(self, off, gen):
        """Everything up to `off` was delivered. Ignored if the file was rewritten since the read (then a few
        metrics may be sent twice; never lost)."""
        if off is None:
            return
        with self.lock:
            if gen == self.gen and off > self.off:
                self._set_off(off)


class _Kept(Exception):
    """A report failed after the metrics (cloud: and events) were partly delivered: carries what is left of them
    (events None: none were sent)."""
    def __init__(self, err, metrics, events=None):
        Exception.__init__(self, str(err))
        self.err, self.metrics, self.events = err, metrics, events
        self.code = _status(err)
        self.response = getattr(err, "response", None)


# ----------------------------------------------------------------------------- module-level API
def init(**kw):
    """Make the controller of this process. A notebook cell run again replaces the previous one: its poller is
    stopped and joined first, so it can't keep reporting its frozen step."""
    global _ctl
    old, _ctl = _ctl, None
    if old is not None:
        old._stop.set()
        t = getattr(old, "_thread", None)
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=30)
    _ctl = Controller(**kw)
    return _ctl


def step(state):
    return _ctl.step(state)


def log(**metrics):
    return _ctl.log(**metrics)


def epoch_end(state, metric=None, mode="min"):
    return _ctl.epoch_end(state, metric=metric, mode=mode)


def checkpoint_if_due(state):
    return _ctl.checkpoint_if_due(state)


def finish(state=None):
    return _ctl.finish(state)
