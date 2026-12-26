"""Coordinator logic: sessions, tabs, jobs (pause state machine), leases + scheduler,
swap/RAM guard, anomaly rules, state building and the public (allowlisted) snapshot."""
import ctypes
import ctypes.util
import getpass
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import shlex
import socket
import sqlite3
import statistics
import subprocess
import threading
import time
import urllib.parse

import psutil

from . import lifecycle
from . import oslayer
from . import sysmon
from .oslayer import PC, SIGCONT, SIGKILL, SIGSTOP, SIGTERM

VERSION = "1.2.0"
HOME = os.path.expanduser("~")
# BASE is where the code is installed (venv, web/dist, the sleepwatch binary). DATA is where this
# instance writes (logs/, run/, the default state.db): ~/.ml-progress, or MLP_HOME for a test instance.
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DATA = os.path.join(HOME, ".ml-progress")
DATA = os.path.abspath(os.path.expanduser(os.environ.get("MLP_HOME") or DEFAULT_DATA))
LOG_DIR = os.path.join(DATA, "logs")
RUN_DIR = os.path.join(DATA, "run")
PORT = int(os.environ.get("MLP_PORT", "7777"))      # override only for isolated test instances
DB_PATH = os.path.abspath(os.path.expanduser(os.environ.get("MLP_DB") or os.path.join(DATA, "state.db")))
# Anything but the default instance (port 7777, ~/.ml-progress/state.db) is a test instance: it must
# not read the Keychain publish token, call the real kaggle CLI or run the sleep watcher (which talks
# to :7777) unless that is asked for explicitly.
ISOLATED = PORT != 7777 or bool(os.environ.get("MLP_DB")) or DATA != os.path.abspath(DEFAULT_DATA)
ALLOW_KEYCHAIN = not ISOLATED or os.environ.get("MLP_ALLOW_KEYCHAIN") == "1"
ALLOW_KAGGLE = not ISOLATED or os.environ.get("MLP_ALLOW_KAGGLE") == "1"
# ...nor does it start the fan monitor (tests feed readings in)
ALLOW_FANWATCH = not ISOLATED or os.environ.get("MLP_ALLOW_FANWATCH") == "1"


def check_instance():
    """A test instance may never open the live database."""
    live = os.path.join(os.path.realpath(DEFAULT_DATA), "state.db")
    if ISOLATED and os.path.realpath(DB_PATH) == live:
        raise SystemExit("refusing to start: a non-default instance (MLP_PORT=%d) would open the live "
                         "database %s; set MLP_HOME (and MLP_DB) to a temp dir" % (PORT, live))

DEFAULT_SETTINGS = {
    "backends": {"mac": True, "colab": True, "kaggle": True},
    "ram_headroom_gb": oslayer.RAM_RESERVE_GB,
    "guard_mode": "growth",          # growth | strict
    "swap_growth_mb": oslayer.SWAP_GROWTH_MB,
    "pause_cloud_on_sleep": False,
    "keep_warm_minutes": 20,
    "stall_steps": 500,
    "public_site_url": "",           # (publishing is manual: there is no timed publish, see REMOVED_SETTINGS)
    "wake_grace_s": 180,
    "mac_gpu_slots": 1,              # Mac GPU jobs at once (0 = none)
    # the fan limit: quiet | balanced | full (no limit) | custom (fan_max_rpm). See Core.heat_tick.
    "fan_limit": "full",
    "fan_max_rpm": 3000,
    # caps on what Mac leases may add up to; 0 = no cap
    "max_cpu_cores": 0,
    "max_ram_gb": 0,
    "max_mac_jobs": 0,               # granted Mac leases at once (1 = one Mac job at a time)
    # live CPU-% cap (0 = off, or 10..95) and Tier 3 agent-child throttling
    "cpu_cap_pct": 0,
    # GPU utilisation is device-wide. Only jobs with a granted Mac GPU lease are slowed.
    "gpu_cap_pct": 0,
    "throttle_agent_children": True,
    "throttle_agent_duty": False,
    # Health, plan, facts, recaps and metrics written before the visibility boundary (Core: visibility_boundary)
    # are withheld from the public snapshot: an older version stored them without the "private" of the
    # envelope they came in. True: the user has looked at them and wants them published.
    "publish_unmarked": False,
}
FAN_PRESETS = {"quiet": 2000, "balanced": 3500, "full": None}
# whole numbers, with their bounds
INT_SETTINGS = {"fan_max_rpm": (1500, 7000), "max_cpu_cores": (0, None), "max_mac_jobs": (0, None), "mac_gpu_slots": (0, None),
                "cpu_cap_pct": (0, 95), "gpu_cap_pct": (0, 95)}
# settings that are nobody's business but the user's: a change is logged in a private event
LOCAL_SETTINGS = {"fan_limit", "fan_max_rpm", "max_cpu_cores", "max_ram_gb", "max_mac_jobs", "mac_gpu_slots",
                  "cpu_cap_pct", "gpu_cap_pct", "throttle_agent_children", "throttle_agent_duty", "publish_unmarked"}
# Settings that no longer exist: a stored value is removed at startup, and PUT /settings refuses them.
REMOVED_SETTINGS = {"publish_auto_minutes": "timed auto-publish was removed: publishing is manual, a snapshot is "
                                            "sent only when Publish is pressed (POST /publish)"}
JOB_STATES = {"running", "pausing", "paused", "resuming", "needs_relaunch", "finished"}
PAUSE_REASONS = {"user", "sleep", "guard", "quota", "heat"}
SOURCES = {"claude", "research", "user"}
LOWER_IS_BETTER = re.compile(r"loss|err|perplex|ppl|mse|mae|rmse|wer|cer|nll", re.I)
CKPT_MAX_AGE_S = 15 * 60
HEARTBEAT_TIMEOUT_S = 120
GUARD_GRACE_S = 45                   # how long the guard waits for a job it asked to save and stop
GUARD_TERM_GRACE_S = 60              # ...then SIGTERM; this long after it, SIGKILL (see Core._stops_tick)
GUARD_KILL_WAIT_S = 10               # a process still there this long after SIGKILL is given up on
PID_START_TOLERANCE_S = 0.001        # a pid is the job's process only if its creation time is exactly the stored one
COOP_ONLY = "its process wasn't started by the coordinator or by mlp.py"
WAITING = "waiting for resources"    # jobs.reason of a Mac job whose relaunch waits for admission
JOB_ALIVE_S = 120                    # a job that reported this recently keeps its lease without session heartbeats
SILENT_S = 600                       # a job that should be reporting and has said nothing for this long is taken to be gone
DRAIN_FRESH_S = 300                  # ...for a cloud job only while the last relay drain that covered it is no older than this
KAGGLE_FIRST_REPORT_S = 1800         # ...but a Kaggle notebook that was just re-pushed gets this long for its first report
# columns of a job that tell its notebook what to do (relay_control_doc): a change goes to the relay without waiting
RELAY_COMMANDS = ("desired", "cancel_requested", "stop_after_epoch", "exit_after_save", "fresh_start", "accept_older")
CONFIRM_STOPPED = "confirm the old run has stopped"             # jobs.reason: Resume asked for once more (request_resume)
NO_CHECKPOINT = "no checkpoint found; press Resume to start fresh"   # jobs.reason: a relaunch that found nothing to restore
# jobs.reason: a relaunch that resumed far behind the last known step (step X of Y, minutes of work lost)
OLDER_CHECKPOINT = "resumed from an older checkpoint (step %d of %d, about %d min lost); press Resume to continue from it"
DETACHED = "detached: its process now runs"                     # jobs.reason: see Core._attached
# ...as it is stored (and published): it never names the other job, which may be private. The successor's
# label goes into the job's event only (private when either job is). Older rows named it: see _public_reason.
DETACHED_REASON = DETACHED + " another job"
OLD_RUNNING = "the old process is still running"                # a relaunch waits for the job's previous process
DECLARE = "declare its resources: POST /leases for this job first"   # a relaunch under a cap with no known sizes
# a job that said it exited while its process is still there (a notebook kernel): flagged after this long
# (at once when the report says so itself, "process_alive": true)
LINGER_FLAG_S = 30
MAX_CWD = 1000
QUARANTINE_KEEP_DAYS = 30            # relay items and rows that could not be applied (table quarantine)
COOP_QUIET_S = 600                   # a guard stop request for a job without a pid whose session went quiet is given up on after this
STALE_EXPIRE_S = 86400               # a session without heartbeats for this long is as good as ended for its jobs without a pid
RELAY_SEQ_RESET_S = 60               # a lower relay seq this much later than the last applied one: the relay's counter started over
RESUME_LOSS_S = 15 * 60              # a relaunch that lost more work than this (at the job's recent rate) is flagged
# housekeeping (Core.housekeeping): what is deleted, and how often. Events and metrics are kept for good.
OUTBOX_KEEP_DAYS = 14                # delivered heartbeat items (commands, notes, changes)
LEASE_KEEP_DAYS = 30                 # released and refused leases
FLAG_KEEP_DAYS = 90                  # resolved anomaly flags
FLAG_COOLDOWN_MAX_S = 3600           # the longest flag cooldown in use: older in-memory cooldown entries are dropped
HOUSEKEEPING_EVERY_S = 3600
# the fan limit & unified throttle controller (Core.heat_tick / Core.cpu_cap_tick)
HEAT_OVER_S = 6                      # a fan above the limit for this long: over the limit (cut fast)
HEAT_STEP_S = 12                     # one level up per this while over
HEAT_COOL_STEP_S = 30                # one level down per this below the release threshold (recover slowly)
HEAT_MARGIN_RPM = 300                # the release threshold: this far under the limit...
HEAT_MIN_MARGIN_RPM = 150            # ...but never less than this above the fans' own minimum speed (they never spin slower)
HEAT_LIMIT_OVER_MIN_RPM = 300        # a custom limit must be at least this far above the fans' minimum speed
HEAT_ATLIMIT_S = 60                  # at or under the limit (not under the release threshold) for this long: one level down
HEAT_PAUSE_S = 60                    # still over this long at level 5: a job is paused (and every this long, the next one)
HEAT_RESUME_S = 120                  # below the release threshold for this long: a job paused for heat is resumed
HEAT_STALE_S = 30                    # no reading from the fan monitor for this long: there are no readings
HEAT_NODATA_S = 1800                 # no usable reading for this long: the limit is suspended (everything released and resumed)
HEAT_DUTY = {2: 0.75, 3: 0.50, 4: 0.35, 5: 0.20}   # levels 2-5: the share of every slice a slowed job runs
HEAT_SLICE_S = 2.0
CPU_DUTY_FLOOR = 0.20                # hard duty floor (max ~1.6 s stop on a 2 s slice: no DataLoader/RPC timeouts)
CPU_RECOVER_STEP = 0.10              # recover slowly: +10% duty per CPU_RECOVER_S while under target
CPU_RECOVER_S = 5.0
GPU_SAMPLE_TTL_S = 5.0              # never keep throttling on a stale GPU reading
GPU_WINDOW_S = 4.0                  # smooth bursts across two full throttle cycles
TIER3_DUTY_FLOOR = 0.50              # opt-in agent-child slicing never drops below 50%
TIER3_HOT_CPU_PCT = 200.0            # opt-in agent-child slicing requires >200% CPU (2+ cores)...
TIER3_HOT_HOLD_S = 30.0              # ...sustained for at least 30 s
TIER3_BG_CPU_PCT = 15.0              # default Tier 3 taskpolicy -b threshold (% of one core)
PAUSING_FREEZE_S = 90                # mlp.py pausing fallback: freeze after 90 s without confirmation
STOP_TERM_GRACE_S = 30               # user Stop: SIGTERM -> SIGKILL grace
DESC_SCAN_S = 5.0                    # Tier 1 descendant rescan interval
TASKPOLICY = "/usr/sbin/taskpolicy"  # level 1 and up: background priority (-b), undone with -B
ONE_AT_A_TIME = oslayer.words("one Mac job at a time (your setting)")
LOG = logging.getLogger("mlp")


# ---- public-snapshot scrubbing (see Core.scrub)
_STOP = r"(?:\\ |[^\s'\"),;])"       # one character of a path; "\ " is an escaped space
_ROOTS = (r"(?:(?:/Users|/home|/private|/var/folders|/Volumes|/content/drive|/kaggle|/tmp|/opt)"
          r"|(?<![\w.\-])(?:/root|/content|/mnt|/workspace|/var|/etc|/Library|/usr|/Applications|/System|/data|/srv|/nix|/proc)"
          r"|~)/")
# the last component of an unquoted path can hold a space too ("…/final cut.mov"): one or two more
# words are part of the path when they end in a file extension (see _path_sub)
_TAIL = r"(?P<tail>(?: [^\s/'\"),;]+)? [^\s/'\"),;.]+\.[A-Za-z][A-Za-z0-9]{0,4}(?![\w/]))?"
_PATH_RE = re.compile(
    # the first group matches anywhere in a string (as before); the wider second group only where a
    # path starts, so "https://site.org/content/x" is not mistaken for a local path
    r"(?P<path>" + _ROOTS + r"%s*"
    # a path with spaces goes on while the next chunk still contains a slash
    r"(?: %s*/%s*)*)" % (_STOP, _STOP, _STOP) + _TAIL)
# Windows: C:\Users\name\… (also with forward slashes, or with the backslashes doubled as in JSON text),
# continuing across spaces while the next chunk still contains a separator
_WSTOP = r"[^\s'\"),;]"
# (any drive, any folder: D:\data\…, E:/sets/…; not "x://", which is an address)
_WDRIVE = r"(?<![A-Za-z0-9/])[A-Za-z]:(?:\\{1,2}|/(?!/))(?=[^\s\\/'\"),;])"
_WPATH_RE = re.compile(r"(?P<path>%s%s*(?: [^\s'\"),;\\/]*[\\/]%s*)*)" % (_WDRIVE, _WSTOP, _WSTOP)
                       + _TAIL, re.I)
# an app bundle's name usually has spaces ("/Applications/Final Cut Pro.app/Contents/…"): up to its ".app"
# it is one component (scrub() puts a name without spaces in its place before the path rules run)
_APP_RE = re.compile(r"(?<![\w.\-])((?:/System)?/Applications/)[^/\n'\"),;]{1,80}?\.app(?=[/\s'\"),;]|$)")
# a quoted path is one unit up to the closing quote: "/Users/x/My Project/final cut.mov" has spaces in its
# last component, which the rule above cannot follow
_QPATH_RE = re.compile(r"""(["'])(?:%s|%s)(?:(?!\1)[^\n])*\1""" % (_ROOTS, _WDRIVE))
# (it can only start where an address starts: without that, every position of a long word was tried, and
# each try ran to the end of the word: 0.9 s for 20,000 characters)
_EMAIL_RE = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+\.[\w.-]+")
# a webhook address is a credential: whoever has it can post
_WEBHOOK_RE = re.compile(r"(?i)https://(?:hooks\.slack\.com/(?:services|workflows|triggers)"
                         r"|(?:[\w-]+\.)?discord(?:app)?\.com/api/webhooks)/[^\s'\"<>)]+")
_URL_RE = re.compile(r"(https?://[^\s'\"<>)]+)")
# Link parameters that carry a credential (signed storage links: S3, Google Cloud, Azure SAS, CloudFront; OAuth
# codes and tokens; plain keys and passwords): their values never leave the Mac. Names compared case-insensitively;
# X-Amz-* and X-Goog-* by prefix. A parameter whose value is an opaque token goes too, whatever its name.
_URL_SECRET_PARAMS = {"sig", "signature", "token", "access_token", "key", "apikey", "api_key", "auth", "policy",
                      "key-pair-id", "se", "sp", "sv", "sr", "skoid", "sktid", "code", "password", "secret"}
_URL_SECRET_PREFIXES = ("x-amz-", "x-goog-")
_URL_ANY_RE = re.compile(r"(?i)\bhttps?://[^\s'\"<>)]+")
_URL_USERINFO_RE = re.compile(r"(?i)^(https?://)[^/?#@\s]+@")
# an opaque token: 32 or more letters, digits, "-" and "_" in one piece (see _opaque)
_OPAQUE_RE = re.compile(r"(?<![A-Za-z0-9_\-])[A-Za-z0-9_\-]{32,}(?![A-Za-z0-9_\-])")
_WORDY_RE = re.compile(r"[a-z]{6}")
_IP4_RE = re.compile(r"(?<!\d)(?<!\d\.)(?:\d{1,3}\.){3}\d{1,3}(?!\d|\.\d)")     # exactly four octets
_IP6_RE = re.compile(r"(?<![0-9A-Za-z:.])(?:[0-9A-Fa-f]{1,4})?(?::[0-9A-Fa-f]{0,4}){2,7}(?![0-9A-Za-z:])")
_NETS4 = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
                                            "169.254.0.0/16", "100.64.0.0/10")]
_NETS6 = [ipaddress.ip_network(n) for n in ("fc00::/7", "fe80::/10", "::1/128")]
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}(?:\.[A-Za-z0-9_-]*)?")
_PREFIX_RE = re.compile(r"\b(?:sk|pk|ghp|gho|ghs|ghu|ghr|github_pat|hf|xox[abprs]|AKIA|AIza)[-_A-Za-z0-9]{12,}")
_KEYVAL_RE = re.compile(r"(?i)(token|secret|password|passwd|api[_-]?key)[\"']?\s*[=:]\s*(?!\[secret\])(?:\"[^\"]*\"|'[^']*'|\S+)")
# the same without a sign in between, when the value is quoted: password "x", secret 'y'
# (not token: 'the token "[CLS]"' is ordinary text here)
_KEYQUOTE_RE = re.compile(r"(?i)\b(secret|password|passwd)\s+(?:\"[^\"\n]*\"|'[^'\n]*')")
_HEX_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z])")
_names = {}
# Anomaly flags computed from metric rows (Core.check_metric, periodic_checks). Each one records the lowest
# metric id among its inputs (flags.inputs_from, and on its "Anomaly flag:" event): it is published only while
# those rows would be (Core._inputs_public). One without that record (written by an older version) cannot be
# established as public and is withheld, with its line; such a line is told by its words.
METRIC_RULES = ("loss_spike", "nan", "stalled")
_METRIC_FLAG_RE = re.compile(r"^Anomaly flag: .*(?: in run '.*' is [-\w.]+ at step | jumped to .*, over 3x its rolling median "
                             r"| in run '.*' has not improved for \d+ steps)", re.S)
# Who may appear in public, as SQL over the stored owners (used for metric rows and, through the same
# sets, for every other record in Core.public_snapshot). A missing (deleted) owner hides the record.
_PUB_S = "SELECT id FROM sessions WHERE COALESCE(private,0)=0"
_PUB_T = ("SELECT id FROM tabs WHERE COALESCE(private,0)=0 AND (COALESCE(session_id,'')='' OR session_id IN (%s))"
          % _PUB_S)
_PUB_J = ("SELECT id FROM jobs WHERE COALESCE(private,0)=0 AND (COALESCE(session_id,'')='' OR session_id IN (%s)) "
          "AND (COALESCE(tab_id,'')='' OR tab_id IN (%s))" % (_PUB_S, _PUB_T))
PUBLIC_ROW = ("(COALESCE(m.private,0)=0 AND (COALESCE(m.session_id,'')='' OR m.session_id IN (%s)) "
              "AND (COALESCE(m.tab_id,'')='' OR m.tab_id IN (%s)) AND (COALESCE(m.job_id,'')='' OR m.job_id IN (%s)))"
              % (_PUB_S, _PUB_T, _PUB_J))


def _path_sub(m):
    """[path] for a path; the words after it go too when they complete a file name with a space in it,
    which is only possible while the path's last component has no extension of its own."""
    tail = m.group("tail") or ""
    last = re.split(r"[\\/]", m.group("path"))[-1]
    return "[path]" if not tail or "." not in last else "[path]" + tail


# Values under these keys (exact names, any case) are never published, whatever they look like.
SECRET_KEYS = {"token", "secret", "password", "passwd", "api_key", "apikey", "key", "auth", "bearer", "cookie", "session",
               # request headers and the usual names of OAuth and cloud credentials
               "authorization", "proxy-authorization", "set-cookie", "x-api-key", "x-auth-token", "api-key",
               "access_token", "refresh_token", "id_token", "auth_token", "client_secret", "private_key", "secret_key",
               "access_key", "credentials", "passphrase"}
_SECRET_ALT = "|".join(sorted((re.escape(k) for k in SECRET_KEYS), key=len, reverse=True))
# such a key with its value inside JSON text: "cookie": "…" (a string, also one cut off before its end) or "key": 123
_SECRET_JSON_RE = re.compile(r'(?i)(\\?"\s*(?:%s)\s*\\?"\s*:\s*)(?!\\?"\[secret\])(?:\\?"(?:[^"\\]|\\.)*(?:"|$)|[^\s,}\]"]+)'
                             % _SECRET_ALT)
# ...and inside the text Python makes of a dict (str({'cookie': 'x'}): single quotes), which is what a
# structured message became before it was redacted as an object (see text)
_SECRET_REPR_RE = re.compile(r"""(?i)('\s*(?:%s)\s*'\s*:\s*)(?!'\[secret\])(?:'(?:[^'\\]|\\.)*(?:'|$)|"(?:[^"\\]|\\.)*(?:"|$)|[^\s,}\]'"]+)"""
                             % _SECRET_ALT)
# ...and, in either spelling, when the value is itself an object or a list: all of it goes (_redact_nested)
_SECRET_NEST_RE = re.compile(r"""(?i)(\\?["']\s*(?:%s)\s*\\?["']\s*:\s*)(?=[\[{])""" % _SECRET_ALT)
# request headers quoted in a line of text: "Authorization: Basic …" (the scheme and what follows it), and a
# Cookie / Set-Cookie header to the end of its line (it holds several pairs)
_AUTH_HEADER_RE = re.compile(r"(?i)\b((?:proxy-)?authorization)[\"']?\s*[:=]\s*[\"']?(?:(?:basic|bearer|digest|token|negotiate|apikey)\s+)?"
                             r"(?!\[secret\])[^\s\"',;}\]]+")
_COOKIE_HEADER_RE = re.compile(r"(?i)\b((?:set-)?cookie)\s*:\s*(?!\s*\[secret\])[^\r\n\"'}]+")


def _url_param_secret(name, value):
    try:
        name, value = urllib.parse.unquote(name).strip().lower(), urllib.parse.unquote(value)
    except Exception:
        return True
    if name in _URL_SECRET_PARAMS or name.startswith(_URL_SECRET_PREFIXES):
        return True
    return bool(value) and bool(_OPAQUE_RE.fullmatch(value)) and _opaque(_OPAQUE_RE.fullmatch(value)) == "[secret]"


def _url_params(part, fragment=False):
    """The query (or fragment) of a link with every credential-bearing parameter's value replaced by
    [secret]; everything else exactly as it was (nothing is decoded or encoded again). A fragment that is
    no list of parameters (an anchor) is left alone."""
    if fragment and "=" not in part:
        return part
    out = []
    for piece in part.split("&"):
        if "=" in piece:
            name, value = piece.split("=", 1)
            out.append(name + "=[secret]" if value and _url_param_secret(name, value) else piece)
        else:
            out.append("[secret]" if piece and _url_param_secret("", piece) else piece)
    return "&".join(out)


def _url_sub(m):
    """One web address in public text: its host and path are kept; credentials in it are not (a user and
    password before the host, and the parameters that carry one, see _URL_SECRET_PARAMS)."""
    u = m.group(0)
    tail = re.search(r"[.,;:!?]+$", u)          # (the end of a sentence is not part of the address)
    end = u[tail.start():] if tail else ""
    u = u[:tail.start()] if tail else u
    u = _URL_USERINFO_RE.sub(r"\1[secret]@", u)
    frag = ""
    if "#" in u:
        u, frag = u.split("#", 1)
        frag = "#" + _url_params(frag, fragment=True)
    if "?" in u:
        base, query = u.split("?", 1)
        u = base + "?" + _url_params(query)
    return u + frag + end


def _opaque(m):
    """Conservative on purpose: only a piece that mixes upper case, lower case and digits, and that does
    not read like a name (six lower-case letters in a row: "ResNet50-ImageNet-finetuned…"). A random
    token of 32 characters has such a run about one time in ten, so some get through."""
    s = m.group(0)
    if any(c.isupper() for c in s) and any(c.islower() for c in s) and any(c.isdigit() for c in s) and not _WORDY_RE.search(s):
        return "[secret]"
    return s


def _ip4(m):
    try:
        ip = ipaddress.IPv4Address(m.group(0))
    except ValueError:
        return m.group(0)
    return "[ip]" if any(ip in n for n in _NETS4) else m.group(0)


def _ip6(m):
    try:
        ip = ipaddress.IPv6Address(m.group(0))
    except ValueError:
        return m.group(0)
    return "[ip]" if any(ip in n for n in _NETS6) else m.group(0)


def machine_names(refresh=False):
    """What identifies this Mac and its user in free text: user name -> [user]; host name, local host
    name and Computer Name -> [host]. Looked up again with refresh=True (for every public snapshot:
    the Mac can be renamed while the coordinator runs)."""
    if refresh or not _names:
        names = {"": ""}
        for u in (os.path.basename(HOME), _try(getpass.getuser)):
            # the account name also when it is short: it is only ever replaced as a whole word
            # (scrub_literals). A single letter is left alone: it would replace every "a" in a sentence.
            if u and len(u) >= 2:
                names[u.lower()] = "[user]"
        hosts = [socket.gethostname(), socket.gethostname().split(".")[0]]
        hosts += oslayer.host_names()
        for h in hosts:
            if h and len(h) > 2:
                names.setdefault(h.lower(), "[host]")
        _names.clear()
        _names.update(names)
    return {k: v for k, v in _names.items() if k}


def _try(fn):
    try:
        return fn()
    except Exception:
        return None


def now():
    return time.time()


def proc_started(pid):
    """When the process with this pid was created (unix time), or None if there is no such process."""
    try:
        return psutil.Process(int(pid)).create_time()
    except Exception:
        return None


def proc_state(pid, started):
    """Is the process recorded as (pid, creation time) still there? "alive", "dead" (no such pid, a
    zombie, or the pid now belongs to a process created at another time) or "unknown": the process
    could not be inspected (psutil.AccessDenied or any other error), which is NOT "dead". A record
    without a creation time (a row from before the column existed) is judged by the pid alone."""
    try:
        p = psutil.Process(int(pid))
        if p.status() == psutil.STATUS_ZOMBIE:      # exited, not reaped yet
            return "dead"
        if started is None:
            return "alive"
        return "alive" if abs(p.create_time() - started) <= PID_START_TOLERANCE_S else "dead"
    except psutil.NoSuchProcess:                    # includes psutil.ZombieProcess
        return "dead"
    except Exception:
        return "unknown"


def group_members(pgid):
    """Pids of the processes in process group `pgid` that still run (zombies don't count), or None
    if the process table cannot be read."""
    if oslayer.WINDOWS:
        return oslayer.win32.group_pids(pgid)
    try:
        pids = psutil.pids()
    except Exception:
        return None
    out = []
    for pid in pids:
        try:
            if oslayer.getpgid(pid) == pgid and proc_state(pid, None) != "dead":
                out.append(pid)
        except OSError:         # gone meanwhile, a zombie, or not ours to look at
            pass
    return out


def has_terminal(pid):
    """The process has a controlling terminal: started by hand in a shell that watches its jobs. Stopping
    it would hand the terminal back to that shell ("suspended"), so such a process is never stopped."""
    try:
        return oslayer.terminal(psutil.Process(int(pid))) is not None
    except Exception:
        return False


_libproc = None


def proc_backgrounded(pid):
    """Is the process at background priority already (taskpolicy -b, or put there by whoever else
    manages it)? True / False, or None when that cannot be told. (macOS: the task's base priority,
    4 for a backgrounded task, from proc_pidinfo. getpriority(PRIO_DARWIN_PROCESS) answers for the
    caller, not for the pid.) Linux: a normal user cannot undo a lower priority, so it is not used there."""
    global _libproc
    if oslayer.WINDOWS:
        return oslayer.win32.is_background(pid)
    if not oslayer.MACOS:
        return False
    try:
        if _libproc is None:
            _libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib", use_errno=True)
        buf = (ctypes.c_int32 * 24)()           # struct proc_taskinfo: 6 x uint64, then 12 x int32; pti_priority is the last
        if _libproc.proc_pidinfo(int(pid), 4, ctypes.c_uint64(0), ctypes.byref(buf), ctypes.sizeof(buf)) != ctypes.sizeof(buf):
            return None
        return buf[23] <= 4
    except Exception:
        return None


_RUSAGE_INFO_V4 = 4
_FOOTPRINT_AT = 9           # rusage_info_v4 as 64-bit words: uuid (2 words), user, system, idle/interrupt wakeups, pageins,
                            # wired, resident, then ri_phys_footprint


def proc_footprint(pid):
    """The process's private memory footprint in bytes (proc_pid_rusage, ri_phys_footprint: what Activity Monitor
    shows as Memory; shared and file-backed pages are not in it), or None when it cannot be read (no such process,
    not allowed). Unlike USS (task_for_pid), macOS lets a process read this for the user's other processes. Windows:
    its private working set. Linux: resident minus shared pages."""
    global _libproc
    if oslayer.WINDOWS:
        return oslayer.win32.footprint(pid)
    try:
        if not oslayer.MACOS:
            m = psutil.Process(int(pid)).memory_info()
            return max(0, m.rss - m.shared)
        if _libproc is None:
            _libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib", use_errno=True)
        buf = (ctypes.c_uint64 * 64)()          # (rusage_info_v4 is 37 words; room to spare)
        if _libproc.proc_pid_rusage(int(pid), _RUSAGE_INFO_V4, ctypes.byref(buf)) != 0:
            return None
        return int(buf[_FOOTPRINT_AT])
    except Exception:
        return None


def ps_lstart(pids):
    """{pid: its start time as `ps -o lstart=` prints it (UTC, C locale, single spaces)} for the pids
    that exist. The fan limit's watchdog (a shell) compares this text to tell a process from another
    one that got its pid later. Popen, not subprocess.run: one short call per watchdog."""
    pids = sorted({int(p) for p in pids if int(p) > 1})
    if not pids:
        return {}
    try:
        out = subprocess.Popen(["/bin/ps", "-o", "pid=,lstart=", "-p", ",".join(str(p) for p in pids)],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                               env={"TZ": "UTC", "LC_ALL": "C", "PATH": "/bin:/usr/bin"}).communicate(timeout=10)[0]
    except Exception:
        return {}
    got = {}
    for line in out.decode("utf-8", "replace").splitlines():
        w = line.split()
        if len(w) >= 2 and w[0].isdigit():
            got[int(w[0])] = " ".join(w[1:])
    return got


AGENT_HARNESS_NAMES = {"claude", "codex", "antigravity", "gemini", "claude-code"}
TIER3_EXCLUDE_BINS = {"git", "sqlite3", "npm", "pnpm", "yarn", "pip", "pip3", "uv", "brew", "ssh", "scp",
                      "zsh", "bash", "sh", "fish", "login", "tmux", "screen", "sudo", "launchctl", "taskpolicy", "systemctl",
                      "cmd", "powershell", "pwsh", "conhost", "openconsole", "windowsterminal", "wsl", "winget"}
TIER3_SERVER_HINTS = ("mcp", "lsp", "language-server", "typescript-language-server", "pyright", "clangd",
                      "rust-analyzer", "gopls", "solargraph", "eslint_d")
INTERACTIVE_SHELLS = {"zsh", "bash", "sh", "fish", "tcsh", "csh", "login"}


def job_descendants(pid):
    """Recursive descendant (pid, started) pairs for a job process, never including pid itself or the coordinator."""
    me, parent = os.getpid(), os.getppid()
    out = []
    try:
        kids = psutil.Process(int(pid)).children(recursive=True)
    except (psutil.Error, OSError, ValueError):
        return out
    for c in kids:
        if c.pid <= 1 or c.pid in (me, parent):
            continue
        st = proc_started(c.pid)
        if st is not None:
            out.append((c.pid, st))
    return out


def _is_interactive_tty_child(p):
    """True when `p` has a controlling terminal whose session leader is an interactive shell."""
    try:
        if oslayer.terminal(p) is None:
            return False
        sid = os.getsid(p.pid)
        leader = psutil.Process(sid).name().lstrip("-").lower()
        return leader in INTERACTIVE_SHELLS
    except (psutil.Error, OSError):
        return True     # when unsure on a TTY process, treat as interactive (never SIGSTOP)


def _is_mcp_or_lsp(p, root_pids):
    """Heuristic for stdio MCP/LSP servers spawned directly by an agent harness."""
    try:
        cmd = " ".join(p.cmdline() or []).lower()
        if any(h in cmd for h in TIER3_SERVER_HINTS):
            return True
        if p.ppid() in root_pids:
            name = oslayer.process_name(p)
            if name in ("node", "python", "python3", "uvx", "npx") and ("server" in cmd or "stdio" in cmd):
                return True
    except (psutil.Error, OSError):
        return True
    return False


def discover_agent_children(exclude_pids=(), exclude_pgids=()):
    """Discover non-harness child processes spawned by coding agent CLIs (Claude, Codex, Antigravity, Gemini).
    Excludes harness binaries, MCP/LSP servers, lock-sensitive tools, interactive TTY shells
    and the coordinator itself. Returns {pid: (psutil.Process, started)}."""
    me, parent, my_pg = os.getpid(), os.getppid(), oslayer.getpgrp()
    ex_pids = set(exclude_pids) | {me, parent, 0, 1}
    ex_pgids = set(exclude_pgids) | {my_pg}
    roots = []
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = oslayer.plain_name(p.info.get("name"))
            cmd = p.info.get("cmdline") or []
            base = oslayer.plain_name(os.path.basename(cmd[0])) if cmd else ""
            if name in AGENT_HARNESS_NAMES or base in AGENT_HARNESS_NAMES:
                roots.append(p)
        except (psutil.Error, OSError):
            continue
    root_pids = {r.pid for r in roots}
    found = {}
    for r in roots:
        try:
            kids = r.children(recursive=True)
        except (psutil.Error, OSError):
            continue
        for c in kids:
            if c.pid in ex_pids or c.pid in root_pids or c.pid in found:
                continue
            try:
                pg = oslayer.getpgid(c.pid)
                if pg in ex_pgids:
                    continue
                name = oslayer.process_name(c)
                cmd = c.cmdline() or []
                base = oslayer.plain_name(os.path.basename(cmd[0])) if cmd else name
                if name in AGENT_HARNESS_NAMES or base in AGENT_HARNESS_NAMES:
                    continue
                if name in TIER3_EXCLUDE_BINS or base in TIER3_EXCLUDE_BINS:
                    continue
                if _is_mcp_or_lsp(c, root_pids):
                    continue
                st = proc_started(c.pid)
                if st is not None:
                    found[c.pid] = (c, st)
            except (psutil.Error, OSError):
                continue
    return found


def lease_sized(l):
    """Does a lease row say what its job needs (cores, RAM, a GPU or VRAM)? The slot of 0 cores and 0 GB that a
    relaunch without a resource record is given (Core._relaunch_admit) does not."""
    return bool((l.get("cpu_cores") or 0) > 0 or (l.get("ram_gb") or 0) > 0 or l.get("gpu") or (l.get("vram_gb") or 0) > 0)


def new_id(prefix):
    return "%s_%s" % (prefix, secrets.token_hex(6))     # 48 random bits: ids never collide in practice


def src(v, default="claude"):
    return v if isinstance(v, str) and v in SOURCES else default


def text(v, limit=4000):
    """A text field is always stored and published as a string: an object or list sent by mistake
    becomes its JSON text instead of something the dashboard cannot render. Cut to `limit`."""
    if v is None:
        return ""
    if not isinstance(v, str):
        try:
            # (credential-like keys go before the object becomes text: afterwards nothing can tell that
            # "abc123" was the value of a "cookie")
            v = json.dumps(redact(v), default=str) if isinstance(v, (dict, list, tuple)) else str(v)
        except (TypeError, ValueError):
            v = str(redact(v))
    return v[:limit]


def scrub_text(v):
    """Remove common credential, address and path patterns from a line of text."""
    v = _WEBHOOK_RE.sub("[secret]", v)
    v = _URL_ANY_RE.sub(_url_sub, v)    # (before the rules below, which would take the rest of a link for a value)
    v = redact_json_text(v)
    v = redact_repr_text(v)
    v = _AUTH_HEADER_RE.sub(r"\1: [secret]", v)
    v = _COOKIE_HEADER_RE.sub(r"\1: [secret]", v)
    v = _QPATH_RE.sub(r"\1[path]\1", v)
    v = _WPATH_RE.sub(_path_sub, v)     # (before the next rule, which would take "/Users/…" out of "C:/Users/…")
    v = _APP_RE.sub(r"\1_.app", v)
    v = _PATH_RE.sub(_path_sub, v)
    v = _EMAIL_RE.sub("[email]", v)
    v = _IP4_RE.sub(_ip4, v)
    v = _IP6_RE.sub(_ip6, v)
    v = _BEARER_RE.sub(r"\1 [secret]", v)
    v = _JWT_RE.sub("[secret]", v)
    v = _PREFIX_RE.sub("[secret]", v)
    v = _KEYVAL_RE.sub(r"\1=[secret]", v)
    v = _KEYQUOTE_RE.sub(r"\1 [secret]", v)
    v = _HEX_RE.sub("[secret]", v)      # 32+ hex characters, also when they are all digits
    if len(v) >= 32:
        # opaque tokens, outside web addresses (a notebook link carries a long id that is no secret)
        parts = _URL_RE.split(v)
        v = "".join(p if i % 2 else _OPAQUE_RE.sub(_opaque, p) for i, p in enumerate(parts))
    return v


def job_explanation(value, label):
    """A human's explanation, kept separate from the title and launch command."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ApiError(400, "explanation must be plain text")
    why = " ".join(value[:4096].replace("\x00", " ").split())
    # API clients may bypass the CLI. Keep command lines and credential material
    # out of the human-readable purpose even in local history and search.
    if re.search(r"(?:&&|\|\||\$\(|\s--[\w-]+(?:[= ]|$))", why) or re.match(
            r"^(?:python[\d.]*|bash|sh|node|zsh|npm|npx|uv|cargo)\s+(?:-\w|\S+\.(?:py|sh|js)\b|run\s)", why, re.I):
        return None
    why = scrub_text(why)[:600]
    if not why or why.casefold() == " ".join((label or "").split()).casefold():
        return None
    return why


def redact(v):
    """A copy of a JSON-like value with every value under a credential-like key (SECRET_KEYS, at any
    depth) replaced by "[secret]"."""
    if isinstance(v, dict):
        return {k: ("[secret]" if isinstance(k, str) and k.strip().lower() in SECRET_KEYS else redact(x)) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [redact(x) for x in v]
    return v


def redact_json_text(v):
    """The same for a string that is, or contains, JSON text (values that were turned into text before
    they were redacted on write): "cookie": "abc" -> "cookie": "[secret]"."""
    if '"' not in v:
        return v
    s = v.strip()
    if s[:1] in "{[" and s[-1:] in "}]":
        try:
            parsed = json.loads(s)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            clean = redact(parsed)
            if clean != parsed:
                v = json.dumps(clean, default=str)
    return _SECRET_JSON_RE.sub(lambda m: m.group(1) + '"[secret]"', v)


def _close(s, i):
    """Where the object or list that opens at s[i] ends (the index after its closing bracket), quoted
    strings skipped. Text that is cut off before that ends where the text does."""
    depth, quote, n = 0, None, len(s)
    while i < n:
        ch = s[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
            if depth <= 0:
                return i + 1
        i += 1
    return n


def _redact_nested(v):
    """A credential-like key whose value is an object or a list, in JSON text or in Python's repr of a
    dict: the whole value is replaced."""
    out, pos = [], 0
    for m in _SECRET_NEST_RE.finditer(v):
        if m.start() < pos:
            continue
        out.append(v[pos:m.end()])
        out.append("'[secret]'" if "'" in m.group(1) else '"[secret]"')
        pos = _close(v, m.end())
    if not out:
        return v
    out.append(v[pos:])
    return "".join(out)


def redact_repr_text(v):
    """The same for text that is, or contains, Python's repr of a dict or list ({'cookie': 'abc'}): what
    str() made of a structured value before such values were redacted as objects (events, decisions,
    versions and names written by an older version)."""
    if ":" not in v or ("'" not in v and '"' not in v):
        return v
    v = _redact_nested(v)
    return _SECRET_REPR_RE.sub(lambda m: m.group(1) + "'[secret]'", v) if "'" in v else v


def scalar(v, limit=1000):
    """A displayed value (table cell, stat value, health 'now'): numbers, booleans and null stay
    what they are, everything else becomes text."""
    return v if v is None or isinstance(v, (bool, int, float)) else text(v, limit)


def as_list(v, what):
    if v is None:
        return []
    if not isinstance(v, list):
        raise ApiError(400, "%s must be a list" % what)
    return v


def clean_idea(b):
    return {"idea": text(b.get("idea")), "why": text(b.get("why")), "success": text(b.get("success")),
            "source": src(b.get("source")), "private": bool(b.get("private"))}


def clean_plan_item(s):
    st = s.get("state") if s.get("state") in ("done", "running", "next", "skipped") else "next"
    return {"step": text(s.get("step"), 1000), "state": st, "note": text(s.get("note"), 2000),
            "source": src(s.get("source")), "private": bool(s.get("private"))}


def clean_health_item(r, checked_at=None):
    v = r.get("verdict") if r.get("verdict") in ("normal", "watch", "unusual", "not_comparable") else "watch"
    return {"metric": text(r.get("metric"), 300), "now": scalar(r.get("now")), "expected": scalar(r.get("expected")),
            "verdict": v, "why": text(r.get("why"), 2000), "checked_at": fnum(r.get("checked_at"), checked_at),
            "source": src(r.get("source")), "private": bool(r.get("private"))}


BASELINE_TEXT = ("metric", "source_url", "title", "authors", "setup", "note", "run")


def clean_baseline(d):
    """Baseline data: text fields as strings, value/year as scalars, comparable as a boolean."""
    out = {}
    for k, v in d.items():
        if k in BASELINE_TEXT:
            out[k] = text(v, 2000)
        elif k == "comparable":
            out[k] = v if v is None else bool(v)
        else:
            out[k] = scalar(v)
    return out


def clean_spec(kind, spec):
    """A panel spec with every label and text as a string and every cell a scalar, so that one bad
    record cannot break the page that renders it. Unknown fields are kept (scrubbed when published)."""
    if not isinstance(spec, dict):
        return {}
    out = dict(spec)
    for k in ("x_label", "y_label", "label", "sub", "metric", "text", "title", "unit"):
        if k in out:
            out[k] = text(out[k], 20000 if k == "text" else 300)
    if "value" in out:
        out["value"] = scalar(out["value"])
    if "columns" in out:
        out["columns"] = [text(c, 300) for c in out["columns"]] if isinstance(out["columns"], list) else []
    if "rows" in out and kind == "table":
        rows = out["rows"] if isinstance(out["rows"], list) else []
        out["rows"] = [[scalar(c) for c in r] if isinstance(r, list) else [] for r in rows]

    def items(key, texts, scalars=("value",)):
        rows = []
        for r in out[key] if isinstance(out.get(key), list) else []:
            if not isinstance(r, dict):     # the dashboard skips these too
                continue
            r = dict(r)
            for f in texts:
                if f in r:
                    r[f] = text(r[f], 2000)
            for f in scalars:
                if f in r:
                    r[f] = scalar(r[f])
            rows.append(r)
        out[key] = rows
    if kind == "bar" or "bars" in out:
        items("bars", ("label",))
    if kind == "comparison":
        items("rows", ("label", "note", "source_url"))
    if kind == "line" or "series" in out:
        items("series", ("name", "run", "metric"), ())
        for r in out["series"]:
            if "points" in r and not isinstance(r["points"], list):
                r["points"] = []
    return out




# What a published panel may contain, per kind: the fields in API.md and nothing else.
PUBLIC_SPEC = {"line": ("x_label", "y_label"), "bar": ("y_label",), "table": ("columns", "rows"),
               "stat": ("value", "label", "sub"), "text": ("text",), "comparison": ("metric", "higher_is_better")}
PUBLIC_ITEMS = {"line": ("series", ("name", "source", "run", "metric", "points")),
                "bar": ("bars", ("label", "value", "source")),
                "comparison": ("rows", ("label", "value", "source", "source_url", "note"))}


def public_spec(kind, spec):
    """The part of a panel spec that is published: the documented fields of its kind, and of each
    series, bar or row the documented fields too. Anything else that was posted with it (clean_spec
    keeps unknown fields for the local dashboard) stays on the Mac, and so does a series, bar or row
    marked private. An unknown kind has no documented fields: nothing of its spec is published."""
    spec = clean_spec(kind, spec)
    out = {k: spec[k] for k in PUBLIC_SPEC.get(kind, ()) if k in spec}
    if "higher_is_better" in out:
        out["higher_is_better"] = None if out["higher_is_better"] is None else bool(out["higher_is_better"])
    if kind in PUBLIC_ITEMS:
        key, fields = PUBLIC_ITEMS[kind]
        items = []
        for r in spec.get(key) if isinstance(spec.get(key), list) else []:
            if not isinstance(r, dict) or r.get("private"):
                continue
            it = {}
            for f in fields:
                if f not in r:
                    continue
                if f == "points":
                    it[f] = [[scalar(p[0]), scalar(p[1])] for p in r[f]
                             if isinstance(p, (list, tuple)) and len(p) >= 2] if isinstance(r[f], list) else []
                else:
                    it[f] = scalar(r[f]) if f == "value" else text(r[f], 2000)
            items.append(it)
        out[key] = items
    return out


def fnum(v, default=None):
    try:
        if v is None or isinstance(v, bool):
            return default if v is None else float(v)
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


class _Local(str):
    """An admission reason that quotes the fan limit or one of the user's caps: never published."""


class ApiError(Exception):
    def __init__(self, status, msg):
        Exception.__init__(self, msg)
        self.status = status
        self.msg = msg


class Core:
    def __init__(self, db):
        self.db = db
        # A fresh coordinator may reattach to its own workers. A copied database
        # used for tests or recovery never inherits authority over the originals.
        stat = os.stat(db.path)
        self._process_db = "%d-%d" % (stat.st_dev, stat.st_ino)
        self.started_at = now()
        self.dirty = True              # state changed -> SSE broadcast
        self.relay_dirty = set()       # cloud job ids whose control doc must be pushed
        self.relay_command = False     # one of them carries a new command: pushed without waiting (app.loop_relay)
        self.mac_awake = True
        self._asleep_mono = oslayer.awake_clock()    # when mac_awake last became false (see check_awake)
        self.last_wake_at = db.kv_get("last_wake_at", 0) or 0
        self.mac = sysmon.sample()
        self.mac_history = ()         # bounded, in-memory samples for the local dashboard
        self.guard = {"mode": "growth", "status": "ok", "reason": "", "swap_baseline_mb": None,
                      "headroom_gb": 8, "free_gb": None, "last_action": "", "last_action_at": None}
        self._target = None            # the job the current trip waits for (see _guard_target)
        self._guard_asked = set()      # jobs already asked to stop during the current trip
        # The guard's stop requests, one record per job (see _stop_open): job id -> {gen, asked_at,
        # stage: asked|term|kill|coop, at, kind: group|pid|None, pid, started, prev}
        self._stops = {}
        # Only a dead child just observed by check_jobs can have its inferred
        # failure corrected by a late wrapper exit. User holds always win.
        self._wrapper_exits = {}
        # In-memory signal authority is rebuilt on startup only after verifying
        # the saved process identity against the OS (_adopt_running_jobs).
        self.groups = {}
        self._self_pids = {}
        self._owed = True              # look for kept Resumes (jobs.resume_owed) once the guard is not tripped
        self._relaunch_why = {}        # job id -> why its relaunch is waiting (one event per reason)
        self._relaunching = False      # relaunch_tick is running (it calls schedule, which calls it)
        self._housekept_at = 0         # last housekeeping run (at most one per HOUSEKEEPING_EVERY_S)
        self._guard_bad = 0            # consecutive samples that call for a trip
        self._guard_good = 0           # consecutive samples with enough RAM margin to end a RAM trip
        self._guard_ram = False        # the current trip was (also) about free RAM
        self.guard_trip_samples = 2    # trip only after this many bad samples in a row
        self.guard_clear_samples = 3   # a RAM trip ends after this many samples with...
        self.guard_clear_margin_gb = 1.0   # ...free RAM >= headroom + this margin
        self.pending_kaggle = set()    # Kaggle jobs waiting for `kaggle kernels push` (see app.kaggle_dispatch)
        self._rss = {}                 # job id -> (when, GB): memory of its processes, measured at most every 5 s
        # Relay drains (check_silent). _drains_ok: complete passes in a row that worked, since the last wake.
        # _drain_seen: per cloud job, when the last two of those passes that covered the job ended: a job is
        # silent only if both came after its last report and the newer one is recent.
        self._drain_seen = {}
        self._drains_ok = 0
        self.rdb = db.reader()         # read-only connection for build_state / public_snapshot (worker thread)
        self._metric_cache = {}        # (run, name) -> series; kept up to date incrementally (local state only)
        self._metric_seen = 0          # highest metrics.id already folded into the cache
        self._metric_lock = threading.Lock()
        self._lit = None               # (regex, {lowercased literal: replacement}) for scrub()
        self.secrets = set()           # more strings that never leave the Mac as they are (see scrub_literals)
        self._flag_last = {}
        self.publish = db.kv_get("publish_status", None) or {
            "last_at": None, "last_ok": None, "last_error": "", "last_hash": ""}
        self.hostname = socket.gethostname()
        self._settings = None
        for k in REMOVED_SETTINGS:      # a value saved by an older version must not linger (nothing reads it any more)
            old = db.one("SELECT value FROM settings WHERE key=?", (k,))
            if old is not None:
                db.x("DELETE FROM settings WHERE key=?", (k,))
                LOG.info("removed the stored setting %s (%s)", k, REMOVED_SETTINGS[k])
        # Events with a lower id were written before events carried a job id (set once, from the data:
        # the first event that has one, or everything there is when none has). See public_snapshot.
        if db.kv_get("legacy_events_before", None) is None:
            first = db.one("SELECT MIN(id) AS a, (SELECT MAX(id) FROM events) AS z FROM events WHERE job_id IS NOT NULL")
            db.kv_set("legacy_events_before", first["a"] if first["a"] is not None else (first["z"] or 0) + 1)
        self.legacy_events_before = db.kv_get("legacy_events_before", 0) or 0
        # The same line as a time, for records without such an id (panels, baselines, flags): when the
        # first record that names its owner was written. Set once, from the data: the first event with a
        # job id (or the first one after the line above), the first baseline or panel with a session;
        # if there is none of these yet, everything there is now is older.
        if db.kv_get("legacy_rows_before", None) is None:
            first = [db.one("SELECT MIN(created_at) AS t FROM events WHERE id >= ?", (self.legacy_events_before,))["t"],
                     db.one("SELECT MIN(created_at) AS t FROM baselines WHERE COALESCE(session_id,'') != ''")["t"],
                     db.one("SELECT MIN(updated_at) AS t FROM panels WHERE COALESCE(session_id,'') != ''")["t"]]
            db.kv_set("legacy_rows_before", min([t for t in first if t] or [now()]))
        self.legacy_rows_before = db.kv_get("legacy_rows_before", 0) or 0
        # Metric rows with a lower id were written while (in old versions) a batch could lose its owner and its
        # "private" on the way in: one that names no owner at all is withheld while anything is private.
        # Events with a lower id may quote a capacity report or reservation that was private (a relaunch
        # waiting for its lease). Both lines are drawn once, at what is there when this version first starts.
        for key, table in (("legacy_metrics_before", "metrics"), ("quoted_events_before", "events")):
            if db.kv_get(key, None) is None:
                db.kv_set(key, (db.one("SELECT MAX(id) AS m FROM %s" % table)["m"] or 0) + 1)
        self.legacy_metrics_before = int(db.kv_get("legacy_metrics_before", 0) or 0)
        self.quoted_events_before = int(db.kv_get("quoted_events_before", 0) or 0)
        # The visibility boundary: health, plan, facts, recaps and metrics from before it were written
        # by a version that could drop the "private" of the envelope they came in, also under a public owner.
        # Nothing in the rows says which ones were meant to be private, so all of them are withheld from the
        # public snapshot until the user says otherwise (settings: publish_unmarked). Drawn once, when
        # this version first starts: a time for what a tab holds, an id for recaps and metric rows.
        if not isinstance(db.kv_get("visibility_boundary", None), dict):
            db.kv_set("visibility_boundary", {
                "at": now(), "metrics": (db.one("SELECT MAX(id) AS m FROM metrics")["m"] or 0) + 1,
                "recaps": (db.one("SELECT MAX(id) AS m FROM recaps")["m"] or 0) + 1})
        vb = db.kv_get("visibility_boundary", None) or {}
        self.boundary = {"at": fnum(vb.get("at"), 0) or 0, "metrics": int(fnum(vb.get("metrics"), 0) or 0),
                         "recaps": int(fnum(vb.get("recaps"), 0) or 0)}
        self.children = {}             # pid -> Popen for Mac jobs this coordinator relaunched
        self._doc_step = {}            # cloud job id -> (step, when) its control doc was last refreshed for its step
        # the fan limit (heat_tick). All of it lives in memory, and none of it is ever published.
        # the last reading of the fan monitor: {at, fans: [{rpm, min, max}], thermal, ok}. ok False: the monitor
        # said that it could not read the fans (or sent none from a Mac known to have some): no reading.
        self.fans = None
        # the fans' own minimum speed (the highest of their minimums), from the readings; kept in kv, so that a
        # custom limit can be checked against it before the first reading after a start. None: not known.
        self.fan_min = fnum(db.kv_get("fan_min_rpm", None))
        self.heat = {"limit_rpm": self.fan_limit_rpm(), "status": "ok", "level": 0, "since": None, "action": ""}
        # above/below: since when every reading has been over the limit / under the limit minus the margin;
        # paused: jobs paused for heat exist (None: not looked yet, they are found in the database)
        # atlimit: since when every reading has been at or under the limit; nodata: since when there has been
        # no usable reading; suspended: the limit was given up on for that (said once per outage)
        self._heat = {"above": None, "below": None, "atlimit": None, "stepped": 0, "level5": None, "paused_at": 0,
                      "resumed": 0, "nodata": None, "suspended": False, "paused": None}
        # jobs being slowed: job id -> {kind, pid, started (what may be signalled, see _authority), bg:
        # [(pid, start time)] moved to background priority, duty: stopped and continued in slices,
        # stopped: was ever in a slice plan, tty: has a terminal (never stopped), nobg: taskpolicy failed}
        # was_bg: [(pid, start time)] that were at background priority before us (never undone by us)
        self._throttled = {}
        self.throttle_plan = None      # alternating duty, tuple of targets for each distinct duty, or None
        # The plan, and every SIGSTOP and SIGCONT, under one lock: the slicing thread looks at the plan again
        # under it right before each SIGSTOP, so a job that was released is never stopped again.
        self._throttle_lock = threading.RLock()
        # (kind, pid) -> start time: what this coordinator has stopped and not continued yet. Only these get SIGCONT,
        # and an entry stays until its SIGCONT has gone out or the process has verifiably exited (a failed SIGCONT
        # is tried again with every tick, see _continue_leftovers). The watchdog is told of every entry (_wd_note).
        self._stopped_now = {}
        self.heat_live = False         # the real coordinator (app.py sets it): keep a watchdog for what is slowed
        self._wd = self._wd_sig = None
        self._lease_local = {}         # queued or refused lease id -> its reason quotes a local setting (never public)
        # Direct CPU-% cap controller (cpu_cap_tick). Local state only; never published.
        self.cpu_cap = {"limit_pct": int(self.settings().get("cpu_cap_pct") or 0), "active": False, "duty": 1.0,
                        "total_pct": 0.0, "controlled_pct": 0.0, "uncontrolled_pct": 0.0, "unreachable": False,
                        "action": "", "tier3_bg": 0, "tier3_sliced": 0}
        self._cpu_cap = {"last_over": 0.0, "last_up": 0.0}
        self.gpu_cap = {"limit_pct": int(self.settings().get("gpu_cap_pct") or 0), "active": False,
                        "duty": 1.0, "total_pct": None, "average_pct": None, "unreachable": False,
                        "jobs": 0, "slowed_jobs": 0, "action": ""}
        self._gpu_jobs = set()
        self._gpu_samples = []
        self._gpu_adjusted = None
        # Frozen jobs (Pause on non-mlp coordinator-owned jobs, or 90 s fallback on stuck mlp.py pausing):
        # jid -> {"kind", "pid", "started", "extra": [(pid, started)], "at": ts}
        self._frozen = {}
        # Tier 3 agent children: (pid, started) -> {"was_bg": bool, "bg": bool, "duty": bool, "hot_since": ts|None}
        self._tier3 = {}
        self._tier3_procs = {}         # pid -> psutil.Process (cached for cpu_percent deltas)
        self._tier3_seen = {}          # pid -> last ts it exceeded TIER3_BG_CPU_PCT
        self._proc_cpu = {}            # pid -> psutil.Process (cached for Tier 1 cpu_percent deltas)
        self._desc_scan_at = 0.0
        self._adopt_running_jobs()

    @property
    def drains_ok(self):
        return self._drains_ok

    @drains_ok.setter
    def drains_ok(self, n):
        self._drains_ok = n
        if not n:                       # the count starts again: so does the evidence for every job
            self._drain_seen.clear()

    @property
    def _guard_target(self):
        """(job id, when it was asked) for the job the current trip waits for, or None."""
        r = self._stops.get(self._target)
        return (self._target, r["asked_at"]) if r else None

    @_guard_target.setter
    def _guard_target(self, v):
        self._target = v[0] if v else None
        if v and v[0] in self._stops:
            self._stops[v[0]]["asked_at"] = v[1]

    # ------------------------------------------------------------------ helpers
    def changed(self):
        self.dirty = True

    def settings(self):
        if self._settings is None:
            s = dict(DEFAULT_SETTINGS)
            s["backends"] = dict(DEFAULT_SETTINGS["backends"])
            for r in self.db.q("SELECT key, value FROM settings"):
                if r["key"] == "backends" and isinstance(r["value"], dict):
                    s["backends"].update(r["value"])
                elif r["key"] in DEFAULT_SETTINGS:
                    s[r["key"]] = r["value"]
            self._settings = s
        return self._settings

    def update_settings(self, patch):
        """All or nothing: the whole patch is validated first, then written in one transaction, and
        only then does the cache change (a rejected patch used to leave its first fields committed)."""
        if not isinstance(patch, dict):
            raise ApiError(400, "settings must be an object")
        cur = self.settings()
        new = {}
        for k in patch:
            if k in REMOVED_SETTINGS:
                raise ApiError(400, "%s: %s" % (k, REMOVED_SETTINGS[k]))
        for k, v in patch.items():
            if k not in DEFAULT_SETTINGS:
                continue
            if k == "backends":
                if not isinstance(v, dict):
                    continue
                v = dict(cur["backends"], **{b: bool(x) for b, x in v.items()
                                              if b in ("mac", "colab", "kaggle")})
            elif k == "guard_mode" and v not in ("growth", "strict"):
                raise ApiError(400, "guard_mode must be growth or strict")
            elif k in ("pause_cloud_on_sleep", "throttle_agent_children", "throttle_agent_duty"):
                v = bool(v)
            elif k == "publish_unmarked":
                if not isinstance(v, bool):     # (never guessed from "false" or 0: it decides what is published)
                    raise ApiError(400, "publish_unmarked must be true or false")
            elif k == "fan_limit":
                if v != "full" and not oslayer.FANS and isinstance(v, str):
                    raise ApiError(400, "the fan limit needs a Mac: fan speeds are not readable on this %s; use cpu_cap_pct" % PC)
                if not isinstance(v, str) or (v not in FAN_PRESETS and v != "custom"):
                    raise ApiError(400, "fan_limit must be quiet, balanced, full or custom")
            elif k in INT_SETTINGS:
                lo, hi = INT_SETTINGS[k]
                f = None if isinstance(v, bool) else fnum(v)
                if f is None or f != int(f) or f < lo or (hi is not None and f > hi):
                    raise ApiError(400, "%s must be a whole number %s" % (
                        k, "from %d to %d" % (lo, hi) if hi is not None else "of %d or more" % lo))
                if k in ("cpu_cap_pct", "gpu_cap_pct") and 0 < int(f) < 10:
                    raise ApiError(400, "%s must be 0 (off) or a whole number from 10 to 95" % k)
                v = int(f)
            elif k == "public_site_url":
                v = str(v or "").strip().rstrip("/")
                # the publish token is sent to this address: https only, so it never travels in clear
                if v and not re.match(r"https://[^\s/?#@]+(?:/[^\s?#]*)?$", v, re.I):
                    raise ApiError(400, "public_site_url must be an https:// address (or empty)")
            elif isinstance(DEFAULT_SETTINGS[k], (int, float)) and not isinstance(DEFAULT_SETTINGS[k], bool):
                v = fnum(v)
                if v is None or v < 0:
                    raise ApiError(400, "%s must be a non-negative number" % k)
            new[k] = v
        if not new:
            return cur
        s = dict(cur, **new)
        rpm = s.get("fan_max_rpm")
        if s["fan_limit"] == "custom" and not (isinstance(rpm, (int, float)) and not isinstance(rpm, bool)
                                               and INT_SETTINGS["fan_max_rpm"][0] <= rpm <= INT_SETTINGS["fan_max_rpm"][1]):
            raise ApiError(400, "fan_limit custom needs fan_max_rpm, a whole number from %d to %d" % INT_SETTINGS["fan_max_rpm"])
        if s["fan_limit"] == "custom" and self.fan_min and ("fan_limit" in new or "fan_max_rpm" in new) and \
                rpm < self.fan_min + HEAT_LIMIT_OVER_MIN_RPM:
            # (the fans never spin slower than their minimum: under a limit this close to it they would count as
            # "over" or "not quiet yet" for good, and jobs would stay slowed or paused)
            raise ApiError(400, oslayer.words("fan_max_rpm %d is too low: this Mac's fans never spin slower than %d RPM, and a limit "
                                "under %d RPM (their minimum + %d) could never be met, so jobs would stay slowed or "
                                "paused. Choose %d or more") % (rpm, self.fan_min, self.fan_min + HEAT_LIMIT_OVER_MIN_RPM,
                                                              HEAT_LIMIT_OVER_MIN_RPM, self.fan_min + HEAT_LIMIT_OVER_MIN_RPM))
        self.db.tx([("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, self.db._enc("value", v)))
                    for k, v in new.items()])
        self._settings = s
        if "pause_cloud_on_sleep" in new or "keep_warm_minutes" in new:
            for j in self.active_jobs(cloud=True):
                self.relay_dirty.add(j["id"])
                self.relay_command = True
        # (the fan limit and the caps are local matters: their line never reaches the public site)
        for private, keys in ((False, sorted(set(new) - LOCAL_SETTINGS)), (True, sorted(set(new) & LOCAL_SETTINGS))):
            if keys:
                self.event("Settings changed: %s" % ", ".join(keys), source="user", private=private)
        if set(new) & LOCAL_SETTINGS:
            self.heat["limit_rpm"] = self.fan_limit_rpm()
            self.cpu_cap["limit_pct"] = int(s.get("cpu_cap_pct") or 0)
            if self.gpu_cap["limit_pct"] != s["gpu_cap_pct"]:
                self.gpu_cap["limit_pct"] = s["gpu_cap_pct"]
                self._reset_gpu_cap()
            self.schedule()             # a cap that went up lets a queued lease in; one that went down refuses what can never fit
        self.changed()
        return s

    def _private_owner(self, session_id=None, tab_id=None, job_id=None):
        """True if a record belongs to a private session, tab or job: it must stay off the public site
        even though the record itself was not flagged private."""
        sids, tids = {session_id}, {tab_id}
        if job_id:      # a job is also private through its tab or session (a report may carry only job_id)
            j = self.db.one("SELECT session_id, tab_id, private FROM jobs WHERE id=?", (job_id,))
            if j and j["private"]:
                return True
            if j:
                sids.add(j["session_id"])
                tids.add(j["tab_id"])
        for tid in tids:
            t = self.db.one("SELECT session_id, private FROM tabs WHERE id=?", (tid,)) if tid else None
            if t and t["private"]:
                return True
            if t:
                sids.add(t["session_id"])
        return any(self.db.one("SELECT 1 AS x FROM sessions WHERE id=? AND private=1", (s,)) for s in sids if s)

    def event(self, msg, level="info", source="claude", session_id=None, tab_id=None, private=False, job_id=None,
              inputs_from=None):
        """job_id: the job this event is about, so the event stays private with it (the snapshot checks
        the stored owners again when it is built). inputs_from: the line quotes numbers computed from
        metric rows, the lowest id among them (see METRIC_RULES)."""
        private = bool(private) or self._private_owner(session_id, tab_id, job_id)
        self.db.insert("events", {"session_id": session_id, "tab_id": tab_id, "job_id": job_id, "msg": text(msg, 2000),
                                  "level": level if level in ("info", "warn", "error") else "info",
                                  "source": src(source), "private": private, "created_at": now(),
                                  "inputs_from": inputs_from})
        self.changed()

    def outbox(self, session_id, kind, payload):
        """-> the id of the outbox row, or None when there is no session to tell."""
        if not session_id:
            return None
        return self.db.insert("outbox", {"session_id": session_id, "kind": kind, "payload": payload,
                                         "created_at": now()})

    def session(self, sid, must=True):
        s = self.db.one("SELECT * FROM sessions WHERE id=?", (sid,))
        if s is None and must:
            raise ApiError(404, "unknown session %s" % sid)
        return s

    def tab(self, tid, must=True):
        t = self.db.one("SELECT * FROM tabs WHERE id=?", (tid,))
        if t is None and must:
            raise ApiError(404, "unknown tab %s" % tid)
        return t

    def job(self, jid, must=True):
        j = self.db.one("SELECT * FROM jobs WHERE id=?", (jid,))
        if j is None and must:
            raise ApiError(404, "unknown job %s" % jid)
        return j

    def active_jobs(self, cloud=None, backend=None, include_archived=False):
        """Jobs that are not finished. An archived orphan (lifecycle.py) is not active: it is left out of
        everything that acts on jobs unless include_archived is set."""
        rows = self.db.q("SELECT * FROM jobs WHERE state != 'finished'%s ORDER BY created_at"
                         % ("" if include_archived else " AND archived_at IS NULL"))
        if cloud is True:
            rows = [r for r in rows if r["backend"] in ("colab", "kaggle")]
        elif cloud is False:
            rows = [r for r in rows if r["backend"] == "mac"]
        if backend:
            rows = [r for r in rows if r["backend"] == backend]
        return rows

    # ------------------------------------------------------------------ sessions
    def register_session(self, b):
        sid = new_id("s")
        pr = int(fnum(b.get("priority"), 2))
        self.db.insert("sessions", {
            "id": sid, "name": text(b.get("name") or "Claude session", 200),
            "task": text(b.get("task"), 1000), "priority": min(3, max(1, pr)),
            "cwd": b.get("cwd"), "status": "active", "created_at": now(), "last_heartbeat": now(),
            "source": src(b.get("source")), "private": bool(b.get("private"))})
        self.event("Session '%s' joined: %s" % (text(b.get("name") or sid, 200), text(b.get("task"), 1000)), session_id=sid)
        return {"session_id": sid}

    def heartbeat(self, sid, b):
        s = self.session(sid)
        fields = {"last_heartbeat": now()}
        if s["status"] != "active":
            fields["status"] = "active"
            fields["ended_at"] = None
            if s["status"] == "stale":
                self.event("Session '%s' is back" % s["name"], session_id=sid)
        if isinstance(b, dict) and b.get("holding") is not None:
            fields["holding"] = text(b["holding"], 300)
        # the heartbeat itself is recorded first: nothing in the optional payload below may cost the
        # session its leases
        self.db.update("sessions", "id", sid, fields)
        if isinstance(b, dict):
            caps = b.get("capacity")
            if isinstance(caps, dict):
                caps = [caps]
            for c in caps if isinstance(caps, list) else []:
                try:
                    if not isinstance(c, dict):
                        raise ApiError(400, "capacity entry must be an object")
                    self.set_capacity(dict(c, session_id=sid))
                except Exception as e:  # noqa
                    # field names only, never the values: a malformed entry can hold anything, also a credential
                    LOG.warning("heartbeat of %s: capacity entry skipped (%s); fields: %s", sid,
                                e.msg if isinstance(e, ApiError) else type(e).__name__,
                                sorted(str(k)[:40] for k in c)[:20] if isinstance(c, dict) else "none (a %s)" % type(c).__name__)
        keepalive = bool(isinstance(b, dict) and b.get("keepalive"))
        out = {"ok": True, "server_time": now(), "commands": [], "notes": [], "job_changes": [],
               "flags": [], "lease_changes": [], "settings": self.public_settings_for_sessions(),
               # so a session sees a trip (and its end) without reading the whole state
               "guard": {"status": self.guard["status"], "reason": self.guard["reason"]},
               "heat": {"status": self.heat["status"], "level": self.heat["level"]},
               "cpu_cap": {"limit_pct": self.cpu_cap["limit_pct"], "active": self.cpu_cap["active"],
                           "duty": round(self.cpu_cap["duty"], 2)},
               "gpu_cap": {"limit_pct": self.gpu_cap["limit_pct"], "active": self.gpu_cap["active"],
                           "duty": round(self.gpu_cap["duty"], 2)}}
        rows = self.db.q("SELECT * FROM outbox WHERE session_id=? AND delivered_at IS NULL ORDER BY id", (sid,))
        key = {"command": "commands", "note": "notes", "job_change": "job_changes", "flag": "flags",
               "lease_change": "lease_changes"}
        if keepalive:
            # Background loops (such as that of `mlp run`) keep the session alive without consuming
            # user notes or commands meant for the agent chat.
            unread_notes, unread_cmds = 0, 0
            for r in rows:
                if r["kind"] == "note":
                    unread_notes += 1
                elif r["kind"] == "command" and not self._superseded(r["payload"]):
                    unread_cmds += 1
                elif r["kind"] in ("job_change", "lease_change"):
                    out[key[r["kind"]]].append(r["payload"])
            out["unread_notes"] = unread_notes
            out["unread_commands"] = unread_cmds
        else:
            # A reminder is advisory, never a control command or a note from the user.
            # Helpers that merely keep a session alive must not consume it.
            missing = self.db.q("SELECT id AS job_id, label FROM jobs WHERE session_id=? "
                                "AND archived_at IS NULL AND state IN ('running','resuming') "
                                "AND COALESCE(explanation,'')='' ORDER BY created_at DESC LIMIT 10", (sid,))
            if missing:
                out["explanation_requests"] = missing
            for r in rows:
                if r["kind"] == "command" and self._superseded(r["payload"]):
                    continue        # (marked delivered below, like the rest: it is never sent)
                out[key.get(r["kind"], "commands")].append(r["payload"])
            if rows:
                self.db.x("UPDATE outbox SET delivered_at=? WHERE session_id=? AND delivered_at IS NULL AND id<=?",
                          (now(), sid, rows[-1]["id"]))
        self.changed()
        return out

    def inbox(self, sid, peek=True):
        """Read undelivered outbox messages for session `sid`. peek=True leaves them unread."""
        self.session(sid)
        out = {"ok": True, "session_id": sid, "peek": bool(peek), "commands": [], "notes": [],
               "job_changes": [], "flags": [], "lease_changes": []}
        rows = self.db.q("SELECT * FROM outbox WHERE session_id=? AND delivered_at IS NULL ORDER BY id", (sid,))
        key = {"command": "commands", "note": "notes", "job_change": "job_changes", "flag": "flags",
               "lease_change": "lease_changes"}
        for r in rows:
            if r["kind"] == "command" and self._superseded(r["payload"]):
                continue
            out[key.get(r["kind"], "commands")].append(r["payload"])
        if not peek and rows:
            self.db.x("UPDATE outbox SET delivered_at=? WHERE session_id=? AND delivered_at IS NULL AND id<=?",
                      (now(), sid, rows[-1]["id"]))
            self.changed()
        return out

    def _superseded(self, c):
        """A `relaunch` or `stop_job` command that waited in the outbox while things moved on is not
        delivered: the job was paused, cancelled or resumed again since (a newer launch has its own
        command), or it is no longer asked to stop (Resume, the trip ended, it stopped by itself)."""
        if not isinstance(c, dict) or c.get("kind") not in ("relaunch", "stop_job") or not c.get("job_id"):
            return False
        j = self.job(c["job_id"], must=False)
        if j is None or j["state"] == "finished" or j.get("archived_at"):
            return True         # (an archived job is started by nothing: see lifecycle.py)
        if c["kind"] == "relaunch":
            if j["state"] != "needs_relaunch" or j["desired"] != "running":
                return True
            return c.get("launch_gen") is not None and int(c["launch_gen"]) < int(j.get("launch_gen") or 0)
        if c.get("reason") == "heat":       # asked to pause for the fan limit (no save-and-exit, no generation)
            return bool(j["exited"]) or j["desired"] != "paused" or j["reason"] != "heat"
        if j["exited"] or not (j["exit_after_save"] and j["desired"] == "paused"):
            return True
        return c.get("stop_gen") is not None and int(c["stop_gen"]) != int(j.get("stop_gen") or 0)

    def public_settings_for_sessions(self):
        s = self.settings()
        return {k: s[k] for k in ("backends", "ram_headroom_gb", "guard_mode", "pause_cloud_on_sleep",
                                  "keep_warm_minutes", "max_cpu_cores", "max_ram_gb", "max_mac_jobs", "mac_gpu_slots")}

    def end_session(self, sid):
        s = self.session(sid)
        kept = 0
        for l in self.db.q("SELECT * FROM leases WHERE session_id=? AND status IN ('granted','queued')", (sid,)):
            if self._lease_job_alive(l):
                # the job runs on: its lease stays until the job exits or goes quiet (reap). The line
                # below may be published: it counts publishable leases only.
                kept += 0 if l.get("private") or self._private_owner(job_id=l["job_id"]) else 1
            else:
                self.release_lease(l["id"], why="session ended")
        self.db.update("sessions", "id", sid, {"status": "ended", "ended_at": now()})
        self.event("Session '%s' finished%s" % (s["name"], "; %d lease(s) stay with jobs that are still running" % kept
                                               if kept else ""), session_id=sid)
        return {"ok": True}

    def set_priority(self, sid, pr):
        s = self.session(sid)
        pr = min(3, max(1, int(fnum(pr, 2))))
        self.db.update("sessions", "id", sid, {"priority": pr})
        self.outbox(sid, "command", {"kind": "set_priority", "value": pr, "at": now()})
        self.event("Priority of '%s' set to %d" % (s["name"], pr), source="user", session_id=sid)
        self.schedule()
        return {"ok": True, "priority": pr}

    def add_note(self, sid, text):
        s = self.session(sid)
        text = str(text or "").strip()
        if not text:
            raise ApiError(400, "empty note")
        self.outbox(sid, "note", {"text": text[:4000], "source": "user", "at": now()})
        self.event("You sent a note to '%s'" % s["name"], source="user", session_id=sid)
        return {"ok": True}

    def add_command(self, sid, b):
        self.session(sid)
        kind = b.get("kind")
        jid = b.get("job_id")
        if kind not in ("pause", "resume", "stop_after_epoch", "stop_after_save", "cancel", "set_priority"):
            raise ApiError(400, "unknown command kind")
        if kind == "set_priority":
            return self.set_priority(sid, b.get("value"))
        if jid and self.job(jid)["session_id"] != sid:
            raise ApiError(400, "job %s does not belong to session %s" % (jid, sid))
        if jid:
            return {"pause": lambda: self.request_pause(jid, "user"),
                    "resume": lambda: self.request_resume(jid),
                    "stop_after_epoch": lambda: self.stop_after_epoch(jid),
                    "stop_after_save": lambda: self.stop_after_epoch(jid),
                    "cancel": lambda: self.cancel(jid)}[kind]()
        if kind == "pause":
            return self.pause_session(sid)
        if kind == "resume":
            return self.resume_session(sid)
        self.outbox(sid, "command", {"kind": kind, "at": now()})
        return {"ok": True}

    def pause_session(self, sid, reason="user"):
        self.session(sid)
        # also jobs that are already paused (for sleep, by the guard) or waiting for a relaunch: they
        # get the user hold too, so a wake or a returning notebook can't start them again
        # (never an archived orphan: it stays exactly as it was until it is restored)
        for j in self.db.q("SELECT id FROM jobs WHERE session_id=? AND state IN "
                           "('running','resuming','pausing','paused','needs_relaunch') AND archived_at IS NULL", (sid,)):
            self.request_pause(j["id"], reason)
        return {"ok": True}

    def resume_session(self, sid):
        self.session(sid)
        for j in self.db.q("SELECT id FROM jobs WHERE session_id=? AND state IN ('paused','pausing','needs_relaunch') "
                           "AND archived_at IS NULL", (sid,)):
            self.request_resume(j["id"])
        return {"ok": True}

    def set_capacity(self, c):
        backend = c.get("backend")
        if backend not in ("colab", "kaggle"):
            raise ApiError(400, "capacity backend must be colab or kaggle")
        keep = ("gpu", "gpu_count", "vram_total_gb", "vram_used_gb", "runtime_left_min",
                "weekly_quota_left_h", "weekly_quota_total_h")
        data = {k: c.get(k) for k in keep if c.get(k) is not None}
        data["reported_at"] = now()
        private = bool(c.get("private"))        # honoured: the card stays off the public site, and so does its VRAM flag
        self.db.insert("capacity", {"backend": backend, "data": data, "session_id": c.get("session_id"),
                                    "private": private, "updated_at": now()}, replace=True)
        tot, used = fnum(data.get("vram_total_gb")), fnum(data.get("vram_used_gb"))
        if tot and used is not None and used / tot > 0.9:
            self.flag("vram", "%s|vram" % backend, "%s VRAM is above 90%% (%.1f of %.1f GB)" % (backend, used, tot),
                      session_id=c.get("session_id"), private=private)
        self.changed()
        return {"ok": True}

    # ------------------------------------------------------------------ tabs
    def create_tab(self, b):
        sid = b.get("session_id")
        if sid:
            self.session(sid)
        title = text(b.get("title")).strip()
        if not title:
            raise ApiError(400, "title required")
        tid = new_id("t")
        self.db.insert("tabs", {"id": tid, "session_id": sid, "title": title[:200], "source": src(b.get("source")),
                                "private": bool(b.get("private")), "created_at": now(), "updated_at": now(),
                                "plan": [], "health": [], "facts": []})
        self.event("New tab: %s" % title, session_id=sid, tab_id=tid)
        return {"tab_id": tid}

    def tab_set(self, tid, field, value):
        self.tab(tid)
        fields = {field: value, "updated_at": now()}
        if field == "health":
            fields["health_checked_at"] = now()
        elif field in ("plan", "facts"):
            fields[field + "_at"] = now()       # (see visibility_boundary)
        self.db.update("tabs", "id", tid, fields)
        self.changed()
        return {"ok": True}

    def set_idea(self, tid, b):
        if not isinstance(b, dict):
            raise ApiError(400, "idea must be an object")
        return self.tab_set(tid, "idea", clean_idea(b))

    # A list can be sent as it is or inside an object ({"plan": [...]}, {"health": [...]}, {"facts": [...]},
    # {"items": [...]}). "private": true on that object holds for every item in it (it used to be dropped,
    # and the items were published).
    def set_plan(self, tid, b):
        wrap = False
        if isinstance(b, dict):
            wrap = bool(b.get("private"))
            b = b.get("plan") or b.get("steps") or []
        steps = []
        for s in as_list(b, "plan"):
            if isinstance(s, str):
                s = {"step": s}
            if not isinstance(s, dict):
                raise ApiError(400, "each plan item must be an object or a string")
            steps.append(clean_plan_item(dict(s, private=True) if wrap else s))
        return self.tab_set(tid, "plan", steps)

    def set_health(self, tid, b):
        wrap = False
        if isinstance(b, dict):
            wrap = bool(b.get("private"))
            b = b.get("health") or b.get("rows") or []
        rows = []
        t = now()
        for r in as_list(b, "health"):
            if not isinstance(r, dict):
                raise ApiError(400, "each health row must be an object")
            rows.append(clean_health_item(dict(r, checked_at=t, private=wrap or r.get("private"))))
        return self.tab_set(tid, "health", rows)

    def set_facts(self, tid, b):
        wrap = False
        if isinstance(b, dict):
            wrap = bool(b.get("private"))
            b = b.get("facts") or []
        return self.tab_set(tid, "facts", [{"label": text(f.get("label"), 300), "value": scalar(f.get("value")),
                                            "source": src(f.get("source")), "private": wrap or bool(f.get("private"))}
                                           for f in as_list(b, "facts") if isinstance(f, dict)])

    def add_recap(self, tid, b):
        self.tab(tid)
        wrap = False
        if isinstance(b, dict):
            wrap = bool(b.get("private"))
            b = b.get("items") or [b]
        for it in as_list(b, "recap")[:4]:
            if isinstance(it, str):
                it = {"msg": it}
            if not isinstance(it, dict):
                raise ApiError(400, "each recap item must be an object or a string")
            self.db.insert("recaps", {"tab_id": tid, "msg": text(it.get("msg"), 1000),
                                      "source": src(it.get("source")), "private": wrap or bool(it.get("private")),
                                      "created_at": now()})
        self.db.update("tabs", "id", tid, {"updated_at": now()})
        self.changed()
        return {"ok": True}

    def add_decision(self, b):
        tid = b.get("tab_id")
        if tid:
            self.tab(tid)
        rid = self.db.insert("decisions", {"tab_id": tid, "session_id": b.get("session_id"),
                                           "what": text(b.get("what"), 1000), "why": text(b.get("why"), 2000),
                                           "source": src(b.get("source")), "private": bool(b.get("private")),
                                           "created_at": now()})
        self.changed()
        return {"ok": True, "id": rid}

    # ------------------------------------------------------------------ records
    def add_event(self, b):
        jid = b.get("job_id")       # kept: an event about a private job stays private with it
        self.event(b.get("msg", ""), level=b.get("level", "info"), source=b.get("source", "claude"),
                   session_id=b.get("session_id"), tab_id=b.get("tab_id"), private=bool(b.get("private")),
                   job_id=str(jid)[:100] if jid else None)
        return {"ok": True}

    def add_metrics(self, b):
        private, owner = False, {}
        if isinstance(b, dict):
            # {private: true, metrics: [...]}: what holds for the envelope holds for every metric in it,
            # and so does the envelope's owner (session_id, tab_id, job_id) for a metric that names none:
            # it used to be dropped, and a batch of a private session was stored as nobody's, in public
            if isinstance(b.get("metrics"), list):
                private = bool(b.get("private"))
                owner = {k: b[k] for k in ("session_id", "tab_id", "job_id") if b.get(k)}
            b = b["metrics"] if isinstance(b.get("metrics"), list) else [b]
        items = as_list(b, "metrics")
        if any(not isinstance(m, dict) for m in items):
            raise ApiError(400, "each metric must be an object")
        n = 0
        for m in items:
            if m.get("name") is None:
                continue
            if owner:
                m = dict(m, **{k: v for k, v in owner.items() if not m.get(k)})
            self.insert_metric(dict(m, private=True) if private else m)
            n += 1
        return {"ok": True, "count": n}

    def insert_metric(self, m):
        val = fnum(m.get("value"), float("nan"))
        row = {"session_id": m.get("session_id"), "tab_id": m.get("tab_id"), "job_id": m.get("job_id"),
               "run": text(m.get("run") or "run", 1000), "version": m.get("version"), "step": fnum(m.get("step"), 0),
               "name": text(m["name"], 1000), "value": val if math.isfinite(val) else None,
               "source": src(m.get("source")), "created_at": now(),
               "private": bool(m.get("private")) or self._private_owner(m.get("session_id"), m.get("tab_id"),
                                                                        m.get("job_id"))}
        row["id"] = self.db.insert("metrics", row)
        self.check_metric(row, val)
        self.changed()

    def add_version(self, b):
        opt = lambda v: None if v is None else text(v)  # noqa  (a structured value is redacted, then becomes text)
        self.db.insert("versions", {"artifact": text(b.get("artifact")), "version": text(b.get("version")),
                                    "kind": opt(b.get("kind")), "session_id": b.get("session_id"),
                                    "tab_id": b.get("tab_id"), "where_": opt(b.get("where")),
                                    "metric": opt(b.get("metric")),
                                    "change": opt(b.get("change")), "source": src(b.get("source")),
                                    "private": bool(b.get("private")), "created_at": now()})
        self.changed()
        return {"ok": True}

    def add_baseline(self, b):
        keep = ("metric", "value", "source_url", "title", "authors", "year", "comparable", "setup", "note", "run")
        data = clean_baseline({k: b.get(k) for k in keep if k in b})
        rid = self.db.insert("baselines", {"tab_id": b.get("tab_id"), "session_id": b.get("session_id"), "data": data,
                                           "source": src(b.get("source"), "research"),
                                           "private": bool(b.get("private")), "created_at": now()})
        self.changed()
        return {"ok": True, "id": rid}

    def upsert_panel(self, b):
        pid = text(b.get("panel_id")).strip()
        if not pid:
            raise ApiError(400, "panel_id required")
        # an unknown kind or zone is kept as it was sent (the dashboard says "unknown panel kind"); only
        # something that is not text at all falls back to the default
        kind = b["kind"][:50] if isinstance(b.get("kind"), str) and b["kind"] else "text"
        zone = b["zone"][:50] if isinstance(b.get("zone"), str) and b["zone"] else \
            {"line": "curves", "comparison": "research"}.get(kind, "tiles")
        self.db.insert("panels", {"panel_id": pid[:200], "tab_id": b.get("tab_id"), "session_id": b.get("session_id"),
                                  "title": text(b.get("title"), 300),
                                  "kind": kind, "spec": clean_spec(kind, b.get("spec")), "source": src(b.get("source")),
                                  "zone": zone, "private": bool(b.get("private")), "updated_at": now()},
                       replace=True)
        self.changed()
        return {"ok": True, "panel_id": pid}

    # ------------------------------------------------------------------ jobs
    def create_job(self, b):
        sid = b.get("session_id")
        if sid:
            self.session(sid)
        backend = b.get("backend") or "mac"
        if backend not in ("mac", "colab", "kaggle"):
            raise ApiError(400, "backend must be mac, colab or kaggle")
        jid = new_id("j")
        label = text(b.get("label") or jid, 200).strip() or jid
        explanation = job_explanation(b.get("explanation"), None if b.get("label_from_explanation") is True else label)
        pid = int(b["pid"]) if fnum(b.get("pid")) else None
        started = proc_started(pid) if pid else None
        # "self_pid": true = mlp.py (or `mlp run`) reporting its own process (see _authority).
        # "self_pgid": true = the process called setsid() and owns its own isolated process group.
        is_self = bool(pid) and b.get("self_pid") is True and backend == "mac"
        is_pgid = False
        if is_self and b.get("self_pgid") is True and started is not None:
            try:
                is_pgid = (oslayer.getpgid(pid) == pid and pid != oslayer.getpgrp() and pid not in (os.getpid(), os.getppid()))
            except OSError:
                is_pgid = False
        token = th = None
        if backend != "mac":
            token = secrets.token_urlsafe(24)
            th = hashlib.sha256(token.encode()).hexdigest()
        self.db.insert("jobs", {
            "id": jid, "session_id": sid, "tab_id": b.get("tab_id"), "backend": backend,
            "label": label, "explanation": explanation, "state": "running", "desired": "running",
            "managed_command": backend == "mac" and b.get("managed_command") is True,
            "needs_mac": bool(b.get("needs_mac")) if backend != "mac" else True,
            "resume_cmd": b.get("resume_cmd"), "checkpoint_dir": b.get("checkpoint_dir"), "cwd": self.clean_cwd(b.get("cwd")),
            "pid": pid, "pid_started": started, "pid_self": is_self and not is_pgid,
            "process_db": self._process_db if is_self else None,
            "launch_pgid": pid if is_pgid else None, "launch_started": started if is_pgid else None,
            "job_token": token, "token_hash": th,
            "total_steps": int(fnum(b.get("total_steps"))) if fnum(b.get("total_steps")) else None,
            "step": 0, "compute_s": 0, "created_at": now(), "updated_at": now(), "running_since": now(),
            "last_progress_at": now(), "source": src(b.get("source")), "private": bool(b.get("private"))})
        if token:
            self.relay_dirty.add(jid)
            self.relay_command = True
        if is_pgid:
            self.groups[jid] = {"pgid": pid, "started": started, "child": None, "adopted": True}
        elif is_self and started is not None:
            self._self_pids[jid] = (pid, started)
            self._attached(jid, pid, started)
        self.event("Job '%s' started on %s" % (label, backend), session_id=sid, tab_id=b.get("tab_id"),
                   private=bool(b.get("private")), job_id=jid)
        out = {"job_id": jid, "state": "running"}
        if not explanation:
            out["explanation_needed"] = "Explain the purpose of this run in one sentence via PUT /jobs/%s/explanation" % jid
        if token:
            out["job_token"] = token
        return out

    def explain_job(self, jid, b):
        j = self.job(jid)
        if "session_id" in b and b["session_id"] != j["session_id"]:
            raise ApiError(400, "job does not belong to this session")
        why = job_explanation(b.get("explanation"), j["label"])
        if not why:
            raise ApiError(400, "Explain why the job is running in your own words, separately from its label.")
        # Editing context is not evidence of liveness, a state transition or a new report.
        self.db.update("jobs", "id", jid, {"explanation": why})
        self.changed()
        return {"ok": True, "job_id": jid, "explanation": why}

    @staticmethod
    def clean_cwd(v):
        """A job's launch directory as it is recorded: an absolute path, or nothing."""
        return v if isinstance(v, str) and 0 < len(v) <= MAX_CWD and os.path.isabs(v) else None

    def control(self, j):
        # expected_step: the last step the coordinator knows of. A process that starts and finds no
        # checkpoint although this is above 0 reports resumed_from_step 0 and waits (progress holds the
        # job) until the user's Resume sets fresh_start. One that resumes from a checkpoint far behind it
        # is held the same way until Resume sets accept_older (_check_resume).
        # throttle: how far the fan limit slows the job right now (0-5): mlp.py leaves the time it spent
        # slowed out of its step timing.
        return {"job_id": j["id"], "state": j["state"], "desired": j["desired"] or "running",
                "reason": j["reason"], "exit_after_save": bool(j["exit_after_save"]),
                "stop_after_epoch": bool(j["stop_after_epoch"]), "stop_after_save": bool(j["stop_after_epoch"]),
                "cancel": bool(j["cancel_requested"]),
                "expected_step": int(j["step"] or 0), "fresh_start": bool(j.get("fresh_start")),
                "accept_older": bool(j.get("accept_older")), "throttle": self.throttle_of(j["id"]),
                "min_restore_step": self.min_restore_step(j)}

    def _job_update(self, j, fields, note=None, level="info", source="claude", private=False):
        fields["updated_at"] = now()
        if fields.get("state") in ("paused", "needs_relaunch"):
            self.resolve_flags(job_id=j["id"], rule="checkpoint")
        # (for the dashboard: when it finished, and since when its relaunch has been waiting for admission)
        if fields.get("state") == "finished" and j["state"] != "finished":
            fields["ended_at"] = now()
            # Process and checkpoint alerts are actionable only while work is outstanding.
            self.db.x("UPDATE flags SET resolved_at=? WHERE job_id=? AND resolved_at IS NULL "
                      "AND rule IN ('checkpoint','unconfirmed','silent')", (fields["ended_at"], j["id"]))
            if j["backend"] != "mac":
                # what the relay still holds for it (reports it accepted before the end) is collected and applied
                # until a drain finds its lists empty (app.cloud_jobs_live, final_drained)
                fields["final_drain"] = 1
        elif fields.get("state", "finished") != "finished" and j["state"] == "finished":
            fields["ended_at"] = None
        if "relaunch_wait" in fields:
            if not fields["relaunch_wait"]:
                fields["waiting_since"] = None
            elif not j.get("relaunch_wait") or not j.get("waiting_since"):
                fields["waiting_since"] = now()
        self.db.update("jobs", "id", j["id"], fields)
        nj = self.job(j["id"])
        if nj["backend"] != "mac":
            self.relay_dirty.add(nj["id"])
            if any((nj.get(k) or 0) != (j.get(k) or 0) for k in RELAY_COMMANDS):
                self.relay_command = True
        if ("state" in fields and fields["state"] != j["state"]) or \
           ("desired" in fields and fields["desired"] != j["desired"]):
            self.outbox(nj["session_id"], "job_change", {
                "job_id": nj["id"], "label": nj["label"], "backend": nj["backend"], "state": nj["state"],
                "desired": nj["desired"], "reason": nj["reason"], "at": now()})
        if note:
            # (a line about a pause for the fan limit says so: it stays on the Mac, like everything about the limit)
            self.event(note, level=level, source=source, session_id=nj["session_id"], tab_id=nj["tab_id"],
                       private=bool(nj["private"]) or bool(private) or "heat" in (j.get("reason"), nj.get("reason")),
                       job_id=nj["id"])
        if nj["id"] in self._throttled and not self._throttle_ok(nj):
            self._throttle_release(nj["id"])    # paused, cancelled, stopped, finished: never left slowed or stopped
        self.changed()
        return nj

    def _liveness(self, j):
        """"alive" / "dead" / "unknown" for the process on record for a Mac job (see proc_state), or
        None when there is none. The same pid with another creation time is another process: the
        job's own is gone and the pid was given out again."""
        if j["backend"] != "mac" or not j["pid"]:
            return None
        return proc_state(j["pid"], j.get("pid_started"))

    def _alive(self, j):
        """True / False for a Mac job's process. None: no pid on record, or the process could not be
        inspected. Unknown is not dead: nothing marks a job as stopped or releases its lease on None."""
        return {"alive": True, "dead": False}.get(self._liveness(j))

    def _adopt_running_jobs(self):
        """Re-adopt live coordinator-launched process groups and mlp.py self-reported PIDs from state.db
        after a coordinator restart (verified by creation time so reused PIDs are never adopted)."""
        my_pg = oslayer.getpgrp()
        for j in self.db.q("SELECT id, pid, pid_started, pid_self, launch_pgid, launch_started, process_db FROM jobs "
                           "WHERE backend='mac' AND state IN ('running','pausing','resuming','paused') AND COALESCE(exited,0)=0 "
                           "AND archived_at IS NULL"):
            jid = j["id"]
            if j["process_db"] != self._process_db:
                if j["process_db"] or ISOLATED or os.path.realpath(self.db.path) != os.path.realpath(DB_PATH):
                    continue
                # First upgrade of the installed database. Legacy records still
                # have to pass the same PID and creation-time checks below.
                self.db.update("jobs", "id", jid, {"process_db": self._process_db})
            lpg, lst = j.get("launch_pgid"), j.get("launch_started")
            if lpg and lst is not None and int(lpg) > 1 and int(lpg) != my_pg:
                lpg = int(lpg)
                st = proc_state(lpg, lst)
                left = group_members(lpg)
                if st == "alive" and left and os.getpid() not in left:
                    self.groups[jid] = {"pgid": lpg, "started": lst, "child": None, "adopted": True}
                    LOG.info("adopted live process group %d for job %s", lpg, jid)
                    continue
                if left is None or left:
                    # A vanished leader may leave live workers. Keep accounting
                    # for their lease without signalling an unverified group.
                    self.groups[jid] = {"pgid": lpg, "started": lst, "child": None,
                                        "adopted": True, "revoked": True}
            pid, pst = j.get("pid"), j.get("pid_started")
            if j.get("pid_self") and pid and pst is not None and proc_state(pid, pst) == "alive":
                self._self_pids[jid] = (int(pid), pst)
                LOG.info("adopted live mlp.py pid %d for job %s", int(pid), jid)

    def _group_state(self, jid):
        """The process group this coordinator started (or adopted via setsid/restart) for the job:
        "alive" while any member still runs, "unknown" if the process table cannot be read, "dead" when
        no member is left, None if there is no such group."""
        g = self.groups.get(jid)
        if g is None:
            return None
        left = group_members(g["pgid"])
        if left is None:
            return "unknown"
        # poll() reaps a zombie leader. Keep it until every descendant has
        # left, preserving the original process group identity for the guard.
        if left or (g["child"] is not None and g["child"].poll() is None):
            return "alive"
        self.groups.pop(jid, None)
        self.children.pop(g["pgid"], None)
        self.db.x("UPDATE jobs SET launch_pgid=NULL, launch_started=NULL WHERE id=? AND launch_pgid=?", (jid, g["pgid"]))
        return "dead"

    def _gone(self, j):
        """The job's process is verifiably gone. For a group the coordinator started: no member is left
        (not just its leader). Otherwise: the job said it exited, or its process is dead. Unknown is
        not gone."""
        gs = self._group_state(j["id"])
        if gs is not None:
            return gs == "dead"
        return (bool(j["exited"]) and not self._lingering(j)) or self._liveness(j) == "dead"

    def _lingering(self, j):
        """The job said that it exited (its training loop has stopped) while its process, the one on record
        by pid and start time, was still there: in a notebook the kernel is that process, and it keeps the
        model in memory after the cell has ended. Until that process has gone (check_jobs) the job's lease
        stays, a stop request for it is not complete, and a Resume waits."""
        return bool(j.get("linger_since")) and j["backend"] == "mac" and bool(j["pid"]) and self._liveness(j) != "dead"

    def _linger_fields(self, j, b, f):
        """Fields for a report that says the job exited (`exited`): is its process verifiably gone? Looked at
        when the coordinator can tell: the pid on record is mlp.py's own ("self_pid"), or the report says
        itself that the process stays ("process_alive": true, a notebook kernel). A pid registered by hand
        may be anything (a shell that runs on): an exit report about it is taken as it is."""
        if j["backend"] != "mac" or not b.get("exited"):
            return {}
        pid, started = f.get("pid", j["pid"]), f.get("pid_started", j.get("pid_started"))
        own = f.get("pid_self", j.get("pid_self"))
        if not pid or started is None or not (own or b.get("process_alive") is True):
            return {}
        if proc_state(pid, started) == "dead":
            return {"linger_since": None}
        return {"linger_since": j.get("linger_since") or now()}

    def _linger_flag(self, j):
        self.flag("lingering", "%s|lingering" % j["id"],
                  "'%s': the job's process is still alive after it reported exiting, e.g. a notebook kernel; its memory "
                  "stays reserved, and a Resume waits, until that process ends" % j["label"],
                  session_id=j["session_id"], job_id=j["id"], tab_id=j["tab_id"], cooldown=0)

    def _linger_tick(self):
        """check_jobs: a job whose process stayed after it said it exited. Gone now: the lease goes and the
        flag is resolved. Still there LINGER_FLAG_S later: flagged (at once when the job said so itself)."""
        for j in self.db.q("SELECT * FROM jobs WHERE linger_since IS NOT NULL AND archived_at IS NULL"):
            if j["backend"] == "mac" and j["pid"] and self._liveness(j) != "dead":
                if now() - (j["linger_since"] or 0) >= LINGER_FLAG_S:
                    self._linger_flag(j)
                continue
            self.db.update("jobs", "id", j["id"], {"linger_since": None})
            self.resolve_flags(job_id=j["id"], rule="lingering")
            if j["exited"] or j["state"] in ("finished", "needs_relaunch"):
                self.release_job_leases(j["id"], "job stopped")
            self.changed()

    def _proc_stopped(self, j):
        """The job's process is verifiably gone and no group the coordinator started for it still runs (a
        wrapper that started its worker in its group and exited: the worker holds the job's memory)."""
        return self._alive(j) is False and self._group_state(j["id"]) not in ("alive", "unknown")

    def _pid_fields(self, j, b):
        """Fields that record the pid in report `b` as the job's process, with that process's creation
        time. The time is read when the pid is first recorded for the job: a new pid, a process
        attaching to a job whose process had stopped, or a row from before the column existed. Later
        reports with the same pid leave it alone, unless the report is mlp.py's own ("self_pid": true):
        that process is the one reporting, so its creation time is read every time and remembered in
        this coordinator's memory (see _authority)."""
        pid = int(fnum(b.get("pid"), 0) or 0) or None
        is_self = bool(pid) and b.get("self_pid") is True and j["backend"] == "mac"
        is_pgid = False
        if is_self and b.get("self_pgid") is True:
            try:
                is_pgid = (oslayer.getpgid(pid) == pid and pid != oslayer.getpgrp() and pid not in (os.getpid(), os.getppid()))
            except OSError:
                is_pgid = False
        f = {"pid": pid, "pid_self": is_self and not is_pgid}
        if is_self:
            f["process_db"] = self._process_db
        if pid is None:
            f["pid_started"] = None
        elif is_self or pid != j["pid"] or j.get("pid_started") is None or j["exited"]:
            f["pid_started"] = proc_started(pid)
        started = f.get("pid_started", j.get("pid_started"))
        if is_pgid and started is not None:
            f["launch_pgid"] = pid
            f["launch_started"] = started
            self.groups[j["id"]] = {"pgid": pid, "started": started, "child": None, "adopted": True}
            self._self_pids.pop(j["id"], None)
        elif is_self and started is not None:
            new = self._self_pids.get(j["id"]) != (pid, started)
            self._self_pids[j["id"]] = (pid, started)
            if new:
                self._attached(j["id"], pid, started)
        else:
            self._self_pids.pop(j["id"], None)
        if j.get("resume_owed") and j["desired"] == "running" and (pid != j["pid"] or started != j.get("pid_started")):
            f["resume_owed"] = 0        # another process: the relaunch owed to the one that got the SIGTERM is void
        return f

    def _attached(self, jid, pid, started):
        """mlp.py's own process (pid, creation time) reports for job `jid`: from now on that process is
        this job's and nobody else's. A notebook kernel that calls mlp.init() again for another job keeps
        its pid, and the first job's poller is gone: every other job that still holds that identity (it
        reported the same process as its own, has it on record, or was launched as the group the process
        is in) is detached, so that a guard stop or the fan limit can never reach this job's process
        through the other job's record."""
        try:
            pg = oslayer.getpgid(pid)
        except OSError:
            pg = None
        same = lambda p, s: p == pid and s is not None and abs(s - started) <= PID_START_TOLERANCE_S  # noqa
        others = {o for o, me in self._self_pids.items() if o != jid and same(me[0], me[1])}
        others.update(o for o, g in self.groups.items() if o != jid and pg is not None and g["pgid"] == pg)
        others.update(r["id"] for r in self.db.q("SELECT id, pid_started FROM jobs WHERE id != ? AND backend='mac' AND pid=?",
                                                 (jid, pid)) if same(pid, r["pid_started"]))
        for other in sorted(others):
            self._detach(other, jid, pid)

    def _detach(self, other, jid, pid):
        """Job `other` no longer has the process that now runs job `jid`: its signal and throttle
        authority go, what the fan limit did to the process under its record is undone, a stop request
        bound to the process through it is void, and the job is marked as what it is: stopped (its leases
        released), to be relaunched by Resume. A finished job only loses the authority."""
        self._self_pids.pop(other, None)
        g = self.groups.get(other)
        if g is not None:
            g["revoked"] = True         # (still tracked until its last member is gone, see _group_state)
        self._throttle_release(other)
        self._stops.pop(other, None)
        if self._target == other:
            self._target = None         # the guard asks again, this time the job the process belongs to
        j, by = self.job(other, must=False), self.job(jid, must=False)
        if j is None or j["state"] == "finished":
            return
        f = {"pid": None, "pid_started": None, "pid_self": 0, "exited": 1, "relaunch_wait": 0, "relaunch_lease": None, "linger_since": None,
             "resume_owed": 0, "exit_after_save": 0}
        if j["desired"] == "paused" and j["reason"] == "user":
            # held by the user: it stays held (and is not relaunched by anything but the user's Resume)
            f.update(state="paused", paused_at=j["paused_at"] if j["state"] == "paused" else now())
        else:
            # running, or paused by the coordinator (sleep, guard, fan limit), which would resume it by itself
            # later: nothing starts it again but Resume
            f.update(state="needs_relaunch", desired="running", reason=DETACHED_REASON)
        self._relaunch_why.pop(other, None)
        self._job_update(j, f, "'%s' detached: the process that ran it (pid %d) now reports as '%s'. Nothing is signalled or "
                               "slowed for '%s' through that process any more; Resume relaunches it"
                         % (j["label"], pid, (by or {}).get("label") or jid, j["label"]), level="warn",
                         private=bool((by or {}).get("private")) or self._private_owner(job_id=jid))
        self.release_job_leases(other, "job stopped")

    def _authority(self, j):
        """What the coordinator may signal for this job, as (kind, pid, start time). There are exactly
        two cases. ("group", pgid, leader's start time): a process group this running coordinator
        created for the job in launch_mac_job and has tracked ever since. ("pid", pid, start time): a
        process that mlp.py reported as its own ("self_pid": true) to this running coordinator, and
        that is still the pid and creation time on record for the job. Anything else (a pid registered
        by hand or reported by a session, a job read from a database this process never heard from) is
        (None, 0, None): cooperative only, never signalled."""
        me = self._self_pids.get(j["id"])
        if not (me and j["pid"] and j.get("pid_self") and me == (int(j["pid"]), j.get("pid_started"))):
            me = None
        g = self.groups.get(j["id"])
        if g is not None and (g["child"] is None or g["child"].returncode is None) and not g.get("revoked"):
            try:
                moved = me is not None and oslayer.getpgid(me[0]) != g["pgid"]
            except OSError:
                moved = False
            if not moved:       # (mlp.py started somewhere else has taken the job over: then only that process)
                if g["child"] is not None or proc_state(g["pgid"], g["started"]) == "alive":
                    return ("group", g["pgid"], g["started"])
        return ("pid", me[0], me[1]) if me else (None, 0, None)

    @staticmethod
    def reporterless(j):
        """No mlp.py process (no pid) and nothing has ever reported progress/state for it: the
        coordinator can't wait for a confirmation, so pause/resume take effect immediately and the
        owning session is told via its heartbeat (job_changes)."""
        return not j["pid"] and not j.get("reported")

    # ------------------------------------------------------------------ orphan archive (see lifecycle.py)
    def archive_orphans(self, dry_run=False):
        """Archive the jobs that are verifiably orphaned (lifecycle.orphan_verdict). -> {ok, dry_run, count,
        job_ids, jobs: [{job_id, label, state, backend, reason}], kept: {why: count}, blocked: why not now or None}.
        Reversible (restore_archived); nothing is signalled, released, relaunched or deleted."""
        return lifecycle.archive_orphans(self, dry_run=dry_run)

    def restore_archived(self, jid, actor="user"):
        """Put an archived job back as it was, held: nothing is started (lifecycle.restore_archived). -> {ok, job_id,
        restored, archived, held, grace_until, job}."""
        return lifecycle.restore_archived(self, jid, actor=actor)

    def archived_listen_jobs(self):
        """Archived cloud jobs whose relay lists may still hold a late report (lifecycle.listen_jobs)."""
        return lifecycle.listen_jobs(self)

    @staticmethod
    def _refuse_archived(j):
        if j.get("archived_at"):
            raise ApiError(409, "job %s is archived (%s); restore it first" % (j["id"], j.get("archive_reason") or "orphaned"))

    def request_pause(self, jid, reason="user", exit_after_save=False):
        j = self.job(jid)
        self._refuse_archived(j)
        reason = reason if reason in PAUSE_REASONS else "user"
        src_ = "user" if reason == "user" else "claude"
        if j["state"] == "finished":
            raise ApiError(409, "job already finished")
        self.pending_kaggle.discard(jid)       # a queued Kaggle re-push must not start it again
        if j.get("resume_owed") and (reason == "user" or j["desired"] != "paused"):
            # the user wants it stopped after all; or a relaunch owed after a SIGTERM (desired was
            # running) is overtaken by a new pause. A Resume kept during a guard trip (desired is
            # paused) stays through the guard's own requests.
            self.db.update("jobs", "id", jid, {"resume_owed": 0})
        if reason == "user" and j["state"] != "needs_relaunch" and not j["exited"] and self._nobody_there(j) and \
                (j["state"] != "paused" or (self._stops.get(jid) or {}).get("unconfirmed")):
            # No process on record and a session that has gone quiet or ended: nothing would ever confirm
            # this Pause (it used to hang in 'pausing', and a job the guard had asked kept the guard
            # tripped). It completes at once; the job is taken to be stopped, as check_silent does. If it
            # reports after all, it is asked to pause properly (_heard, progress).
            j = self._job_update(j, {"state": "paused", "desired": "paused", "reason": "user", "paused_at": now(),
                                     "exited": 1, "presumed_gone": 1, "relaunch_wait": 0, "relaunch_lease": None},
                                 "'%s' marked paused (requested by you); it has no process on record and its session has "
                                 "gone quiet, so it is taken to be stopped" % j["label"], source=src_)
            self._relaunch_why.pop(jid, None)
            self.release_job_leases(jid, "job stopped")
            return self.control(j)
        if j["state"] in ("paused", "needs_relaunch", "pausing"):
            f = {}
            if reason == "user" and j["reason"] != "user":
                f["reason"] = "user"   # a user pause overrides sleep/guard: won't auto-resume
            if reason == "user" and j["desired"] != "paused":
                # e.g. a Colab job waiting to be relaunched, or a cloud job that paused itself for
                # sleep: without this it starts again as soon as it reports in
                f["desired"] = "paused"
            if exit_after_save and not j["exit_after_save"]:
                f["exit_after_save"] = 1
            if f:
                j = self._job_update(j, f, "Job '%s' now held paused by %s" % (j["label"], reason), source=src_)
            return self.control(j)
        if self.reporterless(j):
            j = self._job_update(j, {"state": "paused", "desired": "paused", "reason": reason, "paused_at": now(),
                                     "exit_after_save": 1 if exit_after_save else 0},
                                 "'%s' marked paused (%s); its session was told to stop it" % (j["label"], self.reason_words(reason)),
                                 source=src_)
            # A grant the launcher has not picked up yet is safe to put back
            # into the queue. Preserve its original priority and request time.
            for l in self.db.q("SELECT id,session_id FROM leases WHERE job_id=? AND status='granted' "
                               "AND claim_required=1 AND claimed_at IS NULL", (jid,)):
                self.db.update("leases", "id", l["id"], {"status":"queued", "granted_at":None,
                                                          "reason":"paused while waiting"})
                self.outbox(l["session_id"], "lease_change", {"lease_id":l["id"], "status":"queued",
                                                              "reason":"paused while waiting", "at":now()})
            return self.control(j)
        if self._proc_stopped(j) or (j["exited"] and not self._lingering(j)) or j["released"]:
            # nothing is running that could confirm (process gone, or a cloud runtime that was released
            # and is only now being relaunched)
            j = self._job_update(j, {"state": "paused", "desired": "paused", "reason": reason,
                                     "exited": 1, "paused_at": now(), "relaunch_wait": 0, "relaunch_lease": None},
                                 "Job '%s' marked paused (%s); its process had already stopped" % (j["label"], reason),
                                 source=src_)
            self._relaunch_why.pop(jid, None)
            self.release_job_leases(jid, "job stopped")
            return self.control(j)
        # Coordinator-owned non-mlp.py process groups (e.g. of `mlp run`): freeze in place
        # with SIGSTOP on Pause so CPU drops to 0 immediately with 0 work lost (RAM stays held; Resume
        # continues instantly with SIGCONT; Stop or memory guard escalates to SIGTERM + SIGCONT).
        kind, pid, started = self._authority(j)
        if not exit_after_save and reason in ("user", "heat") and kind == "group" and not j.get("pid_self"):
            if self._freeze_job(j, kind, pid, started):
                j = self._job_update(j, {"state": "paused", "desired": "paused", "reason": reason,
                                         "paused_at": now(), "exit_after_save": 0},
                                     "Paused '%s' (%s; frozen in place — 0 work lost, Resume continues instantly)"
                                     % (j["label"], self.reason_words(reason)), source=src_)
                return self.control(j)
        j = self._job_update(j, {"state": "pausing", "desired": "paused", "reason": reason,
                                 "exit_after_save": 1 if exit_after_save else 0},
                             "Pausing '%s' (%s)%s" % (j["label"], self.reason_words(reason),
                                                     ", will save and stop" if exit_after_save else ""),
                             source=src_)
        return self.control(j)

    def request_stop(self, jid, reason="user"):
        """Stop a Mac job cleanly and release its RAM (SIGTERM, then SIGCONT if frozen; SIGKILL after
        STOP_TERM_GRACE_S if it doesn't exit). Distinct from Pause, which freezes non-mlp.py jobs in place."""
        j = self.job(jid)
        self._refuse_archived(j)
        if j["state"] == "finished":
            raise ApiError(409, "job already finished")
        if j["backend"] != "mac":
            return self.request_pause(jid, reason=reason, exit_after_save=True)
        if (j["exited"] and not self._lingering(j)) or j["state"] == "needs_relaunch":
            return self.request_pause(jid, reason=reason)
        prev = dict(j)
        j = self._job_update(j, {"state": "pausing", "desired": "paused", "reason": reason,
                                 "exit_after_save": 1},
                             "Stopping '%s' (%s; releasing RAM)" % (j["label"], self.reason_words(reason)),
                             source="user" if reason == "user" else "claude")
        r = self._stop_open(j, prev=prev)
        r["force_now"] = True
        self._stops_tick(False)
        return self.control(self.job(jid))

    @staticmethod
    def reason_words(r):
        return {"user": "requested by you", "sleep": oslayer.words("Mac going to sleep"), "guard": "swap/RAM guard",
                "quota": "out of quota", "heat": "fans over your limit"}.get(r, r or "")

    def request_resume(self, jid, actor="user"):
        j = self.job(jid)
        self._refuse_archived(j)        # (restore_archived never resumes: a Resume after it is a separate, explicit act)
        src_ = "user" if actor == "user" else "claude"
        if j["state"] == "finished":
            raise ApiError(409, "job already finished")
        why = "" if actor == "user" else " (%s)" % actor
        r = self._stops.get(jid)
        if r is not None and self.guard["status"] == "tripped" and not j["exited"] and j["exit_after_save"] and \
                j["desired"] == "paused":
            # The guard asked this job to stop and memory is still short: the Resume does not cancel
            # that (it used to, and the job then ran on through the rest of the trip, never asked again).
            # It is kept and carried out when the trip is over (_owed_resumes). The job stays the
            # guard's target, with its deadlines.
            if not j.get("resume_owed"):
                j = self._job_update(j, {"resume_owed": 1},
                                     "Resume of '%s' noted%s: the swap/RAM guard still needs it stopped; it will resume "
                                     "when memory is free" % (j["label"], why), source=src_)
            self._owed = True
            return self.control(j)
        if j["state"] in ("running", "resuming"):
            return self.control(j)
        base = {"desired": "running", "exit_after_save": 0}
        if j.get("fresh_pending"):
            # held because its relaunch found no checkpoint (progress): this Resume is the user's word
            # that it may start from step 0. fresh_start goes out with the control doc.
            base.update(fresh_pending=0, fresh_start=1)
        if j.get("older_pending"):
            # held because its relaunch resumed from a checkpoint far behind the last known step: this
            # Resume is the user's word that it may go on from there. accept_older goes out with the
            # control doc, and only now does the older step replace the last known one.
            base.update(older_pending=0, accept_older=1)
            if j.get("older_step") is not None:
                base["step"] = int(j["older_step"])
        if r is not None and r["stage"] in ("term", "kill") and not j["exited"]:
            # The process has already had its SIGTERM and mlp.py will save and exit on it whatever is
            # asked now. The Resume is not lost: when that process is gone the job is relaunched, once
            # (report_state, check_jobs, _stops_tick).
            base["resume_owed"] = 1
        if j["exited"] or j["released"] or j["state"] == "needs_relaunch":
            # A Mac job that was only taken to be gone (silent, no process on record): nothing proves
            # that its first copy has stopped, and resume_cmd would start a second one beside it. With
            # its session there, the session is asked to relaunch it (it can look). With nobody there,
            # the first Resume only asks; the second one is the user's word that the old run is gone.
            ghost = j["backend"] == "mac" and bool(j.get("presumed_gone")) and not j["pid"] and self._group_state(jid) is None
            ses = self.session(j["session_id"], must=False) if j["session_id"] else None
            live = ses is not None and ses["status"] == "active"
            if ghost and j["resume_cmd"] and not live and not j.get("relaunch_confirm"):
                j = self._job_update(j, {"relaunch_confirm": 1, "reason": CONFIRM_STOPPED},
                                     "'%s' was taken to be gone because it went silent; nothing confirms that it has stopped, "
                                     "and its session is not there to ask. Check that the old run is not still going, then "
                                     "press Resume again to relaunch it" % j["label"], level="warn", source=src_)
                return self.control(j)
            base.update(relaunch_confirm=0)
            if j["backend"] == "mac" and j["resume_cmd"] and not (ghost and live):
                # Never started from here: the relaunch waits (state resuming) until relaunch_tick
                # admits it, which it tries at once.
                base.update(presumed_gone=0)
                heat = j["reason"] == "heat"    # (its lines stay on the Mac, also the ones written after it has waited)
                j = self._job_update(j, dict(base, state="resuming", relaunch_wait=1, relaunch_lease=None, resume_owed=0))
                self._relaunch_why[jid] = {"actor": why, "src": src_, "key": None, "private": heat}
                self.relaunch_tick(only=jid)
                j = self.job(jid)
            elif j["backend"] == "kaggle" and j["resume_cmd"]:
                # every Resume that queues a push is a launch of its own (durable): the push checks, right
                # before it goes out, that it still is the latest one (kaggle_push). It is queued by
                # relaunch_tick, once the Kaggle backend is on and (if the job had a GPU lease) a lease
                # of the same size is granted again.
                j = self._job_update(j, dict(base, state="resuming", reason=None, relaunch_wait=1, relaunch_lease=None,
                                             resume_owed=0, launch_gen=int(j.get("launch_gen") or 0) + 1))
                self._relaunch_why[jid] = {"actor": why, "src": src_, "key": None}
                self.relaunch_tick(only=jid)
                j = self.job(jid)
            else:
                # (every such Resume is a launch of its own, as for Kaggle: a command that an older one
                # left in the outbox is not delivered any more, see _superseded)
                j = self._job_update(j, dict(base, state="needs_relaunch", launch_gen=int(j.get("launch_gen") or 0) + 1,
                                             relaunches=int(j.get("relaunches") or 0) + 1),
                                     "'%s' needs a Claude session to relaunch it (%s)" % (
                                         j["label"], "Colab notebook" if j["backend"] == "colab" else
                                         "it was only taken to be gone: its session has to check that the old run has stopped"
                                         if ghost and j["resume_cmd"] else "no resume command"),
                                     source=src_)
                self.outbox(j["session_id"], "command", {"kind": "relaunch", "job_id": j["id"], "label": j["label"],
                                                         "backend": j["backend"], "launch_gen": j["launch_gen"], "at": now()})
                self.release_job_leases(jid, "job stopped")     # nothing runs until a session relaunches it
            return self.control(j)
        if jid in self._frozen:
            self._unfreeze_job(jid)
            j = self._job_update(j, dict(base, state="running", reason=None, running_since=now()),
                                 "Resuming '%s' (unfrozen)%s" % (j["label"], why), source=src_)
            return self.control(j)
        j = self._job_update(j, dict(base, state="running" if self.reporterless(j) else "resuming", reason=None,
                                     running_since=now()),
                             "Resuming '%s'%s" % (j["label"], why), source=src_)
        return self.control(j)

    def relaunch_tick(self, only=None):
        """Start the Mac jobs whose relaunch waits for admission (Resume of an exited job, a crash
        relaunch, the 'paused, exited' path, a Resume that arrived after a SIGTERM), and queue the
        Kaggle re-pushes that wait for theirs. Called from request_resume and after every scheduling
        round."""
        if self._relaunching:
            return
        self._relaunching = True
        try:
            for j in self.db.q("SELECT * FROM jobs WHERE relaunch_wait=1 AND archived_at IS NULL" + (" AND id=?" if only else ""),
                               (only,) if only else ()):
                if j["backend"] not in ("mac", "kaggle") or j["state"] != "resuming" or j["desired"] != "running" or \
                        j["cancel_requested"] or not j["resume_cmd"]:
                    # paused, cancelled or running again meanwhile: out of the line, with the lease it queued for
                    self.db.update("jobs", "id", j["id"], {"relaunch_wait": 0, "relaunch_lease": None, "waiting_since": None})
                    self._relaunch_why.pop(j["id"], None)
                    l = self.db.one("SELECT status FROM leases WHERE id=?", (j.get("relaunch_lease"),)) if j.get("relaunch_lease") else None
                    if l and l["status"] == "queued":
                        self.release_lease(j["relaunch_lease"], why="relaunch called off")
                    continue
                self._relaunch(j)
        finally:
            self._relaunching = False

    def _relaunch(self, j):
        jid = j["id"]
        note = self._relaunch_why.setdefault(jid, {"actor": "", "src": "claude", "key": None})
        verdict, key, msg, hide = self._relaunch_admit(j)
        if verdict == "wait":
            if note["key"] != key:      # one event per reason, not one per tick
                note["key"] = key
                # What it waits for can quote a private capacity report or reservation, the fan limit or a
                # cap: then the line that follows the job's own visibility says only that it waits, and the
                # details go into a private line.
                head = "'%s' will be relaunched from its last checkpoint%s" % (j["label"], note["actor"])
                generic = hide and not note.get("private")      # (a line that is private anyway says it all)
                # (what it waits for is in the reason when it is something the user can see to: the old process,
                # or a resource declaration; the public snapshot shows only WAITING, see _public_reason)
                self._job_update(self.job(jid), {"reason": "%s: %s" % (WAITING, msg) if key in ("old", "declare") else WAITING},
                                 head + ("; waiting for resources" if generic else "; waiting: %s" % msg), source=note["src"],
                                 private=note.get("private"))
                if generic:
                    self.event(head + "; waiting: %s" % msg, source=note["src"], session_id=j["session_id"], tab_id=j["tab_id"],
                               private=True, job_id=jid)
            return
        if verdict == "go" and j["backend"] == "kaggle":
            # admitted: the push itself runs off the loop (app.kaggle_dispatch) and checks again right before it goes out
            self._relaunch_why.pop(jid, None)
            self._job_update(self.job(jid), {"state": "resuming", "reason": None, "relaunch_wait": 0},
                             "Re-pushing Kaggle notebook for '%s'%s" % (j["label"], note["actor"]), source=note["src"],
                             private=note.get("private"))
            self.pending_kaggle.add(jid)
            return
        if verdict == "go":
            ok, msg = self.launch_mac_job(self.job(jid))
            verdict = "go" if ok else "fail"
        self._relaunch_why.pop(jid, None)
        j = self.job(jid)
        if verdict == "go":
            self._job_update(j, {"state": "resuming", "reason": None, "relaunch_wait": 0},
                             "Relaunching '%s' from its last checkpoint%s" % (j["label"], note["actor"]), source=note["src"],
                             private=note.get("private"))
        else:
            # (the reason stays on the job, where the dashboard shows it, until the next Resume)
            shown = "its lease was refused" if hide else msg
            self._job_update(j, {"state": "needs_relaunch", "relaunch_wait": 0, "relaunch_lease": None,
                                 "reason": ("could not relaunch: %s" % shown)[:300]},
                             "Could not relaunch '%s': %s" % (j["label"], shown), level="warn", source=note["src"],
                             private=note.get("private"))
            if hide:
                self.event("Could not relaunch '%s': %s" % (j["label"], msg), level="warn", source=note["src"],
                           session_id=j["session_id"], tab_id=j["tab_id"], private=True, job_id=jid)
            self.release_job_leases(jid, "job stopped")

    def _relaunch_admit(self, j):
        """May this job be started again now? -> ("go" | "wait" | "fail", reason key, words, hide).
        hide: the words quote something that is not for the public site (see _relaunch).
        A Mac job: never while the Mac backend is off or the guard is tripped, never before the old
        process (or the group the coordinator started for it) has verifiably exited, and, if the job
        had a lease, only once a lease of the same sizes is granted again. A Kaggle job (its re-push):
        never while the Kaggle backend is off, and, if it had a GPU lease, only with a new one. The
        sizes come from the job itself (jobs.resources, written when its lease was requested), not
        from old lease rows, which housekeeping deletes."""
        jid, b = j["id"], j["backend"]
        st = self.settings()
        if not st["backends"].get(b, True):
            return "wait", "off", "the %s backend is switched off" % {"mac": PC, "kaggle": "Kaggle"}.get(b, b), False
        if b == "mac":
            if self.guard["status"] == "tripped":
                return "wait", "guard", "the swap/RAM guard is active", False
            if self.heat["status"] == "over":
                return "wait", "heat", "fans over your limit", True
            still = self._group_state(jid) in ("alive", "unknown")
            if not still and j["pid"] and j.get("pid_started") is not None:
                still = proc_state(j["pid"], j["pid_started"]) != "dead"
            if still:
                return "wait", "old", OLD_RUNNING, False
        lid = j.get("relaunch_lease")
        if not lid:
            held = self.db.one("SELECT id FROM leases WHERE job_id=? AND status IN ('granted','queued') "
                               "ORDER BY created_at DESC, rowid DESC LIMIT 1", (jid,))
            res = j.get("resources") if isinstance(j.get("resources"), dict) else None
            if res is None and not held:
                # Sizes that were never kept on the job (a row from before they were): its last lease row that says
                # anything, whatever its status, if housekeeping has not deleted it; kept on the job from now on. (Not
                # the slot of 0 cores and 0 GB an earlier relaunch was given below: that declares nothing.)
                last = next((l for l in self.db.q("SELECT * FROM leases WHERE job_id=? ORDER BY created_at DESC, rowid DESC",
                                                  (jid,)) if lease_sized(l)), None)
                if last:
                    res = dict({k: last[k] for k in ("cpu_cores", "ram_gb", "gpu", "vram_gb", "est_minutes")},
                               private=bool(last.get("private")), session_id=last["session_id"])
                    self.db.update("jobs", "id", jid, {"resources": res})
            if held:
                lid = held["id"]
            elif b != "mac" and (res is None or not res.get("gpu")):
                return "go", "", "", False      # a Kaggle job that never held a GPU lease
            elif b == "mac" and res is None and (st["max_ram_gb"] or st["max_cpu_cores"] or int(st["mac_gpu_slots"]) <= 0):
                # Nothing says what it needs, and a cap is set: a lease of 0 cores and 0 GB would let it past the
                # RAM and core caps and, if it trains on the GPU, past a GPU cap of 0. It waits until its session
                # declares what it needs (POST /leases with its job_id), which it then waits for like any lease.
                # (A cap that is a matter of the user's settings: the line that may be published says only that it waits.)
                return "wait", "declare", DECLARE, True
            else:
                # Released when the job stopped: ask again, same sizes. A Mac job that never had a lease
                # (no resource record) gets one of 0 cores and 0 GB: every Mac job the coordinator starts
                # holds a slot that max_mac_jobs counts (two such jobs used to start side by side with the
                # cap at one, each seeing no granted lease). The slot goes when the job stops.
                r_ = res or {}
                lid = new_id("l")
                self.db.insert("leases", {
                    "id": lid, "session_id": j["session_id"] or r_.get("session_id"), "job_id": jid, "backend": b,
                    "cpu_cores": fnum(r_.get("cpu_cores"), 0), "ram_gb": fnum(r_.get("ram_gb"), 0), "gpu": bool(r_.get("gpu")),
                    "vram_gb": fnum(r_.get("vram_gb"), 0), "est_minutes": fnum(r_.get("est_minutes")), "status": "queued",
                    "reason": "waiting", "private": bool(r_.get("private")) if res is not None else bool(j["private"]),
                    "created_at": now()})
            self.db.update("jobs", "id", jid, {"relaunch_lease": lid})
            self.schedule()
        l = self.db.one("SELECT status, reason, backend FROM leases WHERE id=?", (lid,))
        if l is None or l["status"] not in ("granted", "queued"):
            return "fail", "", "the lease it was waiting for was %s" % (
                "removed" if l is None else "%s (%s)" % (l["status"], l["reason"])), bool(self._lease_local.get(lid))
        if l["status"] == "queued":
            return "wait", "lease", "its lease is queued (%s)" % l["reason"], \
                bool(self._lease_local.get(lid)) or self._private_inputs(l["backend"], skip=lid)
        return "go", "", "", False

    @staticmethod
    def _mac_jobs_words(n):
        return ONE_AT_A_TIME if n == 1 else oslayer.words("at most %d Mac jobs at a time (your setting)") % n

    def _private_inputs(self, backend, skip=None):
        """Does anything private count in the admission of a lease on this backend: a capacity report
        that is private (itself or through its session), or a granted lease that is? Then what admission
        says about it (a quota figure, RAM left to spare) is not quoted in a line that may be published."""
        cap = self.db.one("SELECT session_id, private FROM capacity WHERE backend=?", (backend,))
        if cap and (cap.get("private") or self._private_owner(session_id=cap["session_id"])):
            return True
        return any(g["id"] != skip and (g.get("private") or self._private_owner(session_id=g["session_id"], job_id=g["job_id"]))
                   for g in self.db.q("SELECT id, session_id, job_id, private FROM leases WHERE backend=? AND status='granted'",
                                      (backend,)))

    def _never_fits(self, l):
        """Why a Mac lease can never be granted under the caps as they are set now, or None."""
        if l["backend"] != "mac":
            return None
        st = self.settings()
        if st["max_cpu_cores"] and (l["cpu_cores"] or 0) > st["max_cpu_cores"]:
            return "asks for %g CPU cores, more than your cap of %d" % (l["cpu_cores"], st["max_cpu_cores"])
        if st["max_ram_gb"] and (l["ram_gb"] or 0) > st["max_ram_gb"]:
            return "asks for %.1f GB RAM, more than your cap of %g GB" % (l["ram_gb"], st["max_ram_gb"])
        if l["gpu"] and int(st["mac_gpu_slots"]) <= 0:
            return oslayer.words("Mac GPU jobs are switched off (your cap is 0)")
        return None

    def launch_mac_job(self, j):
        """Start resume_cmd as the leader of a new session and process group. That group is the one
        thing besides mlp.py's own pid that the guard may signal for this job (see _authority)."""
        if self._group_state(j["id"]) in ("alive", "unknown"):
            return False, "the process group of its previous launch is still running"
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            log = open(os.path.join(LOG_DIR, "job_%s.log" % j["id"]), "ab")
            s = self.session(j["session_id"], must=False) if j["session_id"] else None
            # Where the job was started: the launch directory recorded for the job itself (mlp.py sends
            # it), else its session's folder. If neither is on record, or the one that is has gone,
            # nothing is started: from another folder (it used to be the checkpoint folder, or the home
            # folder) a relative command finds no script, or a different one.
            cwd = j.get("cwd") or (s or {}).get("cwd")
            if not cwd:
                return False, ("no working directory is on record for it; start it once more from its project folder "
                               "(a current mlp.py records the folder)")
            if not os.path.isdir(cwd):
                return False, "its working directory no longer exists (%s)" % cwd
            env = dict(os.environ, MLP_JOB_ID=j["id"], MLP_SESSION_ID=j["session_id"] or "",
                       MLP_URL="http://127.0.0.1:%d" % PORT,
                       PATH=oslayer.job_path(HOME, os.environ.get("PATH")))
            env.pop("MLP_PUBLISH_TOKEN", None)      # (nobody's business but the coordinator's)
            p = oslayer.launch(j["resume_cmd"], cwd, env, log)
            started = proc_started(p.pid)
            self.children[p.pid] = p
            self.groups[j["id"]] = {"pgid": p.pid, "started": started, "child": p}
            self._self_pids.pop(j["id"], None)
            self.db.update("jobs", "id", j["id"], {"pid": p.pid, "pid_started": started, "pid_self": 0,
                                                   "process_db": self._process_db,
                                                   "launch_pgid": p.pid, "launch_started": started, "exited": 0, "linger_since": None,
                                                   "released": 0, "last_progress_at": now(),
                                                   "relaunches": int(j.get("relaunches") or 0) + 1})
            return True, "pid %d" % p.pid
        except Exception as e:  # noqa
            return False, str(e)

    @staticmethod
    def kaggle_target(cmd):
        """What a Kaggle job's resume_cmd points at: ("folder", path) for a notebook folder (pushed
        as it is), ("slug", "user/notebook") for a notebook that is pulled first, or (None, why).
        Accepts the bare folder or slug and the full `kaggle kernels push -p <folder>` command."""
        cmd = (cmd or "").strip()
        if cmd and os.path.isdir(os.path.expanduser(cmd)):
            return "folder", os.path.expanduser(cmd)
        try:
            parts = shlex.split(cmd)
        except ValueError:
            parts = cmd.split()
        explicit = False        # -p / --path names a folder: if it is missing that is an error, never a slug
        if parts[:3] == ["kaggle", "kernels", "push"]:
            parts = parts[3:]
            if parts and parts[0] in ("-p", "--path"):
                parts, explicit = parts[1:], True
            elif parts and parts[0].startswith("--path="):
                parts, explicit = [parts[0][7:]], True
        if len(parts) == 1 and os.path.isdir(os.path.expanduser(parts[0])):
            return "folder", os.path.expanduser(parts[0])
        if explicit:
            return None, "the notebook folder given with -p does not exist"
        if len(parts) == 1 and re.match(r"^[\w.-]+/[\w.-]+$", parts[0]):
            return "slug", parts[0]
        return None, ("resume_cmd must be a notebook folder that exists, a user/notebook slug or "
                      "`kaggle kernels push -p <folder>`")

    def kaggle_push(self, jid, gen=None):
        """Blocking: run `kaggle kernels push` for launch generation `gen` of the job (default: the one
        it has now). Called from a worker thread. -> (True, output) pushed; (False, why) failed;
        ("wait", why) not admitted any more (the Kaggle backend was switched off or the job's lease is
        no longer granted): the job goes back to waiting (kaggle_wait); (None, why) called off: the job is read again immediately before the push, after the pull
        (which can take two minutes), and is pushed only if it still waits for exactly this launch:
        resuming, wanted running, not cancelled, same generation. A push that went out is recorded
        (dispatched_gen), so a restart does not push it again."""
        j = self.job(jid)
        gen = int(j.get("launch_gen") or 0) if gen is None else int(gen)
        if not ALLOW_KAGGLE:
            return False, ("this is a test instance: the kaggle CLI is not called "
                           "(set MLP_ALLOW_KAGGLE=1 to really push)")
        kaggle = os.path.join(BASE, "venv", *(("Scripts", "kaggle.exe") if oslayer.WINDOWS else ("bin", "kaggle")))
        kind, target = self.kaggle_target(j["resume_cmd"])
        if kind is None:
            return False, target
        try:
            if kind == "slug":
                slug, target = target, os.path.join(RUN_DIR, "kaggle", jid)
                os.makedirs(target, exist_ok=True)
                r = subprocess.run([kaggle, "kernels", "pull", slug, "-p", target, "-m"],
                                   capture_output=True, text=True, timeout=120)
                if r.returncode != 0:
                    return False, (r.stderr or r.stdout).strip()[-300:]
            err = self.kaggle_own_output(target, slug if kind == "slug" else None)
            if err:
                return False, err
            j = self.job(jid, must=False)
            if j is None or j["state"] != "resuming" or j["desired"] != "running" or j["cancel_requested"] or \
                    int(j.get("launch_gen") or 0) != gen:
                return None, "called off: the job no longer waits for this push"
            why = self._kaggle_blocked(j)       # admission, once more: the pull can take two minutes
            if why:
                return "wait", why
            r = subprocess.run([kaggle, "kernels", "push", "-p", target], capture_output=True, text=True, timeout=180)
            if r.returncode == 0:
                # (last_progress_at: the launch is the notebook's first sign of life; check_silent counts from it)
                self.db.x("UPDATE jobs SET dispatched_gen=?, last_progress_at=?, relaunches=COALESCE(relaunches,0)+1 "
                          "WHERE id=? AND COALESCE(dispatched_gen,0) < ?", (gen, now(), jid, gen))
            return r.returncode == 0, (r.stdout + r.stderr).strip()[-300:]
        except FileNotFoundError:
            return False, "kaggle CLI not installed or not signed in"
        except Exception as e:  # noqa
            return False, str(e)

    @staticmethod
    def kaggle_own_output(folder, slug=None):
        """Before a re-push: list the notebook itself in `kernel_sources` of kernel-metadata.json, so
        Kaggle mounts the output of its previous version at /kaggle/input/<notebook>/ and mlp.py can
        restore the last checkpoint from there (the new run's /kaggle/working starts empty). -> None,
        or why the file could not be changed. A folder without the file is left to `kernels push`,
        which says so."""
        path = os.path.join(folder, "kernel-metadata.json")
        try:
            with open(path) as f:
                meta = json.load(f)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            return "kernel-metadata.json could not be read: %s" % e
        if not isinstance(meta, dict):
            return "kernel-metadata.json is not a JSON object"
        own = meta.get("id") or slug
        srcs = meta.get("kernel_sources") if isinstance(meta.get("kernel_sources"), list) else []
        if not isinstance(own, str) or not own or own in srcs:
            return None
        meta["kernel_sources"] = srcs + [own]
        try:
            tmp = path + ".mlp.tmp"
            with open(tmp, "w") as f:
                json.dump(meta, f, indent=2)
            os.replace(tmp, path)
        except OSError as e:
            return "kernel-metadata.json could not be written: %s" % e
        return None

    def _kaggle_blocked(self, j):
        """Why a Kaggle re-push that was admitted may not go out after all, or None."""
        if not self.settings()["backends"].get("kaggle", True):
            return "the Kaggle backend is switched off"
        if j.get("relaunch_lease"):
            l = self.db.one("SELECT status FROM leases WHERE id=?", (j["relaunch_lease"],))
            if l is None or l["status"] != "granted":
                return "its lease is no longer granted"
        return None

    def kaggle_wait(self, jid, gen, why):
        """A push found, right before it went out, that the job is not admitted any more: back in the
        line (relaunch_tick admits it again, or says why it cannot)."""
        j = self.job(jid, must=False)
        if j is None or j["state"] != "resuming" or j["desired"] != "running" or int(j.get("launch_gen") or 0) != int(gen):
            return
        self._relaunch_why[jid] = {"actor": "", "src": "claude", "key": None}
        self._job_update(j, {"relaunch_wait": 1})
        LOG.info("kaggle push of %s held back: %s", jid, why)

    def on_startup(self):
        """What only lived in memory is rebuilt from the DB when the coordinator starts: every live
        cloud job's control doc is pushed again (a change made just before the restart may never have
        reached the relay), and Kaggle jobs that were waiting for their re-push are queued again."""
        for j in self.db.q("SELECT id FROM jobs WHERE backend IN ('colab','kaggle') AND (state != 'finished' OR updated_at > ?) "
                           "AND archived_at IS NULL", (now() - 86400,)):
            self.relay_dirty.add(j["id"])
        # Final drain: cloud jobs that finished in the last 7 days, before finished jobs were drained, may
        # have left what they sent last at the relay. Once, at the first start of this version, they get a final
        # drain too (a drain that finds their lists empty ends it).
        if not self.db.kv_get("final_drain_marked", False):
            self.db.x("UPDATE jobs SET final_drain=1 WHERE state='finished' AND backend IN ('colab','kaggle') AND "
                      "COALESCE(ended_at, updated_at, 0) > ?", (now() - 7 * 86400,))
            self.db.kv_set("final_drain_marked", True)
        # A lease without a session (rows from before a session was required, or whose session row is
        # gone) is invisible to the reaper, which goes session by session: it would hold its slot for good.
        # (not the slot of a job that is still there: a relaunch of a job without a session holds one, see
        # _relaunch_admit; reap lets it go when the job has stopped)
        orphans = [l for l in self.db.q("SELECT * FROM leases WHERE status IN ('granted','queued') AND "
                                        "(COALESCE(session_id,'')='' OR session_id NOT IN (SELECT id FROM sessions))")
                   if not (l["job_id"] and self._lease_job_alive(l))]
        for l in orphans:
            self.release_lease(l["id"], why="no session")
        if orphans:     # (no session, so nothing says whether they were private: the line stays local)
            self.event("Released %d lease(s) that belonged to no session" % len(orphans), level="warn", private=True)
        # (not the ones whose push already went out before the restart: dispatched_gen has caught up. A
        # row from before generations were counted has neither number: it is queued as launch 1.)
        self.db.x("UPDATE jobs SET launch_gen=1 WHERE backend='kaggle' AND state='resuming' AND released=1 "
                  "AND COALESCE(launch_gen,0)=0")
        # jobs from before sizes were kept on the job: taken once from their newest lease row (one that says
        # anything: not a 0/0 relaunch slot, see _relaunch_admit)
        for j in self.db.q("SELECT id FROM jobs WHERE state != 'finished' AND archived_at IS NULL AND resources IS NULL"):
            last = next((l for l in self.db.q("SELECT * FROM leases WHERE job_id=? AND (status IN ('granted','queued') OR "
                                              "granted_at IS NOT NULL) ORDER BY created_at DESC, rowid DESC", (j["id"],))
                         if lease_sized(l)), None)
            if last:
                self.db.update("jobs", "id", j["id"], {"resources": dict(
                    {k: last[k] for k in ("cpu_cores", "ram_gb", "gpu", "vram_gb", "est_minutes")},
                    private=bool(last.get("private")), session_id=last["session_id"])})
        # They go through admission again (relaunch_tick), not straight into the queue: the backend
        # may be off now, or their GPU lease gone.
        for j in self.db.q("SELECT id FROM jobs WHERE backend='kaggle' AND state='resuming' AND released=1 "
                           "AND desired='running' AND resume_cmd IS NOT NULL AND archived_at IS NULL "
                           "AND COALESCE(dispatched_gen,0) < COALESCE(launch_gen,0)"):
            self.db.x("UPDATE jobs SET relaunch_wait=1, waiting_since=COALESCE(waiting_since, ?) WHERE id=?", (now(), j["id"]))
            self.relaunch_tick(only=j["id"])

    def release_job_leases(self, jid, why):
        """A job that no longer runs (exited, runtime released, crashed, cancelled) holds nothing."""
        for l in self.db.q("SELECT id FROM leases WHERE job_id=? AND status IN ('granted','queued')", (jid,)):
            self.release_lease(l["id"], why=why)

    def report_state(self, jid, b, via_relay=False):
        j = self.job(jid)
        if isinstance(b, str):
            b = {"state": b}
        if not isinstance(b, dict):
            raise ApiError(400, "expected a state name or an object with a state")
        st = b.get("state")
        if st not in JOB_STATES:
            raise ApiError(400, "state must be one of %s" % sorted(JOB_STATES))
        # a late report from an archived orphan is the job itself, alive after all: back on the board first
        j = lifecycle.revive(self, j, "reported its state again")
        if j["state"] == "finished":
            # finished is final: a duplicate 'finished' (mlp.py sends it twice) or a late report must
            # not repeat the event or reopen the job. A 'running' report reopens it only when it means
            # that the job was started again on this Mac: a local report (nothing the relay had
            # buffered), for a Mac job, and not from the very process that had finished it.
            again = st == "running" and not via_relay and j["backend"] == "mac"
            if again and b.get("pid") and j["pid"] and int(fnum(b["pid"], 0) or 0) == int(j["pid"]) and \
                    j.get("pid_started") is not None and proc_started(j["pid"]) == j["pid_started"]:
                again = False
            if not again:
                return self.control(j)
        if st == "finished" and not via_relay and b.get("wrapper") and j["backend"] == "mac" and \
                j["exited"] and j["state"] in ("paused", "needs_relaunch"):
            inferred = self._wrapper_exits.pop(jid, None)
            if not (inferred and j["state"] == "needs_relaunch" and j["desired"] == "running"
                    and not j["reason"] and not j["resume_owed"] and not j["cancel_requested"]
                    and inferred == (b.get("child_pid"), j["updated_at"]) and j["pid"] == b.get("child_pid")
                    and now() - j["updated_at"] < 30):
                # Cooperative checkpoints, holds and deliberate stops must survive the wrapper's exit.
                return self.control(j)
        r_stop = self._stops.get(jid)
        if st == "finished" and not via_relay and b.get("wrapper") and r_stop is not None and \
                r_stop["stage"] in ("term", "kill") and j.get("resume_owed") and j["desired"] == "running":
            # Stop then Resume on an `mlp run` job: wrapper's exit report must trigger the owed relaunch, not finish it
            if self._stop_gone(j, r_stop):
                self._stops_tick(False)
            else:
                self.db.update("jobs", "id", jid, {"last_progress_at": now()})
            return self.control(self.job(jid))
        if st in ("finished", "needs_relaunch") and not via_relay and r_stop is not None and r_stop.get("force_now") and \
                r_stop["stage"] in ("term", "kill") and j["reason"] == "user" and \
                j["desired"] == "paused" and not j["exited"]:
            # Wrapper (`mlp run`) saying "finished", or plain mlp.py saying "needs_relaunch" on immediate SIGTERM
            # during a user Stop / Stop after next save: land paused with RAM freed once the process/group is gone.
            if self._stop_gone(j, r_stop):
                self._stops.pop(jid, None)
                self._land_user_stop(j)
            else:
                self.db.update("jobs", "id", jid, {"last_progress_at": now()})
            return self.control(self.job(jid))
        j = self._heard(j, b, st)
        gone = bool(b.get("exited") or b.get("released"))
        if st == "paused" and gone and j["backend"] != "mac" and j["released"] and j["desired"] == "running" \
                and j["state"] in ("resuming", "needs_relaunch"):
            # the same release reported again (the relay delivers at least once): its relaunch is
            # already under way, a second one must not be started
            return self.control(j)
        f = {"state": st, "last_progress_at": now(), "reported": 1}
        note = None
        if b.get("pid") and not via_relay:
            f.update(self._pid_fields(j, b))
        if not via_relay and j["backend"] == "mac" and self.clean_cwd(b.get("cwd")):
            f["cwd"] = b["cwd"]         # an attaching process says where it was started: a relaunch runs there
        cloud = j["backend"] != "mac"
        # (a cloud job waiting to be relaunched: its new runtime read the control doc before the Resume
        # had reached the relay, holds at start and says 'paused' through the relay. That report used to
        # count as a new pause: desired went back to paused, was pushed to the relay, and the relaunched
        # job stopped again. A relayed report that is not the end of a runtime never takes a Resume back.)
        # (stopped_saved: mlp.py honouring "Stop after next save" reports paused + exited while desired is still
        # running: that is the user's own stop, not a pause overtaken by a Resume)
        stopped_saved = st == "paused" and bool(j["stop_after_epoch"]) and gone and b.get("reason") in (None, "user")
        if st == "paused" and j["desired"] == "running" and not stopped_saved and not j["cancel_requested"] and \
                not (cloud and b.get("reason") == "sleep") and \
                (j["state"] in ("resuming", "running") or
                 (cloud and via_relay and not gone and j["state"] == "needs_relaunch")):
            # stale: the job paused, but a resume arrived meanwhile; it will see desired=running next poll
            if b.get("exited") or b.get("released"):
                lf = self._linger_fields(j, b, f)
                self.db.update("jobs", "id", jid, dict(lf, exited=1, released=1 if b.get("released") else j["released"],
                                                       state="paused", paused_at=now()))
                if lf.get("linger_since") and b.get("process_alive") is True:
                    self._linger_flag(j)
                return self.request_resume(jid, actor="resume requested while it was stopping")
            self.db.update("jobs", "id", jid, {"last_progress_at": now()})
            return self.control(j)
        if st == "paused" and gone and j["cancel_requested"]:
            # Cancel wins over a paused+exited report (e.g. Cancel pressed right as Stop after next save fired)
            f.update({"state": "finished", "end_reason": "cancelled", "exited": 1,
                      "exit_after_save": 0, "stop_after_epoch": 0, "relaunch_wait": 0, "relaunch_lease": None})
            self.pending_kaggle.discard(jid)
            if not self._linger_fields(j, b, f).get("linger_since"):
                self.release_job_leases(jid, "job cancelled")
            note = "'%s' cancelled" % j["label"]
            st = "finished"
        elif st == "paused":
            f["paused_at"] = j["paused_at"] if j["state"] == "paused" else now()
            f["desired"] = "paused"
            if j["backend"] != "mac" and b.get("reason") == "sleep" and j["desired"] != "paused":
                # a cloud job paused itself because the Mac it needs is asleep/unseen: it resumes
                # by itself once the Mac is seen again, so don't turn this into a held pause
                f["desired"] = j["desired"] or "running"
            if b.get("reason") in PAUSE_REASONS and not (j["reason"] == "user"):
                f["reason"] = b["reason"]
            elif not j["reason"]:
                f["reason"] = "user"
            if b.get("exited"):
                f["exited"] = 1
            if b.get("released"):
                f["released"] = 1
                f["exited"] = 1
            if stopped_saved:
                f.update(reason="user", desired="paused", exit_after_save=0)
            if j["state"] != "paused":
                note = "'%s' is paused (%s)%s" % (j["label"], self.reason_words(f.get("reason", j["reason"])),
                                                  "; runtime released" if b.get("released") else
                                                  "; process saved and stopped" if b.get("exited") else "; saved")
                if stopped_saved:
                    note = "'%s' stopped after its save (RAM freed); Resume relaunches it from its last save." % j["label"]
        elif st == "running":
            restarted = j["state"] == "finished"    # same label + checkpoint dir started again
            f.update({"exited": 0, "released": 0, "running_since": now(), "relaunch_wait": 0, "linger_since": None})
            if j["desired"] == "paused" and not restarted:
                # a pause is still requested (the report was sent just before the process saw it, or a
                # relaunched process is attaching): keep the request, its reason and exit_after_save.
                # The process pauses at its next step and then reports 'paused'.
                f["state"] = "pausing"
            else:
                f.update({"reason": None, "exit_after_save": 0, "desired": "running"})
                if restarted:   # otherwise the old cancel/stop request would end the new run at once
                    # (and the finished run's last step is not what this one is expected to resume from)
                    f.update({"cancel_requested": 0, "stop_after_epoch": 0, "end_reason": None, "step": 0,
                              "fresh_pending": 0, "fresh_start": 0, "older_pending": 0, "accept_older": 0})
                if j["state"] != "running":
                    note = "'%s' is running" % j["label"]
        elif st == "finished":
            er = b.get("end_reason") if b.get("end_reason") in ("done", "cancelled", "failed", "stopped") else "done"
            f.update({"end_reason": er, "exited": 1})
            if er == "failed" and b.get("wrapper") is True and j["backend"] == "mac" and not via_relay:
                code = b.get("exit_code")
                stage = b.get("failure_stage")
                if type(code) is int and 1 <= code <= 255:
                    f["reason"] = "The command exited with code %d." % code
                elif isinstance(stage, str):
                    # Only established messages go into history. Never store raw
                    # exceptions, environment variables or command arguments here.
                    f["reason"] = {
                        "lease": "The launcher could not obtain a resource lease.",
                        "refused": "The requested resources were refused.",
                        "missing": "The executable could not be found.",
                        "permission": "Permission to start the command was denied.",
                        "spawn": "The command could not start.",
                    }.get(stage, "The launcher stopped before the command started.")
            self.pending_kaggle.discard(jid)
            if not self._linger_fields(j, b, f).get("linger_since"):
                self.release_job_leases(jid, "job finished")
            note = "'%s' finished (%s)" % (j["label"], er)
        elif st == "needs_relaunch":
            f["exited"] = 1
            note = "'%s' needs relaunch" % j["label"]
        if (st == "paused" and gone) or st == "finished":
            # its process has ended: a "Stop after next save" still on record must not stop the relaunch at once
            f["stop_after_epoch"] = 0
        if st == "running":
            self.resolve_flags(job_id=jid, rule="lingering")
        else:
            f.update(self._linger_fields(j, b, f))
        j = self._job_update(j, f, note)
        if f.get("linger_since") and b.get("process_alive") is True:
            self._linger_flag(j)
        if (st == "needs_relaunch" or (st == "paused" and gone)) and not f.get("linger_since"):
            self.release_job_leases(jid, "job stopped")      # its process or runtime is gone
        if st == "needs_relaunch" and j.get("resume_owed") and j["desired"] == "running" and j["backend"] == "mac":
            # the user pressed Resume after the guard's SIGTERM had been delivered: that Resume is
            # honoured now, with one relaunch (through admission, once this process has really exited)
            return self.request_resume(jid, actor="Resume was pressed while it was being force-stopped")
        if st == "paused" and gone and j["backend"] != "mac" and j["desired"] == "running" and \
                (self.mac_awake or not (j["needs_mac"] or self.settings()["pause_cloud_on_sleep"])):
            # a cloud job that paused itself while the Mac slept has now released its runtime, but the
            # Mac is awake again (the report was still in the relay's buffer when it woke) or the job
            # never had to wait for it: nothing will poll for "running" any more, so relaunch it now
            return self.request_resume(jid, actor=oslayer.words("its runtime was released while it waited for the Mac"))
        return self.control(j)

    def progress(self, jid, b, via_relay=False):
        j = self.job(jid)
        archived = bool(j.get("archived_at"))
        j = lifecycle.revive(self, j, "reported progress again")
        done = j["state"] == "finished"     # a late report: its numbers are kept, nothing else changes
        # A runtime previously known to have exited may send a fresh progress-only
        # report after the archive. Treat it just like a formerly silent worker.
        back = (archived or bool(j.get("presumed_gone"))) and not done
        if back:
            j = self._heard(j, b, b.get("state"), archived=archived)
        f = {"last_progress_at": now(), "reported": 1}
        for k in ("step", "total_steps"):
            if fnum(b.get(k)) is not None:
                f[k] = int(fnum(b[k]))
        for k in ("epoch", "last_checkpoint_at", "compute_s", "vram_pct"):
            if fnum(b.get(k)) is not None:
                f[k] = fnum(b[k])
        # A delayed launcher attachment must not take the place of an
        # already attached training process or reset its progress.
        if b.get("pid") and not via_relay and not done and not (b.get("wrapper") and j.get("pid_self")):
            f.update(self._pid_fields(j, b))
        hold = False
        if not done:
            rate = self._step_rate(j, f, via_relay)
            if rate:
                f["step_rate"] = rate
            here = not (b.get("exited") or b.get("released"))       # the reporting runtime or process is there
            if fnum(b.get("resumed_from_step")) is not None:
                hold = self._check_resume(j, int(fnum(b["resumed_from_step"])), present=here)
            held = hold or j.get("fresh_pending") or j.get("older_pending")
            if held and here and (j["exited"] or j["released"]) and b.get("state") not in ("finished", "needs_relaunch"):
                # A runtime that reports while its job is held is the one waiting for the user's word: it is
                # present, whatever the runtime before it left on record. Resume then answers it through the
                # control doc (fresh_start / accept_older) instead of launching a second one beside it.
                f.update(exited=0, released=0, relaunch_wait=0, waiting_since=None)
            if hold or (held and f.get("step") is not None and f["step"] < (j["step"] or 0)):
                # the last known step stays, also through the held process's own reports: it is what the
                # job is expected to resume from, until the user says that a fresh start (or the older
                # checkpoint) is wanted
                f.pop("step", None)
            elif (j.get("fresh_start") or j.get("accept_older")) and f.get("last_checkpoint_at", 0) > (j["last_checkpoint_at"] or 0):
                f.update(fresh_start=0, accept_older=0)     # it has a checkpoint of its own now
            if j["backend"] != "mac" and f.get("step") is not None and f["step"] != j["step"]:
                # the control doc at the relay carries expected_step, which a relaunched runtime reads:
                # refreshed when the step moves, at most every 10 minutes per job
                sent = self._doc_step.get(jid)
                if sent is None or now() - sent[1] > 600:
                    self._doc_step[jid] = (f["step"], now())
                    self.relay_dirty.add(jid)
        if f.get("last_checkpoint_at", 0) > (j["last_checkpoint_at"] or 0):
            # only a NEW checkpoint clears the "no checkpoint for 15 min" flag: mlp.py repeats the old
            # time in every report, which used to clear the flag 3 s after it was raised
            self.resolve_flags(job_id=jid, rule="checkpoint")
        # "Stop after next save" (stop_after_epoch): a genuinely NEW save has landed. mlp.py acts on it itself
        # (it reports paused + exited right after its save; report_state clears the request then; an older
        # mlp.py still stops at its epoch end), so only a Mac job that is not mlp.py is stopped from here.
        new_save = f.get("last_checkpoint_at") is not None and f["last_checkpoint_at"] > (j["last_checkpoint_at"] or 0)
        stop_saved = (not done and not hold and bool(j["stop_after_epoch"]) and new_save and j["backend"] == "mac"
                      and not (j.get("pid_self") or f.get("pid_self")) and j["state"] in ("running", "resuming")
                      and b.get("state") in (None, "running") and not b.get("exited") and not b.get("paused"))
        if stop_saved:
            f["stop_after_epoch"] = 0
        self.db.update("jobs", "id", jid, f)
        if isinstance(b.get("metrics"), dict):
            run = b.get("run") or j["label"]
            for name, value in b["metrics"].items():
                self.insert_metric({"session_id": j["session_id"], "tab_id": j["tab_id"], "job_id": jid,
                                    "run": run, "step": f.get("step", j["step"]), "name": name, "value": value,
                                    "source": "claude", "private": bool(b.get("private"))})
        if hold:
            # (its state was set by _check_resume; whatever this report says about running is void)
            self.changed()
            return self.control(self.job(jid))
        if stop_saved:
            # right after the save: a process group/pid the coordinator may signal is stopped cleanly (SIGTERM +
            # SIGCONT, RAM freed) and lands in paused (reason user, exited: _land_user_stop); a cooperative job
            # is asked to save and stop by whoever holds it
            if self._authority(self.job(jid))[0] is not None:
                self.request_stop(jid, reason="user")
            else:
                self.request_pause(jid, reason="user", exit_after_save=True)
            self.changed()
            return self.control(self.job(jid))
        if done:
            # No progress report changes a finished job: not its state, not the process on record. (A late
            # 'running' report from the process that had just been cancelled used to reopen the job here,
            # because the pid was dropped on the way to report_state.) Only POST /jobs/{id}/state running
            # from a new attachment starts a finished job again.
            self.changed()
            return self.control(self.job(jid))
        if f.get("vram_pct") and f["vram_pct"] > 90:
            self.flag("vram", "%s|vram" % jid, "VRAM above 90%% (%.0f%%) on '%s'" % (f["vram_pct"], j["label"]),
                      session_id=j["session_id"], job_id=jid, tab_id=j["tab_id"])
        if j["desired"] == "running" and not b.get("paused") and not b.get("state") and not b.get("exited") and not b.get("released") and \
                (j["state"] == "resuming" or (back and j["state"] == "needs_relaunch")):
            return self.report_state(jid, {"state": "running"}, via_relay=via_relay)
        if back and j["state"] == "paused" and j["desired"] == "paused" and not j["exited"] and \
                b.get("state") in (None, "running") and not b.get("paused"):
            # its pause was completed for it while it was silent, and it is still training: it pauses
            # when it reads its control state, and says so then
            self._job_update(j, {"state": "pausing"})
            return self.control(self.job(jid))
        new_flags = (b.get("released") and not j["released"]) or (b.get("exited") and not j["exited"])
        if b.get("state") in JOB_STATES and (b.get("state") != j["state"] or new_flags):
            # (the pid goes along: report_state needs it to tell which process is reporting)
            return self.report_state(jid, {k: b[k] for k in ("state", "reason", "exited", "released", "end_reason",
                                                             "pid", "self_pid", "process_alive") if k in b}, via_relay=via_relay)
        self.changed()
        return self.control(self.job(jid))

    def _step_rate(self, j, f, via_relay):
        """The job's recent speed in steps per second, from this report and the one before (a moving
        average), or None when the two say nothing about it. Seconds of compute when the job counts
        them (mlp.py does); else the time between two local reports (relayed ones arrive in batches)."""
        new, old = f.get("step"), j["step"]
        if new is None or old is None or new <= old:
            return None
        dt = None
        if f.get("compute_s") is not None and j["compute_s"] is not None and f["compute_s"] > j["compute_s"]:
            dt = f["compute_s"] - j["compute_s"]
        elif not via_relay and j["state"] == "running" and j["last_progress_at"]:
            dt = now() - j["last_progress_at"]
        if not dt or not 0.2 <= dt <= 900:
            return None
        inst = (new - old) / dt
        return inst if not j.get("step_rate") else 0.7 * j["step_rate"] + 0.3 * inst

    def _restore_floor(self, j):
        """The lowest step a relaunch may resume from without losing more than RESUME_LOSS_S of work at the
        job's recent rate (steps per second of compute, else the average over its whole compute time), or
        None when that is unknown. _check_resume holds a job below it; the control docs carry it as
        min_restore_step (min_restore_step), so that mlp.py holds before its first step by itself."""
        last = int(j["step"] or 0)
        if last <= 0:
            return None
        rate = j.get("step_rate") or (last / j["compute_s"] if (j["compute_s"] or 0) > 0 else None)
        if not rate or rate <= 0:
            return None
        return max(0, int(math.ceil(last - rate * RESUME_LOSS_S)))

    def min_restore_step(self, j):
        """The lowest checkpoint step the job may resume from without the user's OK (15 minutes of work
        at its rate, below the last known step), or None: unknown, or the user has already said yes to an
        older checkpoint (accept_older) or to a fresh start (fresh_start)."""
        if j.get("accept_older") or j.get("fresh_start"):
            return None
        return self._restore_floor(j)

    def _check_resume(self, j, at, present=True):
        """A job says which step it resumed from (mlp.py, in its first report after a restore). If that
        is far behind the last step the coordinator knew, the relaunch did not find the newest
        checkpoint (a Kaggle run that could not see its previous output starts at 0, or picks up an old
        file): an error flag, and the job is held until the user's Resume says that this is wanted.
        -> True: held; the report's step is not taken over (the last known step stays until then).
        present: the report comes from a runtime or process that is there (not its last word): it is
        marked present before it is held, so that Resume answers it instead of launching another one."""
        last = int(j["step"] or 0)
        if at < 0 or last <= 0 or at >= last:
            return False
        if at == 0 and j.get("fresh_start"):
            return False                # the user said it may start over
        rate = j.get("step_rate") or (last / j["compute_s"] if (j["compute_s"] or 0) > 0 else None)
        lost = (last - at) / rate if rate else None
        floor = self._restore_floor(j)  # (the same line as the control docs' min_restore_step, so both sides agree)
        if at != 0 and (floor is None or at >= floor):
            return False
        self.flag("resume", "%s|resume" % j["id"], "'%s' resumed from step %d, last known step %d%s" % (
            j["label"], at, last, " (about %d min of work lost)" % (lost / 60) if lost else ""),
            session_id=j["session_id"], job_id=j["id"], tab_id=j["tab_id"], cooldown=0, level="error")
        there = {"exited": 0, "released": 0, "relaunch_wait": 0} if present else {}
        if at != 0:
            # An older checkpoint than the one the job should have: held like the one below, until Resume
            # accepts it (request_resume sets accept_older and takes the older step over).
            if not j.get("older_pending") or j.get("older_step") != at:
                self._job_update(j, dict(there, state="paused", desired="paused", reason=OLDER_CHECKPOINT % (at, last, lost / 60),
                                         older_pending=1, older_step=at, accept_older=0, paused_at=now()),
                                 "'%s' resumed from an older checkpoint (step %d, last known step %d, about %d min of work "
                                 "lost): it is held instead of training on from there. Press Resume to continue from step %d"
                                 % (j["label"], at, last, lost / 60, at), level="error")
            return True
        # Nothing to resume from at all: the job is held (a current mlp.py waits by itself before its first
        # step; an older one pauses when it reads this) until Resume says that a fresh start is wanted.
        if not j.get("fresh_pending"):
            self._job_update(j, dict(there, state="paused", desired="paused", reason=NO_CHECKPOINT, fresh_pending=1,
                                     paused_at=now()),
                             "'%s' found no checkpoint to resume from (last known step %d): it is held instead of training "
                             "from step 0. Press Resume to start it fresh" % (j["label"], last), level="error")
        return True

    def _heard(self, j, b, st=None, archived=False):
        """A report from a job whose runtime or process had been taken to be gone because it was silent
        (check_silent). Unless the report itself says that it has stopped, it is evidently there: the
        'exited'/'released' marks set for it are taken back."""
        if not j.get("presumed_gone") and not archived:
            return j
        gone = bool(b.get("exited") or b.get("released")) or st in ("finished", "needs_relaunch")
        f = {"presumed_gone": 0}
        if not gone:
            f.update(exited=0, released=0)
        self.db.update("jobs", "id", j["id"], f)
        self.resolve_flags(job_id=j["id"], rule="silent")
        if not gone:
            self.event("'%s' is reporting again (it had been silent and was taken to be gone). A lease it held "
                       "was released then: request it again" % j["label"], level="warn", session_id=j["session_id"], tab_id=j["tab_id"],
                       private=bool(j["private"]), job_id=j["id"])
        return self.job(j["id"])

    def final_drained(self, jids):
        """A complete relay drain covered these jobs and found nothing for them: a finished job among them has
        nothing left at the relay and leaves the drain population."""
        for jid in jids:
            self.db.x("UPDATE jobs SET final_drain=0 WHERE id=? AND state='finished' AND final_drain=1", (jid,))

    def drain_pass(self, ok, jobs=None):
        """app.relay_drain: one pass over the relay buffers of the live cloud jobs has ended. ok: every
        page was fetched and applied; jobs: the ids it covered (None: every cloud job that is not
        finished). Two good ones in a row that covered a job, both after its last report, mean that
        everything it had sent has arrived (_silent_for). A pass that failed, or that could not run at
        all (no relay address, no publish token), proves nothing and clears what there was: old good
        passes are no evidence for the time since."""
        if not ok:
            self.drains_ok = 0
            return
        self._drains_ok += 1
        t = now()
        for jid in (jobs if jobs is not None else [j["id"] for j in self.active_jobs(cloud=True)]):
            self._drain_seen[jid] = (self._drain_seen.get(jid) or (0, 0))[1:] + (t,)

    def _drained_since(self, j):
        """Have two complete relay drains covered this cloud job since its last report, the newer one
        recently (drains run every minute)?"""
        seen = self._drain_seen.get(j["id"])
        return bool(self._drains_ok >= 2 and seen and seen[0] > (j["last_progress_at"] or 0)
                    and now() - seen[1] <= DRAIN_FRESH_S)

    def _expected(self, j):
        """Should something be reporting for this job right now?"""
        if j["state"] == "finished" or j.get("relaunch_wait"):
            return False
        if j["exited"] or j["released"]:
            # ...a Kaggle notebook that was pushed for the current launch should come up and report
            return (j["backend"] == "kaggle" and j["state"] == "resuming" and j["desired"] == "running"
                    and int(j.get("launch_gen") or 0) > 0 and j["id"] not in self.pending_kaggle
                    and int(j.get("dispatched_gen") or 0) == int(j.get("launch_gen") or 0))
        if j["state"] == "paused" and j["backend"] != "mac":
            return True         # paused with its runtime kept warm: mlp.py goes on polling (and reporting) every minute
        return j["state"] in ("running", "resuming", "pausing") or bool(j["cancel_requested"])

    def _silent_for(self, j, auto=True):
        """For how many seconds a job has said nothing, or None when its silence proves nothing:
        - a Mac job with a process on record (check_jobs looks at the process itself), and a Mac job
          without one while its session is still there (it runs the job by hand and may never report).
          "Still there" means not ended for what the coordinator does by itself; when the user cancels
          (auto=False), a session that has stopped sending heartbeats (stale) no longer counts either;
        - with auto (the coordinator acts by itself): while the Mac sleeps, and for a cloud job until
          two complete relay drains in a row have covered it since the last wake and since its last
          report (_drained_since), so that nothing it sent is still on its way. No relay, no drains:
          then nothing happens by itself.
        The silence counts from the last report, from the start or resume of the job, from the end of
        its session (Mac), and, with auto, from the coordinator's own start and the last wake (Mac)."""
        last = max(j["last_progress_at"] or 0, j["running_since"] or 0, j["created_at"] or 0)
        if j["backend"] == "mac":
            if j["pid"] or self._group_state(j["id"]) is not None:
                return None
            ses = self.session(j["session_id"], must=False) if j["session_id"] else None
            # (a session that has sent no heartbeat for a day is as good as ended: its job used to be
            # "running" for good, and to keep a tripped guard tripped)
            expired = ses is not None and ses["status"] == "stale" and now() - (ses["last_heartbeat"] or 0) > STALE_EXPIRE_S
            if ses is not None and ses["status"] != "ended" and (auto or ses["status"] != "stale") and not expired:
                return None
            if ses is not None:
                last = max(last, ses["ended_at"] or 0)
        else:
            # A cloud job is started once its lease is granted: while it only has a queued one, its
            # session is doing what it should (waiting), and its silence means nothing. With a granted
            # one the silence counts from the grant. (A Kaggle re-push counts from the push, see kaggle_push.)
            held = self.db.q("SELECT status, granted_at FROM leases WHERE job_id=? AND status IN ('granted','queued')", (j["id"],))
            granted = [l["granted_at"] or 0 for l in held if l["status"] == "granted"]
            if held and not granted:
                return None
            last = max([last] + granted)
        if auto:
            if not self.mac_awake or (j["backend"] != "mac" and not self._drained_since(j)):
                return None
            last = max(last, self.started_at, (self.last_wake_at or 0) if j["backend"] == "mac" else 0)
        return now() - last

    def check_silent(self):
        """A cloud job that should be running and has sent nothing for 10 minutes has lost its runtime
        (Colab disconnected, a Kaggle session that ran out or crashed): nothing would ever confirm a
        Pause, a Resume or a Cancel for it, and it would hold its lease for good. It is marked
        needs_relaunch (exited, released), flagged, and its leases are released; Resume then relaunches
        it. A Pause that was waiting for it completes (paused, released), a Cancel finishes. The same
        for a Mac job without a pid whose session has ended. If such a job reports after all, the
        marks are taken back (_heard)."""
        for j in self.active_jobs():
            if not self._expected(j):
                continue
            quiet = self._silent_for(j)
            # (a notebook that was just pushed has to be queued, started and set up by Kaggle first)
            pushed = j["backend"] == "kaggle" and j["state"] == "resuming" and (j["exited"] or j["released"])
            if quiet is None or quiet < (KAGGLE_FIRST_REPORT_S if pushed else SILENT_S):
                continue
            cloud = j["backend"] != "mac"
            what = "runtime" if cloud else "process"
            said = "has sent nothing for %d min" % (quiet / 60)
            f = {"exited": 1, "presumed_gone": 1, "relaunch_wait": 0, "relaunch_lease": None}
            if cloud:
                f["released"] = 1
            self.pending_kaggle.discard(j["id"])
            self._relaunch_why.pop(j["id"], None)
            if j["cancel_requested"]:
                self._job_update(j, dict(f, state="finished", end_reason="cancelled", resume_owed=0),
                                 "'%s' cancelled (it %s, so its %s is taken to be gone)" % (j["label"], said, what))
                self.release_job_leases(j["id"], "job cancelled")
            elif j["state"] == "paused":
                # paused with its runtime kept warm, and the runtime has died meanwhile: whoever holds it
                # paused still does; the next Resume relaunches it, and its lease is free for others
                self._job_update(j, f, "'%s' is paused and %s: its runtime is taken to be gone. Resume relaunches it"
                                 % (j["label"], said), level="warn")
                self.release_job_leases(j["id"], "job stopped")
            elif j["desired"] == "paused":
                self._job_update(j, dict(f, state="paused", paused_at=now()),
                                 "'%s' marked paused (%s); it %s, so its %s is taken to be gone"
                                 % (j["label"], self.reason_words(j["reason"]), said, what))
                self.release_job_leases(j["id"], "job stopped")
            else:
                msg = "'%s' %s: its %s seems to be gone. Resume relaunches it" % (j["label"], said, what)
                self._job_update(j, dict(f, state="needs_relaunch"), msg, level="warn")
                self.flag("silent", "%s|silent" % j["id"], msg, session_id=j["session_id"], job_id=j["id"],
                          tab_id=j["tab_id"], cooldown=0)
                self.release_job_leases(j["id"], "job stopped")

    def stop_after_epoch(self, jid):
        """"Stop after next save" (the stop_after_epoch column and command kind keep their old name for older
        clients). mlp.py pauses itself right after its next checkpoint lands and exits (state paused, reason user,
        exited: RAM freed, Resume relaunches it); any other Mac job is stopped by the coordinator as soon as it
        reports a newer last_checkpoint_at (progress)."""
        j = self.job(jid)
        self._refuse_archived(j)
        j = self._job_update(j, {"stop_after_epoch": 1}, "'%s' will stop after its next save" % j["label"], source="user")
        self.outbox(j["session_id"], "command", {"kind": "stop_after_epoch", "job_id": jid, "at": now()})
        return self.control(j)

    def stop_after_save(self, jid):
        return self.stop_after_epoch(jid)

    def cancel(self, jid):
        j = self.job(jid)
        if j["state"] == "finished":
            return self.control(j)
        self._refuse_archived(j)
        self.pending_kaggle.discard(jid)
        quiet = self._silent_for(j, auto=False)
        if j["exited"] or j["released"] or j["state"] == "needs_relaunch" or self._proc_stopped(j) or self.reporterless(j) \
                or (quiet is not None and quiet >= SILENT_S):
            # no process (or nothing that ever reported, or nothing that has said a word for 10 minutes)
            # that could confirm: finished at once, as pause/resume do for such jobs; its session is told
            # through the command below (and a cloud job that is there after all gets 410 from the relay)
            if not self._lingering(j):      # (a process that stays after it exited keeps it until it has gone: check_jobs)
                self.release_job_leases(jid, "job cancelled")     # same as a job that reports 'finished'
            j = self._job_update(j, {"state": "finished", "end_reason": "cancelled", "cancel_requested": 1,
                                     "relaunch_wait": 0, "relaunch_lease": None, "resume_owed": 0},
                                 "'%s' cancelled" % j["label"], source="user")
            self._relaunch_why.pop(jid, None)
        else:
            if jid in self._frozen:         # (a frozen process can neither save nor exit: it is continued and told to end)
                self.request_stop(jid)
                j = self.job(jid)
            j = self._job_update(j, {"cancel_requested": 1, "desired": "running" if j["state"] == "running" else j["desired"],
                                     "resume_owed": 0},
                                 "Cancelling '%s' (it will save and stop)" % j["label"], source="user")
        self.outbox(j["session_id"], "command", {"kind": "cancel", "job_id": jid, "at": now()})
        return self.control(j)

    def pause_all(self):
        n = 0
        # (archived orphans are left exactly as they are: lifecycle.py)
        for j in self.db.q("SELECT id FROM jobs WHERE state IN ('running','resuming','pausing','paused','needs_relaunch') "
                           "AND archived_at IS NULL"):
            self.request_pause(j["id"], "user")
            n += 1
        return {"ok": True, "jobs": n}

    def resume_all(self):
        n = 0
        for j in self.db.q("SELECT id FROM jobs WHERE state IN ('paused','pausing','needs_relaunch') AND archived_at IS NULL"):
            self.request_resume(j["id"])
            n += 1
        return {"ok": True, "jobs": n}

    def check_jobs(self):
        """Detect Mac job processes that died without saying so."""
        self._wrapper_exits = {jid: entry for jid, entry in self._wrapper_exits.items() if now() - entry[1] < 30}
        # The leader of a group this coordinator started is reaped here, once no member of the group is
        # left (see _group_state): not before, or its pid could be reused while the group lives.
        groups = {jid: self._group_state(jid) for jid in list(self.groups)}
        self._linger_tick()
        for j in self.active_jobs(cloud=False):
            if j["exited"] or j["state"] in ("needs_relaunch",):
                continue
            if j["state"] == "resuming" and now() - (j["updated_at"] or 0) < 60 and not j.get("resume_owed"):
                continue
            if groups.get(j["id"]) in ("alive", "unknown"):
                # 90 s fallback: if a job is still stuck in 'pausing' without confirming, freeze it so it stops burning CPU
                if j["state"] == "pausing" and j["desired"] == "paused" and j["id"] not in self._frozen and \
                        not j["exit_after_save"] and now() - (j["updated_at"] or 0) >= PAUSING_FREEZE_S:
                    kind, pid, started = self._authority(j)
                    if kind is not None and self._freeze_job(j, kind, pid, started):
                        self._job_update(j, {"state": "paused", "paused_at": now()},
                                         "'%s' did not confirm pause within %d s; frozen in place (checkpoint pending)"
                                         % (j["label"], PAUSING_FREEZE_S), level="warn")
                continue                    # a member of its group still runs (and holds its memory)
            if j["state"] == "pausing" and j["desired"] == "paused" and j["id"] not in self._frozen and \
                    not j["exit_after_save"] and self._alive(j) is True and now() - (j["updated_at"] or 0) >= PAUSING_FREEZE_S:
                kind, pid, started = self._authority(j)
                if kind is not None and self._freeze_job(j, kind, pid, started, extra_pids=job_descendants(pid) if kind == "pid" else ()):
                    self._job_update(j, {"state": "paused", "paused_at": now()},
                                     "'%s' did not confirm pause within %d s; frozen in place (checkpoint pending)"
                                     % (j["label"], PAUSING_FREEZE_S), level="warn")
                    continue
            if self._alive(j) is False:     # verifiably gone; a process that cannot be inspected is left alone
                if (self._stops.get(j["id"]) or {}).get("force_now") and j["reason"] == "user" and j["desired"] == "paused":
                    self._stops.pop(j["id"], None)      # the user's Stop, seen here before _stops_tick saw it
                    self._land_user_stop(j)
                    continue
                self._frozen.pop(j["id"], None)
                ck = j["last_checkpoint_at"]
                age = "%d min ago" % ((now() - ck) / 60) if ck else "never"
                owed = j.get("resume_owed") and j["desired"] == "running"
                stopped = self._job_update(j, {"state": "needs_relaunch", "exited": 1},
                                 "'%s' stopped unexpectedly (process gone); last checkpoint %s. %s"
                                 % (j["label"], age, "It is relaunched: Resume was pressed while it was being force-stopped."
                                    if owed else "Resume relaunches it."), level="warn")
                if j.get("managed_command") and j["pid"] and not owed and j["state"] == "running":
                    self._wrapper_exits[j["id"]] = (j["pid"], stopped["updated_at"])
                self.release_job_leases(j["id"], "job stopped")
                if owed:
                    self.request_resume(j["id"], actor="Resume was pressed while it was being force-stopped")
        self.check_silent()

    # ------------------------------------------------------------------ sleep / wake
    def on_sleep(self):
        self.heat_release_all(oslayer.words("the Mac is going to sleep"))     # nothing sleeps stopped, and jobs save at full speed
        if not self.mac_awake:
            return []
        self.mac_awake = False
        self.drains_ok = 0
        self._asleep_mono = oslayer.awake_clock()
        waiting = []
        for j in self.active_jobs(cloud=False):
            if j["state"] in ("running", "resuming"):
                self.request_pause(j["id"], "sleep")
                waiting.append(j["id"])
        if self.settings()["pause_cloud_on_sleep"]:
            for j in self.active_jobs(cloud=True):
                if j["state"] in ("running", "resuming"):
                    self.request_pause(j["id"], "sleep")
        for j in self.active_jobs(cloud=True):
            if j["needs_mac"] or self.settings()["pause_cloud_on_sleep"]:
                self.relay_dirty.add(j["id"])
        # (the line that may be published counts publishable jobs only; the total goes into a private line)
        shown = len(self._publishable(waiting))
        self.event(oslayer.words("Mac is going to sleep: paused %d Mac job(s)") % shown)
        if shown != len(waiting):
            self.event(oslayer.words("Mac is going to sleep: paused %d Mac job(s) in all, %d of them private") % (len(waiting), len(waiting) - shown),
                       private=True)
        return waiting

    def _publishable(self, job_ids):
        """Those of the jobs that the public snapshot would show (not private themselves or through
        their session or tab, see _PUB_J)."""
        pub = {r["id"] for r in self.db.q(_PUB_J)}
        return [i for i in job_ids if i in pub]

    def finish_sleep(self, waiting):
        for jid in waiting:
            j = self.job(jid, must=False)
            if j and j["state"] == "pausing":
                self._job_update(j, {"state": "paused", "paused_at": now()},
                                 "'%s' marked paused for sleep (it had not confirmed its checkpoint yet)" % j["label"])

    def check_awake(self):
        """Self-heal for a missed wake notification. Called from the 2 s loop: the monotonic clock
        stands still while the Mac sleeps, so 60 s of it with mac_awake still false means the Mac has
        been up and running that long (or never went to sleep after all). Run the wake path."""
        if not self.mac_awake and oslayer.awake_clock() - self._asleep_mono > 60:
            self.on_wake(oslayer.words("no wake notification, but the Mac has been awake for a minute"))

    def on_wake(self, why="wake"):
        self.last_wake_at = now()
        self.db.kv_set("last_wake_at", self.last_wake_at)
        was_asleep = not self.mac_awake
        self.mac_awake = True
        self.drains_ok = 0              # what the cloud jobs sent meanwhile has yet to be fetched
        self.fans = None                # a reading from before the sleep says nothing now; the fan limit's clocks start again
        self._heat.update(above=None, below=None, atlimit=None, nodata=None, suspended=False, stepped=now(), paused_at=now(),
                          resumed=now())
        # a job the guard is waiting for (or force-stopping) had no time to react while the Mac slept:
        # its waits, which are wall-clock times, start again
        for r in self._stops.values():
            r["asked_at"] = now()
            if r["at"] is not None:
                r["at"] = now()
        woken = []
        for j in self.db.q("SELECT id FROM jobs WHERE state IN ('paused','pausing') AND reason='sleep' AND archived_at IS NULL"):
            self.request_resume(j["id"], actor=oslayer.words("Mac woke up"))
            woken.append(j["id"])
        n = len(woken)
        for j in self.active_jobs(cloud=True):
            self.relay_dirty.add(j["id"])
        if was_asleep or n:
            shown = len(self._publishable(woken))
            self.event(oslayer.words("Mac woke up (%s): resumed %d sleep-paused job(s); user-paused jobs stay paused") % (why, shown))
            if shown != n:
                self.event(oslayer.words("Mac woke up (%s): resumed %d sleep-paused job(s) in all, %d of them private") % (why, n, n - shown),
                           private=True)
        self.changed()
        return n

    # ------------------------------------------------------------------ leases + scheduler
    def request_lease(self, b):
        sid = b.get("session_id")
        if not sid:     # a lease lives on its session's heartbeats: without one nothing would ever release it
            raise ApiError(400, "session_id is required")
        if self.session(sid)["status"] == "ended":
            raise ApiError(409, "session %s has ended" % sid)
        backend = b.get("backend") or "mac"
        if backend not in ("mac", "colab", "kaggle"):
            raise ApiError(400, "backend must be mac, colab or kaggle")
        if b.get("job_id"):
            j = self.job(b["job_id"])
            if j["session_id"] != sid:
                raise ApiError(400, "job %s does not belong to session %s" % (b["job_id"], sid))
            if j["state"] == "finished":        # nothing runs any more: the lease would be held for good
                raise ApiError(400, "job %s has finished" % b["job_id"])
            if j["backend"] != backend:
                raise ApiError(400, "job %s runs on %s, not on %s" % (b["job_id"], j["backend"], backend))
        size = {}
        for k in ("cpu_cores", "ram_gb", "vram_gb", "est_minutes"):
            v = b.get(k)
            if v is None:
                size[k] = None if k == "est_minutes" else 0
                continue
            try:
                size[k] = float(v) if isinstance(v, (int, float, str)) and not isinstance(v, bool) else float("nan")
            except ValueError:
                size[k] = float("nan")
            if not math.isfinite(size[k]) or size[k] < 0:    # a negative size would make room for others
                raise ApiError(400, "%s must be a finite number >= 0" % k)
        lid = new_id("l")
        row = {"id": lid, "session_id": sid, "job_id": b.get("job_id"), "backend": backend,
               "cpu_cores": size["cpu_cores"], "ram_gb": size["ram_gb"],
               "gpu": bool(b.get("gpu")), "vram_gb": size["vram_gb"],
               "est_minutes": size["est_minutes"], "status": "queued", "reason": "waiting",
               "private": bool(b.get("private")), "created_at": now()}
        if row["job_id"]:
            # Only a valid request from its own session can revive the job.
            lifecycle.revive(self, j, "got a lease request from its session")
            pid = b.get("waiter_pid")
            if j.get("managed_command") and type(pid) is int and 1 < pid <= 2147483647:
                # The waiter can be inspected for liveness only. It never grants signal authority.
                row.update(waiter_pid=pid, waiter_started=proc_started(pid), claim_required=b.get("claim_required") is True)
        st = self.settings()
        if not st["backends"].get(backend, True):
            row.update(status="refused", reason="%s is switched off in settings" % backend)
        elif backend == "mac":
            total = self.mac["ram_total_gb"]
            if row["ram_gb"] + st["ram_headroom_gb"] > total:
                row.update(status="refused", reason=oslayer.words("needs %.1f GB + %.0f GB headroom but the Mac has %.0f GB")
                           % (row["ram_gb"], st["ram_headroom_gb"], total))
            elif row["cpu_cores"] > self.mac["cores"]:
                row.update(status="refused", reason=oslayer.words("asks for more cores than the Mac has"))
            elif self._never_fits(row):
                row.update(status="refused", reason=self._never_fits(row))
                self._lease_local[lid] = True       # (it quotes a cap: its line stays on the Mac)
        self.db.insert("leases", row)
        if row["job_id"] and row["status"] != "refused":
            # kept on the job: a relaunch asks for the same again, also after housekeeping has deleted this row
            self.db.update("jobs", "id", row["job_id"], {"resources": dict(
                {k: row[k] for k in ("cpu_cores", "ram_gb", "gpu", "vram_gb", "est_minutes", "private")}, session_id=sid)})
        if row["status"] == "refused":
            self.event("Lease refused: %s" % row["reason"], level="warn", session_id=sid,
                       private=row["private"] or bool(self._lease_local.get(lid)), job_id=row["job_id"])
        else:
            self.schedule()
        l = self.db.one("SELECT * FROM leases WHERE id=?", (lid,))
        out = {"lease_id": lid, "status": l["status"], "reason": l["reason"]}
        if l.get("claim_required"):
            out["claim_required"] = True
        if l["status"] == "queued":
            out["position"] = next((q["position"] for q in self.queue() if q["id"] == lid), None)
        return out

    def claim_lease(self, lid, b):
        """Confirm a Mac launch just before spawn. A queued poll never claims
        anything. Only the original waiter can confirm, and retrying a lost
        response does not allocate another lease or update the claim time."""
        l = self.db.one("SELECT * FROM leases WHERE id=?", (lid,))
        if l is None:
            raise ApiError(404, "unknown lease")
        if (not l.get("claim_required") or type(b.get("waiter_pid")) is not int or
                any(l[k] != b.get(k) for k in ("waiter_pid", "session_id", "job_id"))):
            raise ApiError(409, "not the waiting launcher for this lease")
        if l["status"] != "granted":
            return {"status": l["status"], "reason": l["reason"]}
        j = self.job(l["job_id"])
        if j["state"] == "finished" or j["cancel_requested"] or j.get("archived_at"):
            return {"status":"cancelled"}
        if j["desired"] != "running" or j["state"] != "running":
            return {"status":"queued", "reason":"paused while waiting"}
        if proc_state(l["waiter_pid"], l["waiter_started"]) == "dead":
            raise ApiError(409, "the original launcher exited")
        if l["claimed_at"] is None:
            self.db.update("leases", "id", lid, {"claimed_at": now()})
        return {"status":"granted", "claimed":True}

    def release_lease(self, lid, why="released"):
        l = self.db.one("SELECT * FROM leases WHERE id=?", (lid,))
        if l is None:
            raise ApiError(404, "unknown lease")
        if l["status"] in ("granted", "queued"):
            self._lease_local.pop(lid, None)
            self.db.update("leases", "id", lid, {"status": "released", "released_at": now(), "reason": why})
            self.outbox(l["session_id"], "lease_change", {"lease_id": lid, "status": "released", "reason": why, "at": now()})
            self.schedule()
            self.changed()
        return {"ok": True}

    def queue(self, db=None):
        rows = (db or self.db).q("""SELECT l.*, COALESCE(s.priority, 2) AS priority, s.name AS session_name
                            FROM leases l LEFT JOIN sessions s ON s.id = l.session_id
                            WHERE l.status='queued' ORDER BY COALESCE(s.priority, 2), l.created_at""")
        for i, r in enumerate(rows):
            r["position"] = i + 1
            r["waiting_since"] = r["created_at"]        # (a queued lease has waited since it was asked for)
        return rows

    def _promised_gb(self, g, inspect=True):
        """RAM a granted Mac lease still stands for beyond what the Mac's free memory already shows:
        what its job has not allocated yet. With a process that can be measured, the lease's ram_gb
        minus the RSS of the job's process tree, for as long as the lease is held. Without one, all of
        it until the lease is released: a report from the job says that it is alive, not that it has
        allocated what it asked for. (There used to be a cap of 30 minutes, and then a rule "10 minutes
        after the job's first report"; after either, the same RAM was promised to a second lease while
        the first job could still allocate its own.) What is measured is the private memory footprint of the
        job's processes (USS where that cannot be read), not their RSS: pages several workers share (a dataset
        they all map) count once in free memory but would be credited once per worker (_job_rss_gb)."""
        ram = g["ram_gb"] or 0
        if ram <= 0:
            return 0.0
        j = self.job(g["job_id"], must=False) if inspect and g.get("job_id") else None
        if j is not None:
            rss = self._job_rss_gb(j)
            if rss is not None:
                return max(0.0, ram - rss)
        return ram

    def _job_rss_gb(self, j):
        """Memory that is the job's own, in GB, summed over the process group the coordinator started for it,
        or over its verified process with all its children: each process's private memory footprint
        (proc_footprint, what Activity Monitor shows), or, where that cannot be read and USS can, its unique
        set size. RSS is not used: three workers that map one 8 GB dataset show 24 GB of RSS for 8 GB of
        pages, and crediting that against the reservation promised the same RAM twice. (macOS lets no process
        read another one's USS, so the footprint is what is measured on a Mac.) None when there is no process
        to measure, or when neither can be read for any one of them: then nothing is credited (the whole
        reservation stays charged). Measured at most every 5 s per job (this runs for every queued lease on
        every scheduling round)."""
        hit = self._rss.get(j["id"])
        if hit and now() - hit[0] < 5:
            return hit[1]
        gb = None
        try:
            g = self.groups.get(j["id"])
            if g is not None and self._group_state(j["id"]) == "alive":
                procs = [psutil.Process(p) for p in group_members(g["pgid"]) or []]
            elif j["backend"] == "mac" and j["pid"] and self._alive(j) is True:
                p = psutil.Process(j["pid"])
                procs = [p] + p.children(recursive=True)
            else:
                procs = None
            if procs is not None:
                total = 0
                for p in procs:
                    own = proc_footprint(p.pid)
                    if own is None:
                        try:
                            own = p.memory_full_info().uss
                        except psutil.NoSuchProcess:
                            continue            # exited meanwhile: it holds nothing any more
                    total += own
                gb = total / 1073741824.0
        except (psutil.Error, OSError, AttributeError):     # (AccessDenied, or no USS on this system: nothing credited)
            gb = None
        self._rss[j["id"]] = (now(), gb)
        return gb

    def _can_grant(self, l, granted, caps=None):
        """caps: capacity reports to judge by, {backend: data or None}, instead of the stored ones (the
        public snapshot words a queued lease's reason from publishable inputs only; then no process is
        inspected either, and the fan limit and the caps, which are local matters, are left out)."""
        return self._admit(l, granted, caps)[:2]

    def _admit(self, l, granted, caps=None):
        """-> (fits, why, local). local: `why` quotes the fan limit or one of the user's caps."""
        ok, why = self._admit_(l, granted, caps)
        return ok, why, isinstance(why, _Local)

    def _admit_(self, l, granted, caps=None):
        st = self.settings()
        b = l["backend"]
        if not st["backends"].get(b, True):
            return False, "%s is switched off" % b
        mine = [g for g in granted if g["backend"] == b]
        if b == "mac":
            if self.guard["status"] == "tripped":
                return False, "swap/RAM guard is active: %s" % self.guard["reason"]
            cores = sum(g["cpu_cores"] or 0 for g in mine)
            if caps is None:
                if self.heat["status"] == "over":
                    return False, _Local("fans over your limit")
                n = int(st["max_mac_jobs"])
                if n and len(mine) >= n:        # granted Mac leases, whatever their size
                    return False, _Local(self._mac_jobs_words(n))
                if st["max_cpu_cores"] and cores + (l["cpu_cores"] or 0) > st["max_cpu_cores"]:
                    return False, _Local("waiting for CPU cores (%g of your cap of %d in use)" % (cores, st["max_cpu_cores"]))
                held = sum(g["ram_gb"] or 0 for g in mine)
                if st["max_ram_gb"] and held + (l["ram_gb"] or 0) > st["max_ram_gb"]:
                    return False, _Local("waiting for RAM (%.1f of your cap of %g GB leased)" % (held, st["max_ram_gb"]))
            if cores + (l["cpu_cores"] or 0) > self.mac["cores"]:
                return False, "waiting for CPU cores (%g of %d in use)" % (cores, self.mac["cores"])
            # RAM that granted leases stand for and their jobs have not allocated yet
            promised = sum(self._promised_gb(g, inspect=caps is None) for g in mine)
            free_after = self.mac["ram_available_gb"] - promised - (l["ram_gb"] or 0)
            if free_after < st["ram_headroom_gb"]:
                return False, "would leave %.1f GB free, under the %.0f GB headroom" % (free_after, st["ram_headroom_gb"])
            if l["gpu"] and sum(1 for g in mine if g["gpu"]) >= int(st["mac_gpu_slots"]):
                return False, oslayer.words("Mac GPU is in use by another session")
            return True, "fits with %.1f GB to spare" % free_after
        if not l["gpu"]:
            return True, "granted"
        if caps is None:
            cap = (self.db.one("SELECT data FROM capacity WHERE backend=?", (b,)) or {}).get("data") or {}
        else:
            cap = caps.get(b) or {}
        name = {"kaggle": "Kaggle", "colab": "Colab"}.get(b, b)
        gpus = [g for g in mine if g["gpu"]]
        left_h = fnum(cap.get("weekly_quota_left_h"))    # reported by sessions: may be a string
        if b == "kaggle" and left_h is not None:
            need_h = (l["est_minutes"] or 60) / 60.0
            # What the granted GPU leases still expect to use is spoken for. A lease that was already
            # running when the quota was reported has used part of its estimate; that part is off the
            # reported number already.
            seen = fnum(cap.get("reported_at"), 0) or 0
            reserved = sum(max(0.0, (g["est_minutes"] or 60) / 60.0 - max(0.0, seen - (g["granted_at"] or seen)) / 3600.0)
                           for g in gpus)
            if left_h - reserved < need_h:
                return False, "Kaggle weekly GPU quota too low (%.1f h left%s)" % (
                    left_h, ", %.1f h of it reserved by granted leases" % reserved if reserved else "")
        slots = fnum(cap.get("gpu_count"))      # None: not reported = unknown, no limit. 0: there is no GPU.
        if slots is not None and slots <= 0:
            return False, "no %s GPU is reported (gpu_count 0)" % name
        if slots is not None and len(gpus) >= int(slots):
            return False, "all reported %s GPUs are leased" % name
        return True, "granted"

    def schedule(self):
        granted = [l for l in self.db.q("SELECT * FROM leases WHERE status='granted'")
                   if not lifecycle.retire_dead_waiter(self, l)]
        blocked = set()
        for l in self.queue():
            if lifecycle.retire_dead_waiter(self, l):
                continue
            if l["job_id"]:
                job = self.db.one("SELECT desired, state FROM jobs WHERE id=?", (l["job_id"],))
                # Keep the original queue position while paused. Only requests
                # eligible to run participate in priority and head-of-line blocking.
                if job and (job["desired"] == "paused" or job["state"] in ("paused", "pausing")):
                    if l["reason"] != "paused while waiting":
                        self.db.update("leases", "id", l["id"], {"reason": "paused while waiting"})
                        self.changed()
                    continue
                if l["reason"] == "paused while waiting":
                    self.db.update("leases", "id", l["id"], {"reason": "waiting"})
                    l["reason"] = "waiting"
                    self.changed()
            if l["backend"] in blocked:   # strict priority-then-age per backend: no overtaking
                continue
            never = self._never_fits(l)
            if never:
                # a cap was lowered while it waited: it can never be granted now, and would hold up
                # everything behind it (no overtaking)
                self._lease_local[l["id"]] = True
                self.db.update("leases", "id", l["id"], {"status": "refused", "reason": never, "released_at": now()})
                self.outbox(l["session_id"], "lease_change", {"lease_id": l["id"], "status": "refused", "reason": never, "at": now()})
                self.event("Lease refused: %s" % never, level="warn", session_id=l["session_id"], private=True, job_id=l["job_id"])
                continue
            ok, why, local = self._admit(l, granted)
            if ok:
                self._lease_local.pop(l["id"], None)
                # (how much room is left says something about every lease that counted: not quoted in a
                # line that may be published when one of them, or the capacity report, is private)
                shown = "" if self._private_inputs(l["backend"], skip=l["id"]) else " (%s)" % why
                self.db.update("leases", "id", l["id"], {"status": "granted", "granted_at": now(), "reason": why})
                l.update(status="granted", granted_at=now())
                granted.append(l)
                self.outbox(l["session_id"], "lease_change", {"lease_id": l["id"], "status": "granted",
                                                              "backend": l["backend"], "at": now()})
                self.event("Lease granted to %s on %s%s" % (l.get("session_name") or l["session_id"] or "a relaunched job",
                                                            l["backend"], shown),
                           session_id=l["session_id"], private=bool(l.get("private")), job_id=l["job_id"])
            else:
                blocked.add(l["backend"])
                if local:
                    self._lease_local[l["id"]] = True
                else:
                    self._lease_local.pop(l["id"], None)
                if l["reason"] != why:
                    self.db.update("leases", "id", l["id"], {"reason": str(why)})
                    self.changed()
        self.relaunch_tick()            # a Mac relaunch that was waiting for this

    def _lease_job_alive(self, l):
        """A granted lease is kept while its job is alive, whatever its session's heartbeats say: the
        job reported progress within the last 2 minutes, or its process (verified by pid and creation
        time) exists; a job paused in memory does not report, but still holds what was leased. The lease
        goes when the job finishes, exits, crashes, is stopped or cancelled (release_job_leases)."""
        if not l["job_id"]:
            return False
        j = self.job(l["job_id"], must=False)
        if j is not None and j.get("relaunch_wait") and j.get("relaunch_lease") == l["id"] and j["state"] == "resuming":
            return True         # asked for by the coordinator for a relaunch that waits for exactly this lease
        if l["status"] != "granted":
            return False
        if j is not None and j["backend"] == "kaggle" and j["state"] == "resuming" and j["desired"] == "running" and \
                j.get("relaunch_lease") == l["id"] and (int(j.get("dispatched_gen") or 0) < int(j.get("launch_gen") or 0)
                                                        or now() - (j["last_progress_at"] or 0) < KAGGLE_FIRST_REPORT_S):
            return True         # its re-push is queued or under way, or went out and the notebook is starting
        if j is not None and self._lingering(j):
            return True         # it said it exited, but its process still holds the memory (a notebook kernel)
        if j is None or j["state"] in ("finished", "needs_relaunch") or j["exited"] or j["released"]:
            return False
        if j["backend"] != "mac":
            # A cloud runtime has no process the Mac could look at: its grant goes only when the same per-job relay
            # evidence that check_silent uses says that it is gone (two complete drains that covered it since its
            # last report, and 10 minutes of silence), never because its session went stale or a drain failed.
            quiet = self._silent_for(j)
            return not j.get("presumed_gone") and not (self._expected(j) and quiet is not None and quiet >= SILENT_S)
        if now() - (j["last_progress_at"] or 0) < JOB_ALIVE_S:
            return True
        if self._group_state(j["id"]) in ("alive", "unknown"):
            return True
        # a process that cannot be inspected (unknown) is not dead: its lease is not released on that
        return j.get("pid_started") is not None and self._liveness(j) in ("alive", "unknown")

    def reap(self):
        """Release leases of sessions that missed heartbeats for 2 min (not right after wake), except
        granted leases whose job is still alive (see _lease_job_alive)."""
        if not self.mac_awake or now() - self.last_wake_at < self.settings()["wake_grace_s"]:
            return
        cutoff = now() - HEARTBEAT_TIMEOUT_S
        # the slot a relaunched job without a session holds (_relaunch_admit) goes when that job has stopped
        for l in self.db.q("SELECT * FROM leases WHERE status IN ('granted','queued') AND COALESCE(job_id,'') != '' AND "
                           "(COALESCE(session_id,'')='' OR session_id NOT IN (SELECT id FROM sessions))"):
            if not self._lease_job_alive(l):
                self.release_lease(l["id"], why="its job has stopped")
        # an ended session's leases that stayed with a running job (end_session) go when that job has
        # stopped or gone quiet
        for l in self.db.q("SELECT l.* FROM leases l JOIN sessions s ON s.id = l.session_id "
                           "WHERE s.status='ended' AND l.status IN ('granted','queued')"):
            if not self._lease_job_alive(l):
                self.release_lease(l["id"], why="session ended and its job has stopped")
        # stale sessions too: one can ask for a lease without ever sending a heartbeat again
        for s in self.db.q("SELECT * FROM sessions WHERE last_heartbeat < ? AND (status='active' OR "
                           "(status='stale' AND EXISTS (SELECT 1 FROM leases WHERE session_id=sessions.id "
                           "AND status IN ('granted','queued'))))", (cutoff,)):
            held = self.db.q("SELECT id, status, job_id, private FROM leases WHERE session_id=? AND status IN ('granted','queued')",
                             (s["id"],))
            due = [l for l in held if not self._lease_job_alive(l)]
            if s["status"] == "stale" and not due:
                continue                    # nothing new to say: no event every 10 s while a job keeps its lease
            self.db.update("sessions", "id", s["id"], {"status": "stale"})
            for l in due:
                self.release_lease(l["id"], why="no heartbeat for 2 min")
            # the line that may be published counts publishable leases only; the rest get a private line
            hid = {l["id"] for l in held if l.get("private") or self._private_owner(job_id=l["job_id"])}
            words = lambda rel, kept: "released %d lease(s)%s" % (  # noqa
                rel, "; kept %d held by a job that is still running" % kept if kept else "")
            n_due, n_kept = len([l for l in due if l["id"] not in hid]), len([l for l in held if l not in due and l["id"] not in hid])
            self.event("Session '%s' missed heartbeats for 2 min; %s" % (s["name"], words(n_due, n_kept)),
                       level="warn", session_id=s["id"])
            if hid:
                self.event("Session '%s' missed heartbeats for 2 min; private leases: %s" % (
                    s["name"], words(len(due) - n_due, len(held) - len(due) - n_kept)), level="warn", session_id=s["id"], private=True)
        # jobs left behind by agents that are gone: archived (reversibly) once nothing of theirs runs and nobody
        # has touched them for long; at most every lifecycle.ARCHIVE_EVERY_S (lifecycle.archive_tick)
        lifecycle.archive_tick(self)

    # ------------------------------------------------------------------ housekeeping
    def housekeeping(self, force=False):
        """Retention, at most once per HOUSEKEEPING_EVERY_S (called at startup and from the slow loop):
        delivered outbox rows, released/refused leases and resolved flags older than their limits are
        deleted, and so are in-memory flag cooldown entries that have run out. Events and metrics are
        never deleted. Returns the rows deleted per table, or None when it is not due yet."""
        t = now()
        if not force and t - self._housekept_at < HOUSEKEEPING_EVERY_S:
            return None
        self._housekept_at = t
        # Retire long-disconnected, empty sessions without deleting their tabs, history or inbox.
        # An agent can reconnect by heartbeat. Preserve the session's actual last contact time.
        self.db.x("UPDATE sessions SET status='ended',ended_at=last_heartbeat "
                  "WHERE status='stale' AND last_heartbeat<? "
                  "AND NOT EXISTS (SELECT 1 FROM jobs WHERE session_id=sessions.id "
                  "AND state!='finished' AND archived_at IS NULL) "
                  "AND NOT EXISTS (SELECT 1 FROM leases WHERE session_id=sessions.id AND status IN ('granted','queued')) "
                  "AND NOT EXISTS (SELECT 1 FROM outbox WHERE session_id=sessions.id AND kind='note' "
                  "AND delivered_at IS NULL)", (t - STALE_EXPIRE_S,))
        self.db.x("UPDATE flags SET resolved_at=? WHERE resolved_at IS NULL AND rule IN "
                  "('checkpoint','unconfirmed','silent') AND job_id IN (SELECT id FROM jobs WHERE state='finished')", (t,))
        day = 86400.0
        n = {}
        for table, where, keep_days in (
                ("outbox", "delivered_at IS NOT NULL AND delivered_at < ?", OUTBOX_KEEP_DAYS),
                ("leases", "status IN ('released','refused') AND COALESCE(released_at, created_at) < ?", LEASE_KEEP_DAYS),
                ("flags", "resolved_at IS NOT NULL AND resolved_at < ?", FLAG_KEEP_DAYS),
                ("quarantine", "created_at < ?", QUARANTINE_KEEP_DAYS)):
            with self.db.lock:
                self.db.x("DELETE FROM %s WHERE %s" % (table, where), (t - keep_days * day,))
                n[table] = self.db.one("SELECT changes() AS n")["n"]
        # ...and what was never fetched, once nobody is left to fetch it: the session ended or stopped
        # sending heartbeats more than OUTBOX_KEEP_DAYS ago
        cut = t - OUTBOX_KEEP_DAYS * day
        with self.db.lock:
            self.db.x("DELETE FROM outbox WHERE delivered_at IS NULL AND created_at < ? AND "
                      "session_id IN (SELECT id FROM sessions WHERE "
                      "(status='ended' AND COALESCE(ended_at, last_heartbeat, 0) < ?) OR "
                      "(status='stale' AND COALESCE(last_heartbeat, 0) < ?))", (cut, cut, cut))
            n["outbox"] += self.db.one("SELECT changes() AS n")["n"]
        self._lease_local = {k: v for k, v in self._lease_local.items()
                             if self.db.one("SELECT 1 AS x FROM leases WHERE id=? AND status IN ('queued','refused')", (k,))}
        for key in [k for k, hit in list(self._doc_step.items()) if t - hit[1] > day]:
            self._doc_step.pop(key, None)
        for key in [k for k, at in list(self._flag_last.items()) if t - at > FLAG_COOLDOWN_MAX_S]:
            self._flag_last.pop(key, None)
        for key in [k for k, hit in list(self._rss.items()) if t - hit[0] > 60]:
            self._rss.pop(key, None)
        if any(n.values()):
            LOG.info("housekeeping deleted %s", n)
            self.changed()
        return n

    # ------------------------------------------------------------------ guard
    def guard_tick(self, sample):
        self.mac = sample
        ts = sample.get("ts") or now()
        if self.mac_history and ts - self.mac_history[-1][0] > 15:
            self.mac_history = ()     # don't connect a line across sleep or downtime
        fan = max((f["rpm"] for f in self.mac_view().get("fans") or []), default=None)
        point = (ts, sample.get("cpu_pct"), sample.get("gpu_pct"), sample.get("ram_used_pct"), fan)
        self.mac_history = (*self.mac_history[-59:], point)
        st = self.settings()
        g = self.guard
        g["mode"], g["headroom_gb"] = st["guard_mode"], st["ram_headroom_gb"]
        g["free_gb"] = sample["ram_available_gb"]
        sw = sample["swap_used_mb"]
        if g["swap_baseline_mb"] is None:
            g["swap_baseline_mb"] = self.db.kv_get("swap_baseline_mb", None)
            if g["swap_baseline_mb"] is None or sw < g["swap_baseline_mb"]:
                g["swap_baseline_mb"] = sw
        if sw < g["swap_baseline_mb"]:
            g["swap_baseline_mb"] = sw          # swap shrank: tighten the baseline
            self.db.kv_set("swap_baseline_mb", sw)
        reasons, watch = [], []
        if sample["ram_available_gb"] < st["ram_headroom_gb"]:
            reasons.append("only %.1f GB free, under the %.0f GB headroom" % (sample["ram_available_gb"], st["ram_headroom_gb"]))
        elif sample["ram_available_gb"] < st["ram_headroom_gb"] * 1.25:
            watch.append("free RAM close to the headroom")
        if st["guard_mode"] == "strict" and sw > 0:
            reasons.append("swap in use (%.0f MB)" % sw)
        elif st["guard_mode"] == "growth" and sw > g["swap_baseline_mb"] + st["swap_growth_mb"]:
            reasons.append("swap grew by %.0f MB" % (sw - g["swap_baseline_mb"]))
        if sample["pressure"] == "critical":
            reasons.append("memory pressure critical")
        elif sample["pressure"] == "warn":
            watch.append("memory pressure elevated")
        prev = g["status"]
        bad = bool(reasons)
        ram_short = sample["ram_available_gb"] < st["ram_headroom_gb"]
        # Hysteresis: one odd sample neither trips the guard nor ends a trip. It trips after
        # guard_trip_samples bad samples in a row. A trip that was about free RAM ends only after
        # guard_clear_samples samples in a row with free RAM >= headroom + margin (otherwise it flaps
        # around the headroom, granting and refusing leases); a swap/pressure trip ends with its cause.
        self._guard_bad = self._guard_bad + 1 if bad else 0
        if prev == "tripped":
            self._guard_ram = self._guard_ram or ram_short
            roomy = sample["ram_available_gb"] >= st["ram_headroom_gb"] + self.guard_clear_margin_gb
            self._guard_good = self._guard_good + 1 if (not bad and roomy) else 0
            tripped = bad or (self._guard_ram and self._guard_good < self.guard_clear_samples)
        else:
            tripped = self._guard_bad >= self.guard_trip_samples
            self._guard_ram, self._guard_good = tripped and ram_short, 0
        if tripped and not bad:
            watch = ["waiting for free RAM to stay above %.0f GB" % (st["ram_headroom_gb"] + self.guard_clear_margin_gb)]
        g["status"] = "tripped" if tripped else ("watch" if (watch or reasons) else "ok")
        g["reason"] = "; ".join(reasons or watch)
        if g["status"] != prev:
            self.event("Swap/RAM guard: %s%s" % (g["status"], (" (%s)" % g["reason"]) if g["reason"] else ""),
                       level="warn" if g["status"] == "tripped" else "info")
            if prev == "tripped":
                self._guard_asked.clear()       # the next trip starts afresh
                self._target = None
                self._owed_resumes()            # Resumes pressed during the trip are carried out now
                self._stops_revoke()            # requests not yet enforced are withdrawn, not forgotten
                self.schedule()
        if self._owed and not tripped and not bad:
            self._owed_resumes()                # (also the ones a restart found in the database)
        self._stops_tick(tripped and bad)       # every stop request is followed up on every sample
        if tripped and bad:                     # act only on a sample that is itself bad
            self._guard_act(reasons, sw)

    def _owed_resumes(self):
        """Carry out the Resumes that were pressed while the guard needed their job stopped
        (request_resume). The guard is no longer tripped. A job that has stopped meanwhile is relaunched
        through the usual admission; one that has had its SIGTERM and is still exiting is relaunched
        once it is gone (the older meaning of resume_owed, with desired = running)."""
        self._owed = False
        for j in self.db.q("SELECT id FROM jobs WHERE resume_owed=1 AND desired='paused' AND state != 'finished' "
                           "AND archived_at IS NULL"):
            self.db.update("jobs", "id", j["id"], {"resume_owed": 0})
            r = self._stops.get(j["id"])
            if r is not None and r["stage"] not in ("term", "kill"):
                self._stops.pop(j["id"], None)      # withdrawn here, by the Resume
            try:
                self.request_resume(j["id"], actor="memory is free again; Resume was pressed during the guard trip")
            except ApiError:
                pass

    def _guard_act(self, reasons, sw):
        g = self.guard
        grew = g["mode"] == "growth" and any(r.startswith("swap grew") for r in reasons)
        if self._target:
            jid = self._target
            r = self._stops.get(jid)
            if r is not None and r["stage"] != "coop":
                # That job has its grace period, or is being force-stopped (_stops_tick). While that is
                # under way it stays the target: the growth is NOT accepted as the new baseline before it
                # is really gone, and no other job is asked.
                return
            # gone, resumed, or a job that may not be force-stopped (it is not asked again during this trip)
            j = self.job(jid, must=False)
            if r is not None and r.get("told") and j is not None and self._coop_running(j) and \
                    now() - r["asked_at"] < GUARD_GRACE_S:
                return      # its session was told only just now: one job at a time here too
            gone = r is None and (j is None or j["state"] == "finished" or self._gone(j))
            self._target = None
            if gone and grew:
                g["swap_baseline_mb"] = sw   # acted on this growth; only new growth trips again
                self.db.kv_set("swap_baseline_mb", sw)
            # one at a time: this tick's sample may predate the memory that job frees when it exits,
            # so pick the next job (if still tripped) from a fresh sample on the next tick
            return
        forcing = [jid for jid, r in self._stops.items() if r["stage"] in ("term", "kill")]
        if forcing:
            # a job from an earlier trip has had its SIGTERM and is still being followed up: it is this
            # trip's target too. It is not asked again (that would restart its deadlines) and nobody
            # else is asked before it is gone.
            self._target = forcing[0]
            self._guard_asked.add(forcing[0])
            return
        # Each job is asked once per trip (a job that ignores the request, e.g. one the user paused that
        # is stuck in a long step, used to be chosen again and again while another job kept running).
        # First kind: jobs with a live process, which can be watched and, if need be, force-stopped.
        # (a job that said it exited while its process stays, a notebook kernel, still holds its memory: _lingering)
        jobs = [j for j in self.active_jobs(cloud=False) if not j["exited"] or self._lingering(j)]
        # ...and so does a group the coordinator started whose leader has exited while a member runs on
        mac = [j for j in jobs if j["state"] in ("running", "resuming", "pausing", "paused") and
               (self._alive(j) is True or self._group_state(j["id"]) == "alive")]
        # A Mac job with no verified process (most jobs a session runs by hand are registered without a
        # pid) can't be watched or signalled, but it holds memory all the same: it is asked too, and its
        # session is told at once to stop it (_stop_tell).
        coop = [j for j in jobs if self._unverified(j)]
        cands = [j for j in mac + coop if j["id"] not in self._guard_asked]
        # A frozen job with no resume_cmd cannot be auto-relaunched after SIGTERM: flag it instead of killing it
        filtered = []
        for j in cands:
            if j["id"] in self._frozen and not j.get("resume_cmd"):
                self._guard_asked.add(j["id"])
                self.flag("frozen_no_resume", "%s|frozen_no_resume" % j["id"],
                          "'%s' is frozen and holds RAM while memory is tight, but has no resume command so the guard "
                          "did not kill it; Stop or Resume it yourself" % j["label"],
                          session_id=j["session_id"], job_id=j["id"], tab_id=j["tab_id"], cooldown=300)
                continue
            filtered.append(j)
        cands = filtered
        if not cands:
            if grew and not mac and not any(self._coop_running(j) for j in jobs):
                # no Mac job (left) to stop, so this growth isn't something the guard can act on.
                # Accept it as the new baseline; otherwise the guard stays tripped until reboot (swap
                # doesn't shrink) and every Mac lease is refused. New growth still trips again. While an
                # asked job is still running the baseline stays: its memory has not been freed. That goes
                # for a job without a pid as well, until its session says it has stopped.
                g["swap_baseline_mb"] = sw
                self.db.kv_set("swap_baseline_mb", sw)
            return
        pri = {s["id"]: s["priority"] for s in self.db.q("SELECT id, priority FROM sessions")}
        cands.sort(key=lambda j: (-(pri.get(j["session_id"]) or 2), -(j["created_at"] or 0)))
        t = cands[0]
        self.request_pause(t["id"], "guard", exit_after_save=True)
        j = self.job(t["id"])
        r = self._stop_open(j, prev=t)
        self._target = t["id"]
        self._guard_asked.add(t["id"])
        tell = r["kind"] is None and self._alive(j) is not True     # nothing to wait for and nothing to signal
        g["last_action"] = "asked '%s' to save and stop to free memory (%s)%s" % (
            t["label"], "; ".join(reasons), "; it has no process on record, so its session was told to stop it" if tell else "")
        g["last_action_at"] = now()
        self.event("Guard " + g["last_action"], level="warn", session_id=t["session_id"], tab_id=t["tab_id"],
                   private=bool(t["private"]), job_id=t["id"])
        if tell:
            self._stop_tell(j, r, unconfirmed=self.reporterless(t))

    def _unverified(self, j):
        """A Mac job that may be running although no process can be verified for it (no pid on record,
        or one that cannot be inspected): a cooperative candidate for the guard. Not one that waits for
        its relaunch (nothing runs), and not a paused one."""
        return (j["backend"] == "mac" and not j["exited"] and j["state"] in ("running", "resuming", "pausing")
                and not j.get("relaunch_wait") and self._alive(j) is None and self._group_state(j["id"]) is None)

    def _coop_running(self, j):
        """Does a Mac job without a verified process still count as running? Yes until something says
        it stopped: its state is running/resuming/pausing, or the guard marked it paused itself (a job
        that had never reported, see request_pause) and neither the job nor its session has confirmed."""
        r = self._stops.get(j["id"])
        running = self._unverified(j) or bool(
            r and r.get("unconfirmed") and j["backend"] == "mac" and j["state"] == "paused"
            and not j["exited"] and not j.get("reported") and self._alive(j) is None)
        if not running or not self._session_quiet(j):
            return running
        # Its session sends no heartbeats any more (or has ended): nothing will ever say that the job
        # stopped. It counts only while a stop request for it is under COOP_QUIET_S old (the session may
        # come back and fetch it); after that the guard stops waiting for it (_stops_tick).
        return bool(r and r["stage"] == "coop" and not r.get("given_up") and now() - r["asked_at"] < COOP_QUIET_S)

    def _session_quiet(self, j):
        """Nobody is there who could be told about the job, or confirm anything for it: its session is
        stale (no heartbeats) or ended, or the job has no session at all (it used to count as "not
        quiet", and a job without a pid and without a session kept a tripped guard tripped for good)."""
        s = self.session(j["session_id"], must=False) if j["session_id"] else None
        return s is None or s["status"] != "active"

    def _nobody_there(self, j):
        """A Mac job with no process on record whose session has gone quiet: nothing can confirm a
        Pause, and nothing can be told to stop it."""
        return (j["backend"] == "mac" and not j["pid"] and self._group_state(j["id"]) is None
                and self._session_quiet(j))

    def _guard_note(self, j, action, level="warn"):
        self.guard["last_action"] = action
        self.guard["last_action_at"] = now()
        self.event("Guard " + action, level=level, session_id=j["session_id"], tab_id=j["tab_id"],
                   private=bool(j["private"]) or j.get("reason") == "heat", job_id=j["id"])

    # One stop request per job. The guard asks a job to save and stop (exit_after_save) and opens a
    # record: the job id, a generation (jobs.stop_gen, counted up for every request) and the exact
    # process the coordinator may signal for it at that moment (_authority). Both deadlines belong to
    # that one record: SIGTERM GUARD_GRACE_S after the request (mlp.py saves at its next step and exits
    # on SIGTERM), SIGKILL GUARD_TERM_GRACE_S after the SIGTERM. A record ends when the process is
    # gone, on Resume or when the job is no longer asked to stop; when another process attaches, a new
    # request with a full grace period replaces it. Every other process is cooperative only.
    def _stop_open(self, j, prev=None):
        gen = int(j.get("stop_gen") or 0) + 1
        self.db.update("jobs", "id", j["id"], {"stop_gen": gen})
        kind, pid, started = self._authority(j)
        was = prev["prev"] if prev and "prev" in prev else {"desired": (prev or j)["desired"] or "running"}
        self._stops[j["id"]] = {"gen": gen, "asked_at": now(), "stage": "asked", "at": None, "kind": kind,
                                "pid": pid, "started": started, "prev": was}
        return self._stops[j["id"]]

    def _stop_gone(self, j, r):
        """The process this request was made for is verifiably gone."""
        if r["kind"] == "group":        # every member of the group, not just its leader
            return self._group_state(j["id"]) in (None, "dead")
        # (a job that said it exited while its process stays, a notebook kernel, has not stopped: _lingering)
        if r["kind"] == "pid":
            return (bool(j["exited"]) and not self._lingering(j)) or proc_state(r["pid"], r["started"]) == "dead"
        return (bool(j["exited"]) and not self._lingering(j)) or self._liveness(j) == "dead"

    def _stops_tick(self, act):
        """Follow up every stop request on every sample, also when the trip has ended meanwhile (a job
        that has had its SIGTERM is followed to the end). `act`: the guard is tripped and this sample
        is itself bad; only then does a grace period that has run out lead to a SIGTERM."""
        for jid, r in list(self._stops.items()):
            j = self.job(jid, must=False)
            if j is None or j["state"] == "finished":
                self._stops.pop(jid, None)
                continue
            asked = bool(j["exit_after_save"]) and j["desired"] == "paused" and int(j.get("stop_gen") or 0) == r["gen"]
            same = self._authority(j) == (r["kind"], r["pid"], r["started"])
            if self._stop_gone(j, r):
                self._stops.pop(jid, None)
                if asked and not same and not j["exited"] and self._liveness(j) == "alive":
                    self._stop_open(j, prev=r)      # another process has attached meanwhile: see below
                elif r.get("force_now") and not j["exited"] and j["reason"] == "user" and j["desired"] == "paused":
                    self._land_user_stop(j)         # the user's Stop (or Stop after next save): paused, RAM freed
                elif r["stage"] in ("term", "kill") and not j["exited"]:
                    # it went without a last report: as for any Mac job whose process is gone (check_jobs)
                    ck = j["last_checkpoint_at"]
                    age = "%d min ago" % ((now() - ck) / 60) if ck else "never"
                    owed = j.get("resume_owed") and j["desired"] == "running"
                    who_stopped = "stopped" if r.get("force_now") else "was force-stopped by the guard"
                    self._job_update(j, {"state": "needs_relaunch", "exited": 1, "stop_after_epoch": 0},
                                     "'%s' %s (process gone); last checkpoint %s. %s"
                                     % (j["label"], who_stopped, age, "It is relaunched: Resume was pressed meanwhile." if owed
                                        else "It is relaunched when memory is free: Resume was pressed meanwhile."
                                        if j.get("resume_owed") else "Resume relaunches it."), level="warn")
                    self.release_job_leases(jid, "job stopped")
                    if owed:
                        self.request_resume(jid, actor="Resume was pressed while it was stopping")
                continue
            if not asked:
                # Resume, or the job is no longer asked to save and stop: the request and both its
                # deadlines are void. Nothing more is sent.
                self._stops.pop(jid, None)
                continue
            if not same:
                # Another process attached to the job (or the pid on record changed): the deadlines were
                # the old process's. The job is still asked to stop, so this is a new request, with a
                # full grace period, for the process that is there now.
                self._stop_open(j, prev=r)
                continue
            if r["stage"] == "asked":
                grace = 0 if r.get("force_now") else GUARD_GRACE_S
                if (not act and not r.get("force_now")) or now() - r["asked_at"] < grace:
                    continue                    # give it time to save and exit
                if r["kind"] is None:
                    self._stop_coop(j, r, None)
                    continue
                sent, what = self._signal_job(jid, r, SIGTERM)
                if sent:
                    r.update(stage="term", at=now())
                    tgrace = STOP_TERM_GRACE_S if r.get("force_now") else GUARD_TERM_GRACE_S
                    kernel = (" (it had reported exiting, but its process stayed alive, e.g. a notebook kernel: this ends that "
                              "process, the kernel)" if self._lingering(j) else "")
                    if r.get("force_now"):
                        self.event("Sent SIGTERM to %s for '%s'; SIGKILL follows in %d s if still running"
                                   % (what, j["label"], tgrace), level="info", session_id=j["session_id"],
                                   tab_id=j["tab_id"], private=bool(j["private"]), job_id=jid)
                    else:
                        self._guard_note(j, "force-stopped '%s' (no response to the save request): sent SIGTERM to %s%s; "
                                            "SIGKILL follows if it is still running in %d s" % (j["label"], what, kernel, tgrace))
                else:
                    self._stop_coop(j, r, "still running %d s after being asked (not force-stopped: %s)" % (grace, what))
            elif r["stage"] == "term":
                tgrace = STOP_TERM_GRACE_S if r.get("force_now") else GUARD_TERM_GRACE_S
                if now() - r["at"] < tgrace:
                    continue
                sent, what = self._signal_job(jid, r, SIGKILL)
                if sent:
                    r.update(stage="kill", at=now())
                    self._guard_note(j, "force-stopped '%s' (no response to the save request): still running %d s "
                                        "after SIGTERM, sent SIGKILL to %s" % (j["label"], tgrace, what))
                else:
                    self._stop_coop(j, r, "it is still running (not force-stopped: %s)" % what)
            elif r["stage"] == "kill" and now() - r["at"] >= GUARD_KILL_WAIT_S:
                self._stop_coop(j, r, "it is still running (not force-stopped: it is still there %d s after SIGKILL)"
                                % GUARD_KILL_WAIT_S)
            elif r["stage"] == "coop" and not r.get("given_up") and self._nobody_there(j) and \
                    now() - r["asked_at"] >= COOP_QUIET_S:
                # Its session was told to stop it and has been quiet for 10 minutes since: the job is
                # "unconfirmed". The guard stops counting it as running (_coop_running), so swap growth
                # can be accepted and the trip can end; it used to stay tripped until the job was cancelled.
                r["given_up"] = True
                self.flag("unconfirmed", "%s|unconfirmed" % jid,
                          "'%s' was asked to stop by the swap/RAM guard, but %s and nothing "
                          "confirmed that it stopped; it may still be running" % (
                              j["label"], "its session has gone quiet" if self.session(j["session_id"], must=False)
                              else "it has no session that could be told"),
                          session_id=j["session_id"], job_id=jid, tab_id=j["tab_id"], cooldown=0)

    def _land_user_stop(self, j):
        """A user-initiated Stop (request_stop, also from "Stop after next save") has ended the job's process:
        it is paused (reason user, exited) with its RAM and leases free, and Resume relaunches it from its last
        save. If Cancel was requested meanwhile, Cancel wins and finishes the job."""
        self._frozen.pop(j["id"], None)
        if j["cancel_requested"]:
            self._job_update(j, {"state": "finished", "end_reason": "cancelled", "exited": 1,
                                 "exit_after_save": 0, "stop_after_epoch": 0, "relaunch_wait": 0, "relaunch_lease": None},
                             "'%s' cancelled" % j["label"], source="user")
            self.release_job_leases(j["id"], "job cancelled")
            return
        self._job_update(j, {"state": "paused", "desired": "paused", "reason": "user", "exited": 1, "paused_at": now(),
                             "exit_after_save": 0, "stop_after_epoch": 0, "relaunch_wait": 0, "relaunch_lease": None},
                         "'%s' stopped (RAM freed); Resume relaunches it from its last save." % j["label"], source="user")
        self.release_job_leases(j["id"], "job stopped")

    def _stop_coop(self, j, r, why):
        """Nothing (more) can be sent for this request: stop waiting on signals. Said once;
        the record stays (stage coop) so it is not said again. why=None: the job's process is neither of
        the two kinds that may be signalled, so its session is asked to stop it."""
        r["stage"] = "coop"
        if self._target == j["id"]:
            self._target = None
        if r.get("force_now"):
            msg = ("Could not stop '%s' (%s); asked its session to stop it" % (j["label"], why or COOP_ONLY))
            self.event(msg, level="warn", session_id=j["session_id"], tab_id=j["tab_id"],
                       private=bool(j["private"]), job_id=j["id"])
            if why is None:
                self.outbox(j["session_id"], "command", {
                    "kind": "stop_job", "job_id": j["id"], "label": j["label"], "reason": "user", "stop_gen": r["gen"],
                    "text": "The user asked to stop '%s' and free its RAM, but the coordinator cannot signal it (%s). "
                            "Please stop it yourself and report POST /jobs/%s/state {\"state\": \"paused\", \"exited\": true}."
                            % (j["label"], COOP_ONLY, j["id"]), "at": now()})
            return
        if why is not None:
            self._guard_note(j, "could not stop '%s': %s" % (j["label"], why))
            return
        msg = "can't force-stop '%s': %s; ask its session to stop it" % (j["label"], COOP_ONLY)
        self._guard_note(j, msg)
        self.outbox(j["session_id"], "command", {
            "kind": "stop_job", "job_id": j["id"], "label": j["label"], "reason": "guard", "stop_gen": r["gen"],
            "text": "The swap/RAM guard asked '%s' to save and stop %d s ago and it is still running. The coordinator "
                    "cannot force-stop it (%s). Please stop it yourself." % (j["label"], GUARD_GRACE_S, COOP_ONLY),
            "at": now()})

    def _stop_tell(self, j, r, unconfirmed=False):
        """The job the guard just asked has no process on record: there is nothing to wait for and
        nothing that could be signalled, so its session is told to stop it at once (not 45 s later).
        Said once; the record stays (stage coop) until the job has stopped, is resumed or the trip
        ends. unconfirmed: the job had never reported, so request_pause marked it paused by itself;
        it still counts as running until the job or its session says otherwise (_coop_running)."""
        r.update(stage="coop", told=True, unconfirmed=bool(unconfirmed))
        r["cmd"] = self.outbox(j["session_id"], "command", {
            "kind": "stop_job", "job_id": j["id"], "label": j["label"], "reason": "guard", "stop_gen": r["gen"],
            "text": "The swap/RAM guard needs the memory '%s' holds. The coordinator has no process on record for it "
                    "and cannot stop it. Please stop it now (save first if you can) and report "
                    "POST /jobs/%s/state {\"state\": \"paused\"}." % (j["label"], j["id"]),
            "at": now()})

    def _stops_revoke(self):
        """The trip is over. A request whose job has not had a SIGTERM yet is withdrawn, consistently:
        exit_after_save is cleared and, if the guard was all that held the job, it is set back to
        running. (A job that has had its SIGTERM is followed to the end by _stops_tick.)"""
        for jid, r in list(self._stops.items()):
            if r["stage"] in ("term", "kill"):
                continue
            self._stops.pop(jid, None)
            j = self.job(jid, must=False)
            if j is None or j["state"] == "finished" or j["exited"] or not j["exit_after_save"] or \
                    int(j.get("stop_gen") or 0) != r["gen"] or self._gone(j):
                continue
            if r.get("told") and (self._delivered(r.get("cmd")) or (j["state"] == "paused" and j.get("reported"))):
                # Its session has been told to stop it (or has said that it did): it may be gone, and
                # nothing can tell. It is not set running again from here; Resume does that. (A command
                # no heartbeat has fetched yet is withdrawn instead, see below and _superseded.)
                self._guard_note(j, "has enough memory again; '%s' stays paused (its session was told to stop it): "
                                    "Resume starts it again" % j["label"], level="info")
                continue
            if r["prev"]["desired"] != "paused" and j["reason"] == "guard":
                self._guard_note(j, "no longer needs '%s' to stop (memory recovered before it had stopped): "
                                    "it carries on" % j["label"], level="info")
                self.request_resume(jid, actor="memory recovered")
            else:
                self._job_update(j, {"exit_after_save": 0})
                self._guard_note(j, "no longer needs '%s' to exit (memory recovered); it stays paused (%s)"
                                 % (j["label"], self.reason_words(j["reason"])), level="info")

    def _delivered(self, outbox_id):
        o = self.db.one("SELECT delivered_at FROM outbox WHERE id=?", (outbox_id,)) if outbox_id else None
        return bool(o and o["delivered_at"])

    def _signal_job(self, jid, r, sig):
        """THE one place where the coordinator sends a signal. `r` is the stop request (see _stop_open).
        Everything is read and checked again right before the signal, and nothing is sent unless
        - the job is still asked to save and stop, by this very request (same generation),
        - the coordinator has authority over its process (_authority): a process group it started
          itself for the job, or the pid mlp.py reported about itself,
        - and that is exactly the process the request was made for (same pid, same creation time).
        A group the coordinator started gets the signal as a group; mlp.py's own pid gets it alone,
        never its group. Never signalled: pid <= 1, the coordinator, its parent, its own process group.
        Returns (sent, who was signalled / why not)."""
        j = self.job(jid, must=False)
        if j is None or j["backend"] != "mac" or j["state"] == "finished":
            return False, "it has stopped"
        if not (j["exit_after_save"] and j["desired"] == "paused") or int(j.get("stop_gen") or 0) != r["gen"]:
            return False, "it is no longer asked to stop"
        kind, pid, started = self._authority(j)
        if kind is None:
            return False, COOP_ONLY
        if (kind, pid, started) != (r["kind"], r["pid"], r["started"]):
            return False, "another process has taken the job over"
        if pid <= 1 or pid in (os.getpid(), os.getppid(), oslayer.getpgrp()):
            return False, "that is the coordinator itself, its parent or its own process group"
        if started is None:
            return False, "no start time was recorded for its process, so it cannot be verified"
        self._throttle_release(jid)         # (a process stopped for the fan limit would not act on the signal)
        was_frozen = jid in self._frozen
        try:
            if kind == "group":
                g = self.groups.get(jid)
                if g is None or g["pgid"] != pid or (g["child"] is not None and g["child"].returncode is not None):
                    return False, "its process group is no longer tracked"
                if proc_state(pid, started) == "alive" or (g["child"] is not None and psutil.Process(pid).status() == psutil.STATUS_ZOMBIE):
                    left = group_members(pid)       # the leader is still alive (or our own unreaped child)
                    if left and os.getpid() not in left:
                        oslayer.killpg(pid, sig)
                        if was_frozen and sig == SIGTERM:
                            self._unfreeze_job(jid)     # SIGTERM then SIGCONT so the process runs its TERM handler
                        return True, "its process group"
                    return False, "its process group has no process left"
                return False, "pid %d is not the process the coordinator started" % pid
            if j["exited"] and not self._lingering(j):
                return False, "it has stopped"
            current = proc_started(pid)
            if current is None or abs(current - started) > PID_START_TOLERANCE_S:
                return False, "pid %d now belongs to another process" % pid
            oslayer.kill(pid, sig)                       # only that process, never its group
            if was_frozen and sig == SIGTERM:
                self._unfreeze_job(jid)             # SIGTERM then SIGCONT so the process runs its TERM handler
            return True, "its process"
        except (OSError, psutil.Error) as e:
            return False, "the signal failed: %s" % e

    # ------------------------------------------------------------------ fan limit ("heat")
    # The user sets how fast the fans may spin (settings: fan_limit). While any fan is over that for
    # HEAT_OVER_S, the Mac jobs the coordinator may signal (_authority: the process groups it started
    # itself, and processes mlp.py reported as its own) are slowed, one level per HEAT_STEP_S: level 1 is
    # background priority (taskpolicy -b), levels 2-5 also stop and continue them in slices of
    # HEAT_SLICE_S so that they run 75/50/35/20 % of the time. Still over after HEAT_PAUSE_S at level 5:
    # the least important, newest Mac job is paused with reason "heat" (also one that can only be asked).
    # It all unwinds the same way once every fan is under the limit by HEAT_MARGIN_RPM. Nothing is ever
    # left stopped: see _throttle_release, throttle_cycle and _watchdog_spawn. None of this is published.
    def fan_limit_rpm(self):
        """The limit in RPM, or None when there is none ("full")."""
        st = self.settings()
        if st["fan_limit"] == "custom":
            return int(st["fan_max_rpm"])
        return FAN_PRESETS.get(st["fan_limit"])

    def fan_sample(self, s, t=None):
        """One reading from the fan monitor (sleepwatch/fanwatch prints a JSON line every 5 s:
        {"ts", "fans": [{"rpm", "min", "max"}], "thermal", "ok", "fans_known"}). A line that is not that
        is ignored. Cheap on purpose: it stores the reading and nothing else (heat_tick acts on it).
        "ok": false (the monitor could not read the fans), or no fans at all from a Mac that has some
        ("fans_known" above 0, or fans seen before), is not a reading of 0 RPM: the sensor is
        unavailable, and the reading is stored as such. A Mac without fans ("fans_known": 0) reads 0."""
        if isinstance(s, (bytes, str)):
            try:
                s = json.loads(s)
            except ValueError:
                return False
        if not isinstance(s, dict) or not isinstance(s.get("fans"), list):
            return False
        fans, mins = [], []
        for f in s["fans"][:16]:
            rpm = fnum(f.get("rpm")) if isinstance(f, dict) else None
            if rpm is None or rpm < 0:
                continue
            mx, mn = fnum(f.get("max")), fnum(f.get("min"))
            fans.append({"rpm": int(round(rpm)), "max": int(round(mx)) if mx is not None and mx > 0 else None})
            if mn is not None and mn > 0:
                mins.append(mn)
        if s["fans"] and not fans:
            return False
        if mins and int(round(max(mins))) != self.fan_min:
            # the slowest the fans ever spin: the highest of their minimums (the limit looks at the fastest fan)
            self.fan_min = int(round(max(mins)))
            self.db.kv_set("fan_min_rpm", self.fan_min)
        known = fnum(s.get("fans_known"))
        has_fans = known > 0 if known is not None else self.fan_min is not None
        ok = s.get("ok") is not False and (bool(fans) or not has_fans)
        thermal = s.get("thermal") if s.get("thermal") in ("nominal", "fair", "serious", "critical") else None
        self.fans = {"at": now() if t is None else t, "fans": fans, "thermal": thermal, "ok": ok}
        return True

    def mac_view(self, t=None):
        """The Mac's numbers as the local state shows them: the last sample plus the fans and the
        thermal state (None while there is no current reading; the fans also while the monitor says
        that it cannot read them)."""
        f = self.fans
        fresh = f is not None and (now() if t is None else t) - f["at"] <= HEAT_STALE_S
        return dict(self.mac, fans=f["fans"] if fresh and f.get("ok", True) else None, thermal=f["thermal"] if fresh else None)

    def fan_release_rpm(self, limit):
        """Below this the fans count as quiet again: HEAT_MARGIN_RPM under the limit, but never less than
        HEAT_MIN_MARGIN_RPM above the fans' own minimum speed (a threshold under the speed they idle at
        would never be reached, and nothing would ever be let go), and never above the limit itself."""
        r = limit - HEAT_MARGIN_RPM
        if self.fan_min:
            r = max(r, self.fan_min + HEAT_MIN_MARGIN_RPM)
        return min(r, limit)

    def throttle_active(self):
        """Sample once per second while a usage target or fan throttling is active."""
        return (self.cpu_cap["limit_pct"] > 0 or self.gpu_cap["limit_pct"] > 0 or bool(self.heat["level"])
                or self.cpu_cap["active"] or bool(self._throttled) or bool(self._tier3))

    def _effective_throttle(self, gpu=False):
        """GPU only tightens the duty of an eligible Mac GPU job. Other targets keep CPU/fan policy."""
        h_lvl = int(self.heat["level"] or 0)
        fan_duty = HEAT_DUTY[h_lvl] if h_lvl >= 2 else 1.0
        cpu_active = bool(self.cpu_cap["active"])
        cpu_duty = float(self.cpu_cap["duty"]) if cpu_active else 1.0
        gpu_active = gpu and self.gpu_cap["active"]
        eff_duty = min(fan_duty, cpu_duty, self.gpu_cap["duty"] if gpu_active else 1.0)
        c_lim = int(self.cpu_cap["limit_pct"] or 0)
        early_bg = c_lim > 0 and self.mac_awake and float(self.cpu_cap.get("total_pct") or 0.0) >= c_lim * 0.85
        bg_on = h_lvl >= 1 or cpu_active or early_bg or gpu_active
        if not bg_on:
            return False, 1.0, 0
        if eff_duty <= 0.25:
            el = 5
        elif eff_duty <= 0.40:
            el = 4
        elif eff_duty <= 0.60:
            el = 3
        elif eff_duty < 0.99:
            el = 2
        else:
            el = 1
        return True, eff_duty, max(h_lvl, el)

    def _controlled_pids(self):
        """Live PIDs currently controlled by Tier 1 jobs (and opt-in Tier 3 slicing) for CPU-% accounting."""
        pids = set()
        for j in self.active_jobs(cloud=False):
            if not self._throttle_ok(j):
                continue
            kind, pid, started = self._authority(j)
            if kind is None or started is None:
                continue
            if kind == "group":
                for m in group_members(pid) or []:
                    pids.add(m)
            else:
                pids.add(int(pid))
                rec = self._throttled.get(j["id"])
                if rec:
                    for cp, _cs in rec.get("kids", ()):
                        pids.add(int(cp))
        for (pid, _st), info in self._tier3.items():
            if info.get("duty"):
                pids.add(int(pid))
        return pids

    def cpu_cap_tick(self, t=None):
        """1-second direct CPU-% cap feedback loop acting on controllable CPU:
        allowed_for_controlled = max(floor, target - uncontrolled_cpu). Cuts fast, recovers slowly."""
        t = now() if t is None else t
        c, m = self.cpu_cap, self._cpu_cap
        limit = c["limit_pct"] = int(self.settings().get("cpu_cap_pct") or 0)
        if limit <= 0 or not self.mac_awake:
            if c["active"] or c["duty"] < 1.0 or c["unreachable"] or c["action"]:
                c.update(active=False, duty=1.0, controlled_pct=0.0, uncontrolled_pct=0.0,
                         unreachable=False, action="")
                self.changed()
            return
        total = float(self.mac.get("cpu_pct") or 0.0)
        cores = max(1, int(self.mac.get("cores") or os.cpu_count() or 1))
        ctrl_pids = self._controlled_pids()
        # prune stale Process objects
        for p in list(self._proc_cpu):
            if p not in ctrl_pids:
                self._proc_cpu.pop(p, None)
        raw_ctrl = 0.0
        for p in ctrl_pids:
            pr = self._proc_cpu.get(p)
            try:
                if pr is None:
                    pr = self._proc_cpu[p] = psutil.Process(p)
                    pr.cpu_percent(None)    # prime on first sight
                else:
                    raw_ctrl += float(pr.cpu_percent(None) or 0.0)
            except (psutil.Error, OSError):
                self._proc_cpu.pop(p, None)
        ctrl_pct = min(total, raw_ctrl / cores)
        unctrl_pct = max(0.0, total - ctrl_pct)
        allowed = limit - unctrl_pct
        unreachable = unctrl_pct >= limit
        prev_duty, prev_active, prev_unreach = c["duty"], c["active"], c["unreachable"]
        if total > limit:
            m["last_over"] = t
            cur = float(c["duty"])
            if allowed <= 0:
                new_duty = CPU_DUTY_FLOOR
            elif ctrl_pct > 1.0:
                # Cut immediately to the duty ratio needed to hit the budget (at least a 10% cut if still over)
                needed = cur * (allowed / ctrl_pct)
                new_duty = min(needed, cur - 0.10 if cur > CPU_DUTY_FLOOR else cur)
                new_duty = max(CPU_DUTY_FLOOR, min(1.0, new_duty))
            else:
                # Newly-primed processes or untracked load: drop promptly while we wait for per-pid delta
                new_duty = max(CPU_DUTY_FLOOR, cur - 0.25) if ctrl_pids else CPU_DUTY_FLOOR
            c["duty"] = round(new_duty, 3)
            c["active"] = True
        else:
            if c["active"] and t - m["last_over"] >= 3.0 and t - m["last_up"] >= CPU_RECOVER_S:
                m["last_up"] = t
                new_duty = min(1.0, round(float(c["duty"]) + CPU_RECOVER_STEP, 3))
                c["duty"] = new_duty
                if new_duty >= 1.0:
                    c["active"] = False
        c["total_pct"] = round(total, 1)
        c["controlled_pct"] = round(ctrl_pct, 1)
        c["uncontrolled_pct"] = round(unctrl_pct, 1)
        c["unreachable"] = unreachable
        if unreachable and total > limit:
            c["action"] = "cap not reachable: %.0f%% comes from untracked processes (jobs at %.0f%% duty floor)" % (
                unctrl_pct, c["duty"] * 100)
        elif c["active"]:
            c["action"] = "holding CPU under %d%% (jobs at %d%% duty)" % (limit, round(c["duty"] * 100))
        else:
            c["action"] = "CPU cap %d%% (under limit: %.0f%%)" % (limit, total)
        if c["duty"] != prev_duty or c["active"] != prev_active or c["unreachable"] != prev_unreach:
            LOG.info("cpu_cap: limit=%d%% total=%.1f%% ctrl=%.1f%% unctrl=%.1f%% duty=%.2f active=%s",
                     limit, total, ctrl_pct, unctrl_pct, c["duty"], c["active"])
            self.changed()

    def _reset_gpu_cap(self, action=""):
        self._gpu_jobs = set()
        self._gpu_samples.clear()
        self._gpu_adjusted = None
        self.gpu_cap.update(active=False, duty=1.0, total_pct=None, average_pct=None, unreachable=False,
                            jobs=0, slowed_jobs=0, action=action)

    def gpu_cap_tick(self, t):
        """Use fresh device readings to pace submissions from Mac GPU jobs. A submitted kernel
        may outlive a slice. Never infer per-process GPU usage or slow unrelated CPU jobs."""
        c = self.gpu_cap
        limit = c["limit_pct"]
        if not limit or not self.mac_awake:
            if self._gpu_jobs or c["action"]:
                self._reset_gpu_cap()
            return
        total, ts = self.mac.get("gpu_pct"), self.mac.get("ts")
        if (isinstance(total, bool) or not isinstance(total, (int, float)) or not 0 <= total <= 100
                or not isinstance(ts, (int, float)) or t - ts > GPU_SAMPLE_TTL_S):
            self._reset_gpu_cap("GPU reading unavailable. Limiting will resume when readings return.")
            return
        leased = {row["job_id"] for row in self.db.q(
            "SELECT job_id FROM leases WHERE status='granted' AND backend='mac' AND gpu=1 AND job_id IS NOT NULL")}
        jobs = {j["id"] for j in self.active_jobs(cloud=False)
                if j["id"] in leased and self._throttle_ok(j)} if leased else set()
        if not jobs:
            self._reset_gpu_cap(oslayer.words("Waiting for a managed Mac GPU job."))
            c.update(total_pct=total, unreachable=total > limit)
            return
        samples = self._gpu_samples
        if not jobs.intersection(self._gpu_jobs) or (samples and (ts < samples[-1][0] or ts-samples[-1][0] > GPU_SAMPLE_TTL_S)):
            self._reset_gpu_cap()
        self._gpu_jobs = jobs
        c.update(jobs=len(jobs), total_pct=total)
        if samples and samples[-1][0] == ts:
            return
        samples.append((ts, total))
        samples[:] = [s for s in samples if ts - s[0] < GPU_WINDOW_S]
        avg = sum(v for _, v in samples) / len(samples)
        c["average_pct"] = round(avg, 1)
        # Avoid repeated cuts on the same burst or a single stopped portion of a cycle.
        elapsed = t - self._gpu_adjusted if self._gpu_adjusted is not None else GPU_WINDOW_S
        prev = c["duty"]
        if avg > limit and elapsed >= GPU_WINDOW_S:
            c["duty"] = round(max(CPU_DUTY_FLOOR, min(prev - 0.05, prev * limit / avg)), 3)
            self._gpu_adjusted = t
        elif avg <= limit - 2 and elapsed >= CPU_RECOVER_S and prev < 1.0:
            c["duty"] = min(1.0, round(prev + CPU_RECOVER_STEP, 3))
            self._gpu_adjusted = t
        c["active"] = c["duty"] < 1.0
        if c["duty"] != prev:
            self.changed()

    def _gpu_cap_status(self):
        """Only claim a slowdown once a safe slice plan exists."""
        if not self._gpu_jobs:
            return
        c = self.gpu_cap
        count = sum(bool(self._throttled.get(jid, {}).get("duty")) for jid in self._gpu_jobs)
        c["slowed_jobs"] = count if c["active"] else 0
        c["unreachable"] = (c["average_pct"] > c["limit_pct"] and
                            (not count or c["duty"] <= CPU_DUTY_FLOOR))
        if not c["active"]:
            c["action"] = "Watching GPU use."
        elif not count:
            c["action"] = "No managed GPU job can be slowed safely right now."
        elif c["unreachable"]:
            c["action"] = "GPU use is still high at the slowest safe job speed."
        else:
            c["action"] = oslayer.words("Slowing %d Mac GPU job%s.") % (count, "" if count == 1 else "s")

    def heat_tick(self, t=None):
        """Drive fan, CPU and GPU limits together through one safe throttle plan."""
        t = now() if t is None else t
        self._continue_leftovers()
        self.cpu_cap_tick(t)
        self.gpu_cap_tick(t)
        h, m = self.heat, self._heat
        limit = h["limit_rpm"] = self.fan_limit_rpm()
        cpu_on = self.cpu_cap["limit_pct"] > 0 or self.cpu_cap["active"]
        if limit is None and not cpu_on and not self.gpu_cap["limit_pct"] and m["paused"] is False and h["status"] == "ok" and \
                not h["level"] and not self._throttled and not self._tier3:
            return
        if m["paused"] is None:                 # after a start: jobs paused for heat are found in the database
            m["paused"] = bool(self._heat_paused())
        f = self.fans
        usable = f is not None and t - f["at"] <= HEAT_STALE_S and f.get("ok", True)
        rpm = max([x["rpm"] for x in f["fans"]] or [0]) if usable else None
        if limit is None or not self.mac_awake:
            # no fan limit, or asleep: fan level goes to 0 (CPU cap still syncs below when awake)
            m.update(above=None, below=None, atlimit=None, nodata=None, suspended=False)
            if h["level"]:
                self._heat_level(0, t, "the fan limit is off" if limit is None else oslayer.words("the Mac is asleep"))
            if limit is None:
                self._heat_resume(t, "the fan limit was switched off", everything=True)
            self._heat_status("cooling" if m["paused"] else "ok", t)
            self._throttle_sync(t)
            return
        if rpm is None:
            # No usable reading: the monitor is not running, has sent nothing for HEAT_STALE_S, or says that it
            # cannot read the fans. That is neither "over" nor "quiet": the level stays where it is and no
            # clock runs. After HEAT_NODATA_S it is suspended, visibly, until readings return.
            m.update(above=None, below=None, atlimit=None)
            m["nodata"] = m["nodata"] or t
            if not m["suspended"] and t - m["nodata"] >= HEAT_NODATA_S:
                m["suspended"] = True
                if h["level"]:
                    self._heat_level(0, t, "no fan readings for %d min" % (HEAT_NODATA_S / 60))
                self._heat_resume(t, "fan readings unavailable for %d min" % (HEAT_NODATA_S / 60), everything=True)
                self.event(oslayer.words("Fan readings unavailable for %d min; limit suspended: Mac jobs run at full speed, and jobs "
                           "paused for the fans are resumed, until readings return") % (HEAT_NODATA_S / 60),
                           level="warn", private=True)
            self._heat_status("no_readings", t)
            self._throttle_sync(t)
            return
        m.update(nodata=None, suspended=False)
        m["above"] = (m["above"] or t) if rpm > limit else None
        m["below"] = (m["below"] or t) if rpm < self.fan_release_rpm(limit) else None
        m["atlimit"] = (m["atlimit"] or t) if rpm <= limit else None
        if m["above"] is not None and t - m["above"] >= HEAT_OVER_S:
            if h["status"] != "over" and not h["level"]:
                self.event(oslayer.words("Fans over your limit (%d RPM, limit %d): slowing the Mac jobs that can be slowed") % (rpm, limit),
                           level="warn", private=True)
            self._heat_status("over", t)
            if h["level"] == 0:
                # Cut fast: jump immediately to level 3 (background priority + 50% duty)
                self._heat_level(3, t)
            elif h["level"] < 5 and t - m["stepped"] >= HEAT_STEP_S:
                self._heat_level(h["level"] + 1, t)
            elif h["level"] == 5 and t - max(m["level5"] or t, m["paused_at"]) >= HEAT_PAUSE_S:
                self._heat_pause_one(t)
        else:
            # Recover slowly: one level down per HEAT_COOL_STEP_S under release threshold, or HEAT_ATLIMIT_S at limit
            if h["level"]:
                if m["below"] is not None and t - max(m["below"], m["stepped"]) >= HEAT_COOL_STEP_S:
                    self._heat_level(h["level"] - 1, t)
                elif m["atlimit"] is not None and t - max(m["atlimit"], m["stepped"]) >= HEAT_ATLIMIT_S:
                    self._heat_level(h["level"] - 1, t)
            if m["paused"]:
                if m["below"] is not None and t - max(m["below"], m["resumed"]) >= HEAT_RESUME_S:
                    self._heat_resume(t, "the fans are under your limit again")
                elif not h["level"] and m["atlimit"] is not None and \
                        t - max(m["atlimit"], m["resumed"], m["stepped"]) >= HEAT_RESUME_S:
                    self._heat_resume(t, "the fans have stayed at or under your limit")
            status = "cooling" if (h["level"] or m["paused"]) else "ok"
            if status == "ok" and h["status"] in ("over", "cooling"):
                self.event(oslayer.words("Fans are back under your limit: Mac jobs run at full speed"), private=True)
            self._heat_status(status, t)
        self._throttle_sync(t)

    def _heat_status(self, status, t):
        if self.heat["status"] != status:
            self.heat.update(status=status, since=t)
            self.changed()

    def _heat_level(self, level, t, why=""):
        h, m = self.heat, self._heat
        level = max(0, min(5, level))
        if level == h["level"]:
            return
        h["level"] = level
        m["stepped"], m["level5"] = t, (t if level == 5 else None)
        h["action"] = (oslayer.words("Mac jobs run at full speed") if level == 0 else oslayer.words("Mac jobs moved to background priority") if level == 1
                       else oslayer.words("Mac jobs run %d%% of the time, at background priority") % round(HEAT_DUTY[level] * 100)) + (
                           " (%s)" % why if why else "")
        self.changed()

    def _heat_paused(self):
        """Jobs held for the fan limit, the most important first."""
        return self.db.q("SELECT j.id, j.label FROM jobs j LEFT JOIN sessions s ON s.id = j.session_id "
                         "WHERE j.reason='heat' AND j.desired='paused' AND j.state IN ('paused','pausing','needs_relaunch') "
                         "AND j.archived_at IS NULL "
                         "ORDER BY COALESCE(s.priority, 2), j.created_at")

    def _heat_pause_one(self, t):
        """Slowing everything was not enough: pause one Mac job, the least important and, among those,
        the newest. A user pause is never touched."""
        h, m = self.heat, self._heat
        m["paused_at"] = t
        pri = {s["id"]: s["priority"] for s in self.db.q("SELECT id, priority FROM sessions")}
        cands = [j for j in self.active_jobs(cloud=False)
                 if j["state"] in ("running", "resuming") and j["desired"] == "running" and not j["exited"]
                 and not j.get("relaunch_wait") and not j["cancel_requested"]]
        if not cands:
            h["action"] = oslayer.words("every Mac job is slowed or paused; nothing more can be done")
            return
        cands.sort(key=lambda j: (-(pri.get(j["session_id"]) or 2), -(j["created_at"] or 0)))
        j = cands[0]
        ask = self._authority(j)[0] is None     # not a process mlp.py reported: its session has to pause it
        self.request_pause(j["id"], "heat")
        m["paused"] = True
        h["action"] = "paused '%s'" % j["label"]
        self.event("Paused '%s': the fans are still over your limit with every job slowed%s. It resumes when they are quiet"
                   % (j["label"], "; its session was asked to pause it" if ask else ""), level="warn",
                   session_id=j["session_id"], tab_id=j["tab_id"], private=True, job_id=j["id"])
        if ask:
            self.outbox(j["session_id"], "command", {
                "kind": "stop_job", "job_id": j["id"], "label": j["label"], "reason": "heat",
                "text": "The fans have been over the user's limit for minutes although every job was slowed. Please pause "
                        "'%s' now (save first) and report POST /jobs/%s/state {\"state\": \"paused\", \"reason\": \"heat\"}. "
                        "It is resumed (a job_change with desired running) when the fans are quiet." % (j["label"], j["id"]),
                "at": now()})
        self.changed()

    def _heat_resume(self, t, why, everything=False):
        """Resume what was paused for heat: one job per HEAT_RESUME_S of quiet fans (all of them at once
        would bring the heat straight back), or everything when the limit no longer applies."""
        m = self._heat
        rows = self._heat_paused()
        for j in rows if everything else rows[:1]:
            try:
                self.request_resume(j["id"], actor=why)
            except ApiError:
                pass
        m["resumed"] = t
        m["paused"] = bool(self._heat_paused())

    def _freeze_job(self, j, kind, pid, started, extra_pids=()):
        """Freeze a Mac job in place via SIGSTOP (0 work lost, instant CPU drop), guarded by the crash-safe
        watchdog so it can never be left stopped if the coordinator dies."""
        jid = j["id"]
        if jid in self._frozen:
            return True
        if kind not in ("group", "pid") or started is None:
            return False
        if kind == "pid" and has_terminal(pid):
            return False
        self._throttle_release(jid, sync=False)
        extras = [(int(cp), cs) for cp, cs in extra_pids if cp and cs is not None and not has_terminal(cp)]
        # Register in _frozen and arm watchdog BEFORE SIGSTOP so a crash mid-freeze still continues it
        self._frozen[jid] = {"kind": kind, "pid": int(pid), "started": started, "extra": extras, "at": now()}
        if not self._watchdog_sync():
            self._frozen.pop(jid, None)
            return False
        stopped_ok = False
        with self._throttle_lock:
            if self._wd_note("s", kind, int(pid)):
                self._stopped_now[(kind, int(pid))] = started
                if self._throttle_signal(kind, int(pid), started, SIGSTOP):
                    stopped_ok = True
                else:
                    self._stopped_now.pop((kind, int(pid)), None)
                    self._wd_note("c", kind, int(pid))
            if stopped_ok:
                for cp, cs in extras:
                    if self._wd_note("s", "pid", cp):
                        self._stopped_now[("pid", cp)] = cs
                        if not self._throttle_signal("pid", cp, cs, SIGSTOP):
                            self._stopped_now.pop(("pid", cp), None)
                            self._wd_note("c", "pid", cp)
        if not stopped_ok:
            self._frozen.pop(jid, None)
            self._watchdog_sync()
            return False
        LOG.info("froze job %s (%s %d)", jid, kind, int(pid))
        self.changed()
        return True

    def _unfreeze_job(self, jid):
        """Continue a frozen job (SIGCONT via _continue) and update the watchdog."""
        fr = self._frozen.pop(jid, None)
        if fr is None:
            return False
        who = [(fr["kind"], fr["pid"])] + [("pid", cp) for cp, _cs in fr.get("extra", ())]
        self._continue(who)
        self._watchdog_sync()
        LOG.info("unfroze job %s (%s %d)", jid, fr["kind"], fr["pid"])
        self.changed()
        return True

    def throttle_of(self, jid):
        """How far the fan, CPU or GPU limit slows this job right now, 0-5 (0: not at all). Local state only.
        A job that is never stopped (started in a terminal) stays at 1: background priority."""
        rec = self._throttled.get(jid)
        if rec is None:
            return 0
        _bg, _duty, level = self._effective_throttle(jid in self._gpu_jobs)
        return level if rec["duty"] or level < 2 else 1

    def throttle_reasons(self, jid):
        reasons = []
        if self.heat["level"]:
            reasons.append("fans")
        if self.cpu_cap["active"] or (self.cpu_cap["limit_pct"] and
                                      self.cpu_cap["total_pct"] >= self.cpu_cap["limit_pct"] * 0.85):
            reasons.append("CPU")
        if self.gpu_cap["active"] and jid in self._gpu_jobs:
            reasons.append("GPU")
        return reasons

    def _throttle_ok(self, j):
        """May this job be slowed? Running, resuming, or pausing (any reason — a job stuck in pausing must
        still be slowed instead of burning 940% CPU unthrottled). Excludes already-frozen, exited, cancelled,
        or force-stopping jobs."""
        if j["backend"] != "mac" or j["exited"] or j["cancel_requested"] or j["exit_after_save"]:
            return False
        if j["id"] in self._frozen:
            return False
        if j["state"] in ("running", "resuming"):
            return j["desired"] == "running"
        return j["state"] == "pausing"

    def _stopped_by_other(self, kind, pid):
        """Is the process, or any member of the group, stopped right now by somebody else (the user,
        a debugger)? A stop that is this coordinator's own (_stopped_now, recorded before the
        SIGSTOP goes out) does not count. Can't tell (the process table cannot be read): yes."""
        with self._throttle_lock:
            if (kind, pid) in self._stopped_now:
                return False
        pids = [pid] if kind == "pid" else group_members(pid)
        if pids is None:
            return True
        for m in pids:
            try:
                if psutil.Process(m).status() == psutil.STATUS_STOPPED:
                    return True
            except psutil.NoSuchProcess:
                continue
            except Exception:
                return True
        return False

    def _tier3_sync(self, bg_on, eff_duty, t):
        """Tier 3 safety net for unregistered heavy agent children. Default: taskpolicy -b only (zero SIGSTOP
        risk). Opt-in (`throttle_agent_duty`): duty cycling with a 50% floor only for processes >200% CPU
        sustained for >30 s, excluding MCP/LSP servers, interactive TTY shells, and lock-sensitive binaries."""
        st = self.settings()
        # A test coordinator can exercise its own workers with a real watchdog.
        # It must never pick up unrelated processes from the live Mac.
        discover = (self.heat_live and not ISOLATED) or getattr(self, "_tier3_force", False)
        use_bg = bg_on and bool(st.get("throttle_agent_children", True)) and discover
        use_duty = use_bg and bool(st.get("throttle_agent_duty", False)) and eff_duty < 0.99
        if not use_bg:
            if self._tier3:
                for (pid, started), info in list(self._tier3.items()):
                    if info.get("duty"):
                        self._continue([("pid", pid)])
                    if info.get("bg") and not info.get("was_bg"):
                        self._taskpolicy(pid, started, False)
                self._tier3.clear()
                self._tier3_procs.clear()
                self._tier3_seen.clear()
            self.cpu_cap["tier3_bg"] = 0
            self.cpu_cap["tier3_sliced"] = 0
            return
        # Exclude Tier 1 PIDs and pgids so Tier 3 never duplicates or fights Tier 1
        ex_pids = set()
        ex_pgids = set()
        for rec in self._throttled.values():
            if rec["kind"] == "group":
                ex_pgids.add(rec["pid"])
            else:
                ex_pids.add(rec["pid"])
                for cp, _cs in rec.get("kids", ()):
                    ex_pids.add(cp)
        for fr in self._frozen.values():
            if fr["kind"] == "group":
                ex_pgids.add(fr["pid"])
            else:
                ex_pids.add(fr["pid"])
        found = discover_agent_children(exclude_pids=ex_pids, exclude_pgids=ex_pgids)
        # Drop dead or no-longer-matching Tier 3 entries
        for key in list(self._tier3):
            pid, started = key
            if pid not in found or abs(found[pid][1] - started) > PID_START_TOLERANCE_S:
                info = self._tier3.pop(key)
                if info.get("duty"):
                    self._continue([("pid", pid)])
                if info.get("bg") and not info.get("was_bg"):
                    self._taskpolicy(pid, started, False)
                self._tier3_procs.pop(pid, None)
                self._tier3_seen.pop(pid, None)
        for pid, (proc, started) in found.items():
            cached = self._tier3_procs.get(pid)
            try:
                if cached is None:
                    cached = self._tier3_procs[pid] = proc
                    cached.cpu_percent(None)
                    cpu = 0.0
                else:
                    cpu = float(cached.cpu_percent(None) or 0.0)
            except (psutil.Error, OSError):
                self._tier3_procs.pop(pid, None)
                continue
            if cpu >= TIER3_BG_CPU_PCT:
                self._tier3_seen[pid] = t
            key = (pid, started)
            if t - self._tier3_seen.get(pid, 0.0) > 30.0:
                if key in self._tier3:
                    info = self._tier3.pop(key)
                    if info.get("duty"):
                        self._continue([("pid", pid)])
                    if info.get("bg") and not info.get("was_bg"):
                        self._taskpolicy(pid, started, False)
                continue
            info = self._tier3.get(key)
            if info is None:
                was_bg = proc_backgrounded(pid) is not False
                applied = False if was_bg else self._taskpolicy(pid, started, True)
                info = self._tier3[key] = {"was_bg": was_bg, "bg": applied, "duty": False, "hot_since": None,
                                           "tty": _is_interactive_tty_child(cached)}
            if cpu >= TIER3_HOT_CPU_PCT:
                info["hot_since"] = info["hot_since"] or t
            else:
                info["hot_since"] = None
            want_duty = (use_duty and not info["tty"] and info["hot_since"] is not None
                         and t - info["hot_since"] >= TIER3_HOT_HOLD_S and not self._stopped_by_other("pid", pid))
            if info["duty"] != want_duty:
                info["duty"] = want_duty
                if not want_duty:
                    self._continue([("pid", pid)])
        self.cpu_cap["tier3_bg"] = sum(1 for x in self._tier3.values() if x.get("bg") or x.get("was_bg"))
        self.cpu_cap["tier3_sliced"] = sum(1 for x in self._tier3.values() if x.get("duty"))

    def _throttle_sync(self, t=None):
        """Global limits also apply to agent children. GPU pacing does not."""
        t = now() if t is None else t
        bg_on, eff_duty, _ = self._effective_throttle()
        gpu_on = self.gpu_cap["active"]
        if not bg_on and not gpu_on and not self._throttled and not self._tier3:
            self._gpu_cap_status()
            return
        want = {}
        if bg_on or gpu_on:
            for j in self.active_jobs(cloud=False):
                if not bg_on and j["id"] not in self._gpu_jobs:
                    continue
                if not self._throttle_ok(j):
                    continue
                kind, pid, started = self._authority(j)
                if kind is None or started is None:
                    continue
                want[j["id"]] = (kind, pid, started)
        for jid, rec in list(self._throttled.items()):
            if want.get(jid) != (rec["kind"], rec["pid"], rec["started"]):
                self._throttle_release(jid, sync=False)     # (also: another process has taken the job over)
        do_desc_scan = (t - self._desc_scan_at >= DESC_SCAN_S)
        if do_desc_scan:
            self._desc_scan_at = t
        for jid, (kind, pid, started) in want.items():
            slicing = self._effective_throttle(jid in self._gpu_jobs)[1] < 0.99
            rec = self._throttled.get(jid)
            if rec is None:
                rec = self._throttled[jid] = {"kind": kind, "pid": pid, "started": started, "at": now(), "bg": [], "nobg": set(),
                                              "was_bg": set(), "duty": False, "stopped": False, "kids": [],
                                              "tty": kind == "pid" and has_terminal(pid)}
                if kind == "pid":
                    rec["kids"] = [p for p in job_descendants(pid) if not has_terminal(p[0])]
                self.changed()
            elif kind == "pid" and do_desc_scan:
                # Rescan descendants every 5 s so late-forked workers (a DataLoader's, say) are caught
                old_kids = set(rec.get("kids", ()))
                new_kids = [p for p in job_descendants(pid) if not has_terminal(p[0])]
                gone_kids = [p for p in old_kids if p not in set(new_kids)]
                if gone_kids:
                    self._continue([("pid", cp) for cp, _cs in gone_kids])
                rec["kids"] = new_kids
            self._bg_apply(rec)
            # (never a process, or a group with a member, that somebody else has stopped: our SIGCONT at the end
            # of the slice would undo their stop)
            duty = slicing and not rec["tty"] and not self._stopped_by_other(kind, pid)
            if rec["duty"] != duty:
                rec["duty"] = duty
                self.changed()
                if not duty:                    # back at level 1: out of the plan first, then continued
                    self._throttle_plan()
                    who = [(kind, pid)] + [("pid", cp) for cp, _cs in rec.get("kids", ())]
                    self._continue(who)
        self._tier3_sync(bg_on, eff_duty, t)
        # The plan is enabled only once a watchdog for exactly these processes is armed (the real coordinator):
        # without one, a coordinator that dies mid-slice would leave them stopped. If it cannot be armed,
        # nothing is sliced (background priority stays); it is tried again with the next tick.
        if not self._watchdog_sync():
            for rec in self._throttled.values():
                if rec["duty"]:
                    rec["duty"] = False
                    self.changed()
            for info in self._tier3.values():
                info["duty"] = False
        self._throttle_plan()
        who_cont = []
        for r in self._throttled.values():
            if not r["duty"]:
                who_cont.append((r["kind"], r["pid"]))
                for cp, _cs in r.get("kids", ()):
                    who_cont.append(("pid", cp))
        self._continue(who_cont)
        self._gpu_cap_status()

    def _throttle_plan(self):
        # One timer per distinct run fraction. A GPU job may need a smaller fraction
        # than its CPU-only neighbour, and agent children have their own floor.
        targets = {}
        for jid, rec in self._throttled.items():
            if not rec["duty"]:
                continue
            _, duty, _ = self._effective_throttle(jid in self._gpu_jobs)
            if duty >= 0.99:
                continue
            rec["stopped"] = True
            who = [(rec["kind"], rec["pid"], rec["started"])]
            if rec["kind"] == "pid":
                who.extend(("pid", cp, cs) for cp, cs in rec.get("kids", ()))
            for key in who:
                targets[key] = min(duty, targets.get(key, 1.0))
        _, global_duty, _ = self._effective_throttle()
        if global_duty < 0.99:
            for (pid, st), info in self._tier3.items():
                if info.get("duty"):
                    targets.setdefault(("pid", pid, st), max(TIER3_DUTY_FLOOR, global_duty))
        groups = {}
        for key, duty in targets.items():
            groups.setdefault(duty, []).append(key)
        with self._throttle_lock:
            self.throttle_plan = tuple(item for d in sorted(groups) for item in (d, tuple(groups[d]))) or None

    def _continue(self, who):
        """SIGCONT to those of `who` [(kind, pid)] that this coordinator has stopped and not continued
        yet, and to nothing else: a process somebody else stopped (the user, a debugger) stays
        as they left it. One stays outstanding until its SIGCONT has gone out or it has verifiably exited
        (it is tried again with every tick, _continue_leftovers); the watchdog is told when it is done."""
        with self._throttle_lock:
            for key in who:
                if key in self._stopped_now:
                    started = self._stopped_now[key]
                    if self._throttle_signal(key[0], key[1], None, SIGCONT) or self._stop_target_gone(key, started):
                        self._stopped_now.pop(key, None)
                        self._wd_note("c", key[0], key[1])

    @staticmethod
    def _stop_target_gone(key, started):
        """The process (group) stopped as `key` has verifiably exited: nothing is left to continue."""
        kind, pid = key
        if kind == "group":
            return group_members(pid) == []
        return started is not None and proc_state(pid, started) == "dead"

    def _continue_leftovers(self):
        """Every tick: a process that is still stopped by this coordinator although it is in no slice
        and not intentionally frozen (its SIGCONT failed) is continued again."""
        with self._throttle_lock:
            plan = self.throttle_plan
            inplan = {(k, p) for group in (plan or ())[1::2] for k, p, _s in group}
            for fr in self._frozen.values():
                inplan.add((fr["kind"], fr["pid"]))
                for cp, _cs in fr.get("extra", ()):
                    inplan.add(("pid", cp))
            left = [key for key in self._stopped_now if key not in inplan]
        if left:
            self._continue(left)

    def _bg_apply(self, rec):
        """Background priority for the job's process (and descendants), or for every member of its group.
        Each process once. A process that is at background priority already was put there by somebody else
        (the user, another tool): it is left as it is, now and when the job is let go."""
        if rec["kind"] == "pid":
            procs = [(rec["pid"], rec["started"])] + list(rec.get("kids", ()))
        else:
            procs = [(p, proc_started(p)) for p in group_members(rec["pid"]) or []]
        for key in ("bg", "nobg", "was_bg"):
            gone = [p for p in rec[key] if proc_state(p[0], p[1]) == "dead"]
            for p in gone:
                rec[key].remove(p)
        for p in procs:
            if p[1] is None or p in rec["bg"] or p in rec["nobg"] or p in rec["was_bg"]:
                continue
            if proc_backgrounded(p[0]) is not False:    # backgrounded by somebody else, or it cannot be told
                if oslayer.WINDOWS and p[1] >= rec["at"] and rec["bg"]:
                    rec["bg"].append(p)         # started by a process we moved there: it inherited that
                else:
                    rec["was_bg"].add(p)
            elif self._taskpolicy(p[0], p[1], True):
                rec["bg"].append(p)
            else:
                rec["nobg"].add(p)              # (not tried again every 2 s)

    def _taskpolicy(self, pid, started, on):
        """taskpolicy -b (background priority) or -B (undo it) for one process of a job being slowed,
        and only if the pid still is that process (same creation time)."""
        if pid <= 1 or pid in (os.getpid(), os.getppid()) or started is None:
            return False
        current = proc_started(pid)
        if current is None or abs(current - started) > PID_START_TOLERANCE_S:
            return False
        if oslayer.WINDOWS:
            return oslayer.win32.background(int(pid), on)
        if not oslayer.BACKGROUND:
            return False
        try:
            return subprocess.run([TASKPOLICY, "-b" if on else "-B", "-p", str(int(pid))], capture_output=True,
                                  timeout=5).returncode == 0
        except Exception:
            return False

    def _throttle_release(self, jid, sync=True):
        """Stop slowing a job: out of the slice plan first, then SIGCONT if (and only if) this
        coordinator has it stopped at this moment, whatever has become of the job; then the background
        priority undone for exactly the processes this coordinator moved there."""
        rec = self._throttled.pop(jid, None)
        if rec is None:
            return
        self._throttle_plan()
        who = [(rec["kind"], rec["pid"])] + [("pid", cp) for cp, _cs in rec.get("kids", ())]
        self._continue(who)
        for pid, started in rec["bg"]:
            self._taskpolicy(pid, started, False)
        if sync:
            self._watchdog_sync()
        self.changed()

    def heat_release_all(self, why="", including_frozen=False):
        """Level 0 at once, everything slowed continued and back at normal priority (sleep, shutdown).
        On shutdown (`including_frozen=True`), frozen jobs are continued too so nothing is ever left stopped."""
        if self.heat["level"]:
            self._heat_level(0, now(), why)
        self._heat.update(above=None, below=None, atlimit=None)
        self.cpu_cap.update(active=False, duty=1.0, unreachable=False, action="", tier3_bg=0, tier3_sliced=0)
        self._reset_gpu_cap()
        for jid in list(self._throttled):
            self._throttle_release(jid, sync=False)
        for (pid, started), info in list(self._tier3.items()):
            if info.get("duty"):
                self._continue([("pid", pid)])
            if info.get("bg") and not info.get("was_bg"):
                self._taskpolicy(pid, started, False)
        self._tier3.clear()
        self._tier3_procs.clear()
        self._tier3_seen.clear()
        with self._throttle_lock:
            self.throttle_plan = None
        if including_frozen:
            for jid in list(self._frozen):
                self._unfreeze_job(jid)
            self._continue(list(self._stopped_now))
        else:
            self._continue_leftovers()
        self._watchdog_sync()

    def heat_shutdown(self):
        self.heat_release_all("the coordinator is stopping", including_frozen=True)

    def _finish_slice(self, targets):
        """A user may have frozen a job during the sleep. The old slice must never undo that pause."""
        with self._throttle_lock:
            held = set()
            for fr in list(self._frozen.values()):
                held.add((fr["kind"], fr["pid"]))
                held.update(("pid", cp) for cp, _ in fr.get("extra", ()))
            self._continue([(k, p) for k, p, st in targets if (k, p) not in held and
                            self._stopped_now.get((k, p)) == st])

    def throttle_cycle(self, sleep=time.sleep):
        """Stop targets together, then continue each group at its own point in the same slice."""
        plan = self.throttle_plan
        if not plan:
            return False
        all_targets = [target for group in plan[1::2] for target in group]
        try:
            for kind, pid, started in all_targets:
                with self._throttle_lock:
                    current = self.throttle_plan
                    if not current or not any((kind, pid, started) in group for group in current[1::2]):
                        continue                # released meanwhile
                    # Mixed limits can add one target and remove another in the same sync.
                    # A still-running watchdog for the old plan cannot protect a new target.
                    if self.heat_live and (not self._wd_sig or (kind, pid, started) not in self._wd_sig[0]):
                        continue
                    if self._stopped_by_other(kind, pid) or not self._wd_note("s", kind, pid):
                        continue
                    self._stopped_now[(kind, pid)] = started
                    if not self._throttle_signal(kind, pid, started, SIGSTOP):
                        self._stopped_now.pop((kind, pid), None)
                        self._wd_note("c", kind, pid)
            remaining = 1.0
            for i in range(len(plan) - 2, -1, -2):
                sleep(HEAT_SLICE_S * (remaining - plan[i]))
                self._finish_slice(plan[i+1])
                remaining = plan[i]
        finally:
            self._finish_slice(all_targets)
        sleep(HEAT_SLICE_S * plan[0])
        return True

    @staticmethod
    def _throttle_signal(kind, pid, started, sig):
        """The second and last place where the coordinator sends a signal, and it sends only SIGSTOP and
        SIGCONT, for the fan limit. `kind`/`pid`/`started` come from _authority: a process group this
        coordinator started ("group": signalled as a group) or the pid mlp.py reported as its own
        ("pid": that process alone). SIGSTOP goes out only if the pid still is that process (same
        creation time; for a group: its leader, still our own child, with members left). SIGCONT is not
        checked that way: it goes to exactly the pid or group that was stopped, whatever has happened
        to the job since, so that nothing stays stopped. Never signalled: pid <= 1, the coordinator, its
        parent, its own process group. -> sent."""
        if sig not in (SIGSTOP, SIGCONT) or kind not in ("group", "pid"):
            return False
        try:
            pid = int(pid)
            if pid <= 1 or pid in (os.getpid(), os.getppid(), oslayer.getpgrp()):
                return False
            if sig == SIGSTOP:
                if started is None:
                    return False
                if kind == "group":
                    if proc_state(pid, started) != "alive" and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
                        return False
                    left = group_members(pid)
                    if not left or os.getpid() in left:
                        return False
                else:
                    current = proc_started(pid)
                    if current is None or abs(current - started) > PID_START_TOLERANCE_S:
                        return False
            if kind == "group":
                oslayer.killpg(pid, sig)
            else:
                oslayer.kill(pid, sig)               # only that process, never its group
            return True
        except (OSError, psutil.Error, ValueError, TypeError):
            return False

    # If the coordinator dies while a process is stopped (kill -9, a crash), nobody would continue it:
    # signal authority lives in this process only. So while anything is slowed, a tiny /bin/sh waits on a
    # pipe from the coordinator. Before every SIGSTOP the coordinator writes "s <kind> <pid>" to it, and
    # "c <kind> <pid>" once that process has been continued (or has exited): the watchdog knows at every
    # moment what is stopped by a slice. The pipe closing without the word "x" means the coordinator is gone:
    # it then sends SIGCONT to what is stopped at that moment, and only that (a process somebody else stopped
    # meanwhile is left as it is), and undoes the background priority. Retired the ordinary way ("x"), it
    # does nothing. It knows every process by pid AND start time (as `ps -o lstart=` prints it): a pid that
    # has gone to another process since is not touched.
    def _watchdog_spawn(self, targets, bg=(), stopped=(), extra=()):
        """targets: [(kind, pid, start time)] being stopped in slices (a group: its leader); bg: [(pid,
        start time)] moved to background priority by this coordinator; stopped: [(kind, pid)] stopped by
        this coordinator right now (the new watchdog starts out knowing them); extra: [(kind, pid, start
        time)] still stopped by this coordinator although they are in no slice now (a SIGCONT that failed).
        -> the watchdog's Popen. Raises if a target's identity cannot be established (then nothing may be
        sliced, see _throttle_sync); an extra one that has exited meanwhile needs nothing and is left out."""
        if oslayer.WINDOWS:
            return oslayer.win32.Watchdog(targets, bg, stopped, extra)
        members = {}
        everything = list(targets) + list(extra)
        for kind, pid, _started in everything:
            if kind == "group":         # its members, each by its own identity, for when the leader is gone
                members[int(pid)] = [m for m in group_members(pid) or [] if m != int(pid)]
        seen = ps_lstart([pid for _k, pid, _s in everything] + [m for ms in members.values() for m in ms] + [p for p, _s in bg])
        lines = ['same() { [ "$(echo $(TZ=UTC LC_ALL=C /bin/ps -o lstart= -p "$1" 2>/dev/null))" = "$2" ]; }']
        for _kind, pid in stopped:
            if int(pid) > 1:
                lines.append("o_%d=1" % int(pid))
        lines += ['while read op k p; do',
                  '  [ "$op" = x ] && exit 0',
                  '  case "$p" in ""|*[!0-9]*) continue ;; esac',
                  '  case "$op" in s) eval "o_$p=1" ;; c) eval "o_$p=" ;; esac',
                  'done']
        for n, (kind, pid, _started) in enumerate(everything):
            pid = int(pid)
            must = n < len(targets)
            if pid <= 1:
                continue
            if kind == "group":
                # the leader still there and still the same process: the group id is this job's group, and
                # every member is continued at once; otherwise each member known by its identity
                if pid in seen:
                    lines.append('[ -n "$o_%d" ] && same %d \'%s\' && kill -s CONT -- -%d 2>/dev/null' % (pid, pid, seen[pid], pid))
                for m in members.get(pid, []):
                    if m in seen and m > 1:
                        lines.append('[ -n "$o_%d" ] && same %d \'%s\' && kill -s CONT -- %d 2>/dev/null' % (pid, m, seen[m], m))
                if must and pid not in seen and not any(m in seen for m in members.get(pid, [])):
                    raise OSError("no process of group %d could be identified" % pid)
            else:
                if pid not in seen:
                    if must:
                        raise OSError("process %d could not be identified" % pid)
                    continue
                lines.append('[ -n "$o_%d" ] && same %d \'%s\' && kill -s CONT -- %d 2>/dev/null' % (pid, pid, seen[pid], pid))
        for pid, _started in bg:
            pid = int(pid)
            if pid > 1 and pid in seen:         # (one that has exited needs nothing undone)
                lines.append("same %d '%s' && %s -B -p %d 2>/dev/null" % (pid, seen[pid], TASKPOLICY, pid))
        lines.append("exit 0")
        return subprocess.Popen(["/bin/sh", "-c", "\n".join(lines)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)

    def _wd_note(self, op, kind, pid):
        """Tell the watchdog that (kind, pid) is about to be stopped ("s") or has been continued ("c").
        Called under _throttle_lock. -> False when it cannot be told: the real coordinator then stops
        nothing (an in-process Core without helpers, heat_live False and no watchdog: nothing to tell)."""
        wd = self._wd
        if wd is None:
            return not self.heat_live
        if wd.poll() is not None:
            return False
        try:
            wd.stdin.write(("%s %s %d\n" % (op, kind, int(pid))).encode())
            wd.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    @staticmethod
    def _watchdog_retire(p):
        if p is None:
            return
        try:
            p.stdin.write(b"x\n")
            p.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            p.wait(timeout=5)
        except Exception:
            pass

    def _watchdog_sync(self):
        """One watchdog for exactly what is slowed now: the processes about to be sliced, with the
        members of their groups, the processes moved to background priority, each with its start time,
        and whatever is still stopped by this coordinator outside the plan. A new one is armed first (it
        starts out knowing what is stopped at that moment), then the old one is retired. A watchdog counts
        only while its process lives: one that has died is replaced. -> True when what is to be sliced is
        covered (always, for an in-process Core without helpers: heat_live is False); False when the new
        watchdog could not be started: then the old one stays, and the caller slices nothing."""
        if not self.heat_live and self._wd is None:
            return True
        recs = list(self._throttled.values()) if self.heat_live else []
        tlist = []
        for r in recs:
            if r["duty"]:
                tlist.append((r["kind"], r["pid"], r["started"]))
                if r["kind"] == "pid":
                    for cp, cs in r.get("kids", ()):
                        tlist.append(("pid", cp, cs))
        if self.heat_live:
            for (pid, st), info in self._tier3.items():
                if info.get("duty"):
                    tlist.append(("pid", pid, st))
            for fr in self._frozen.values():
                tlist.append((fr["kind"], fr["pid"], fr["started"]))
                for cp, cs in fr.get("extra", ()):
                    tlist.append(("pid", cp, cs))
        targets = tuple(sorted(set(tlist)))
        groups = tuple(sorted((pid, tuple(sorted(group_members(pid) or []))) for kind, pid, _s in targets if kind == "group"))
        bg_list = [p for r in recs for p in r["bg"]]
        if self.heat_live:
            bg_list.extend(key for key, info in self._tier3.items() if info.get("bg") and not info.get("was_bg"))
        bg = tuple(sorted(set(bg_list)))
        with self._throttle_lock:
            planned = {(k, p) for k, p, _s in targets}
            extra = tuple(sorted((k, p, st) for (k, p), st in self._stopped_now.items() if (k, p) not in planned)) \
                if self.heat_live else ()
            sig = (targets, groups, bg, extra)
            alive = self._wd is not None and self._wd.poll() is None
            if sig == self._wd_sig and (alive or self._wd is None):
                return True
            new = None
            if targets or bg or extra:
                try:
                    new = self._watchdog_spawn(targets, bg, stopped=list(self._stopped_now), extra=extra)
                except Exception:
                    LOG.exception("fan limit watchdog")
                    return False
            old, self._wd, self._wd_sig = self._wd, new, sig
        self._watchdog_retire(old)
        return True

    # ------------------------------------------------------------------ anomalies
    def flag(self, rule, key, msg, session_id=None, job_id=None, tab_id=None, cooldown=600, private=False, level="warn",
             inputs_from=None):
        """private: the record that raised the flag (a metric row) is private; the flag and its event
        are then private too, like those of a private session, tab or job. level: of its event.
        inputs_from: for a flag computed from metric rows, the lowest id among them (see METRIC_RULES)."""
        open_ = self.db.one("SELECT id FROM flags WHERE key=? AND resolved_at IS NULL", (key,))
        if open_ or now() - self._flag_last.get(key, 0) < cooldown:
            return
        self._flag_last[key] = now()
        private = bool(private) or self._private_owner(session_id, tab_id, job_id)
        fid = self.db.insert("flags", {"session_id": session_id, "job_id": job_id, "tab_id": tab_id, "rule": rule,
                                       "key": key, "msg": msg, "private": private, "created_at": now(),
                                       "inputs_from": inputs_from})
        self.outbox(session_id, "flag", {"id": fid, "rule": rule, "msg": msg, "job_id": job_id, "tab_id": tab_id,
                                         "at": now()})
        self.event("Anomaly flag: " + msg, level=level, session_id=session_id, tab_id=tab_id, private=private,
                   job_id=job_id, inputs_from=inputs_from)

    def resolve_flags(self, job_id=None, rule=None, key=None):
        sql, args = "UPDATE flags SET resolved_at=? WHERE resolved_at IS NULL", [now()]
        if job_id:
            sql += " AND job_id=?"; args.append(job_id)
        if rule:
            sql += " AND rule=?"; args.append(rule)
        if key:
            sql += " AND key=?"; args.append(key)
        self.db.x(sql, args)

    def check_metric(self, row, val):
        # private and public rows of one series are judged apart (own key, own median): a public flag
        # must not quote numbers from rows the public snapshot withholds, and a private one must not block
        # a public one. "Public" is exactly what the published series is made of (_visible_sql: the rows'
        # owners as they are now, the old batches that name no owner, the visibility boundary), for the
        # new row as for every sample that feeds the flag; not the bit stored with the row.
        if math.isfinite(val) and "loss" not in row["name"].lower():
            return                      # (nothing to judge: no query per metric row of a bulk insert)
        vis = self._visible_sql()
        priv = not self.db.one("SELECT 1 AS x FROM metrics m WHERE m.id=? AND %s" % vis, (row["id"],))
        key = "%s|%s%s" % (row["run"], row["name"], "|private" if priv else "")
        who = dict(session_id=row["session_id"], job_id=row["job_id"], tab_id=row["tab_id"], private=priv)
        if not math.isfinite(val):
            self.flag("nan", key + "|nan", "%s in run '%s' is %s at step %g" % (row["name"], row["run"], val, row["step"]),
                      inputs_from=row["id"], **who)
            return
        if "loss" in row["name"].lower():
            prev = self.db.q(
                # served by the metrics_recent index (run, name, id); without it SQLite sorted the whole
                # series on every insert (46 ms per point at 300k points). At most the 400 latest samples
                # are looked at.
                "SELECT id, value FROM (SELECT * FROM metrics WHERE run=? AND name=? AND id < ? AND value IS NOT NULL "
                "ORDER BY id DESC LIMIT 400) m WHERE %s(%s) ORDER BY id DESC LIMIT 51" % ("NOT " if priv else "", vis),
                (row["run"], row["name"], row.get("id") or (1 << 62)))
            if len(prev) >= 10:
                med = statistics.median([r["value"] for r in prev])
                if med > 0 and val > 3 * med:
                    self.flag("loss_spike", key + "|spike", "%s jumped to %.4g, over 3x its rolling median %.4g (run '%s')"
                              % (row["name"], val, med, row["run"]), inputs_from=min(r["id"] for r in prev), **who)

    def _visible_sql(self, db=None):
        """SQL over metrics rows (alias m): the row is one the public snapshot publishes (public_metric_series).
        Its stored owners are public now (PUBLIC_ROW); while anything is private, it is not an old batch that
        names no owner (legacy_metrics_before); and unless the user included them, it is not from before the
        visibility boundary. Every public number made from metric rows (the series, the anomaly flags) uses
        exactly these rows."""
        db = db or self.db
        rows = PUBLIC_ROW
        if db.one("SELECT 1 AS x WHERE EXISTS (SELECT 1 FROM sessions WHERE private=1) OR "
                  "EXISTS (SELECT 1 FROM tabs WHERE private=1) OR EXISTS (SELECT 1 FROM jobs WHERE private=1)"):
            # an old batch that names no owner (see legacy_metrics_before): whose it was cannot be established
            rows = ("(%s AND NOT (m.id < %d AND COALESCE(m.session_id,'')='' AND COALESCE(m.tab_id,'')='' "
                    "AND COALESCE(m.job_id,'')=''))" % (PUBLIC_ROW, int(self.legacy_metrics_before)))
        if not self.settings()["publish_unmarked"]:
            # rows from before the visibility boundary, also those under a public owner
            rows = "(%s AND m.id >= %d)" % (rows, int(self.boundary["metrics"]))
        return rows

    def _inputs_public(self, lo, any_private, old_ok):
        """May a flag (or its line) computed from metric rows from id `lo` on be published? Not if that
        is unknown (written by an older version), and not if those rows include any that are withheld now as a
        class: from before the visibility boundary (unless the user included them), or an old batch that
        names no owner while anything is private. (Owner privacy is the flag's own: see hidden().)"""
        if lo is None:
            return False
        if not old_ok and lo < self.boundary["metrics"]:
            return False
        return not (any_private and lo < self.legacy_metrics_before)

    def periodic_checks(self):
        st = self.settings()
        # stalled metrics: no new best for N steps (series updated in the last 30 min)
        n = st["stall_steps"]
        # per privacy class, like check_metric: rows the public snapshot withholds neither feed nor hide a
        # public flag. The class is what the public series is made of (_visible_sql), not the stored bit.
        vis = self._visible_sql()
        for s in self.db.q("""SELECT run, name, CASE WHEN %s THEN 0 ELSE 1 END AS private, MAX(step) AS last_step,
                                     MIN(step) AS first_step, MAX(session_id) AS session_id, MAX(job_id) AS job_id,
                                     MAX(tab_id) AS tab_id
                              FROM metrics m WHERE created_at > ? GROUP BY run, name, 3""" % vis, (now() - 1800,)):
            if n <= 0 or (s["last_step"] or 0) - (s["first_step"] or 0) < n:
                continue
            lower = bool(LOWER_IS_BETTER.search(s["name"]))
            agg = "MIN" if lower else "MAX"
            priv = int(bool(s["private"]))
            cls = "%s(%s)" % ("NOT " if priv else "", vis)
            before = self.db.one("SELECT %s(value) AS v FROM metrics m WHERE run=? AND name=? AND step <= ? AND value IS NOT NULL "
                                 "AND %s" % (agg, cls), (s["run"], s["name"], s["last_step"] - n))
            after = self.db.one("SELECT %s(value) AS v FROM metrics m WHERE run=? AND name=? AND step > ? AND value IS NOT NULL "
                                "AND %s" % (agg, cls), (s["run"], s["name"], s["last_step"] - n))
            if before and after and before["v"] is not None and after["v"] is not None:
                improved = after["v"] < before["v"] if lower else after["v"] > before["v"]
                key = "%s|%s|stall%s" % (s["run"], s["name"], "|private" if priv else "")
                if not improved:
                    lo = self.db.one("SELECT MIN(id) AS lo FROM metrics m WHERE run=? AND name=? AND value IS NOT NULL AND %s"
                                     % cls, (s["run"], s["name"]))["lo"]
                    self.flag("stalled", key, "%s in run '%s' has not improved for %d steps" % (s["name"], s["run"], n),
                              session_id=s["session_id"], job_id=s["job_id"], tab_id=s["tab_id"], cooldown=3600,
                              private=bool(priv), inputs_from=lo)
                else:
                    self.resolve_flags(key=key)
        # Recover obsolete notices from earlier installations, including jobs
        # that were already paused/stopped when the server came up.
        self.db.x("UPDATE flags SET resolved_at=? WHERE rule='checkpoint' AND resolved_at IS NULL "
                  "AND job_id IN (SELECT id FROM jobs WHERE state IN ('paused','needs_relaunch','finished') "
                  "OR archived_at IS NOT NULL)", (now(),))
        # A lease request is not a training run. The checkpoint clock starts
        # when work can actually begin, even after hours in the queue.
        slots = {r["job_id"]: r for r in self.db.q(
            "SELECT job_id, MAX(granted_at) AS start FROM leases WHERE status IN ('queued','granted') "
            "AND job_id IS NOT NULL GROUP BY job_id")}
        for j in self.db.q("SELECT * FROM jobs WHERE state='running' AND archived_at IS NULL"):
            slot = slots.get(j["id"])
            if (slot and not slot["start"] and not j.get("pid") and not j.get("reported")) or (
                    not lifecycle.checkpoint_context(j) and not j.get("pid_self")):
                self.resolve_flags(job_id=j["id"], rule="checkpoint")
                continue
            ref = max(j["last_checkpoint_at"] or 0, j["running_since"] or j["created_at"] or 0)
            if slot and not j["last_checkpoint_at"]:
                ref = max(ref, slot["start"] or 0)
            if now() - ref > CKPT_MAX_AGE_S:
                self.flag("checkpoint", "%s|ckpt" % j["id"], "'%s' has not saved a checkpoint for %d min (limit 15)"
                          % (j["label"], (now() - ref) / 60), session_id=j["session_id"], job_id=j["id"],
                          tab_id=j["tab_id"], cooldown=900)
        # auto-resolve old flags after 6 h
        self.db.x("UPDATE flags SET resolved_at=? WHERE resolved_at IS NULL AND created_at < ?", (now(), now() - 21600))

    # ------------------------------------------------------------------ state
    def _series(self, db, run, name, where="", args=()):
        """One metric series from the rows matching `where` (all rows, or only the publishable ones):
        at most ~400 downsampled points; `last` and `best` come from the whole series, not from the
        points that survived downsampling."""
        agg = db.one("SELECT COUNT(*) AS n, MIN(value) AS lo, MAX(value) AS hi, MAX(tab_id) AS tab_id, "
                     "MAX(source) AS source, MAX(private) AS private, "
                     "CASE WHEN MIN(job_id)=MAX(job_id) AND COUNT(job_id)=COUNT(*) THEN MIN(job_id) END AS owner "
                     "FROM metrics m WHERE run=? AND name=?" + where,
                     (run, name, *args))
        if not agg or not agg["n"]:
            return None
        every = max(1, int(math.ceil(agg["n"] / 400.0)))
        pts = db.q("""SELECT step, value FROM (SELECT step, value, ROW_NUMBER() OVER (ORDER BY step, id) AS rn
                      FROM metrics m WHERE run=? AND name=?%s) WHERE (rn - 1) %% ? = 0 OR rn = ?""" % where,
                   (run, name, *args, every, agg["n"]))
        last = db.one("SELECT value FROM metrics m WHERE run=? AND name=? AND value IS NOT NULL%s "
                      "ORDER BY step DESC, id DESC LIMIT 1" % where, (run, name, *args))
        lower = bool(LOWER_IS_BETTER.search(name))
        return {"run": run, "name": name, "tab_id": agg["tab_id"], "source": agg["source"],
                **({"job_id": agg["owner"]} if not where else {}),
                "private": bool(agg["private"]), "points": [[p["step"], p["value"]] for p in pts],
                "last": last["value"] if last else None, "best": agg["lo"] if lower else agg["hi"]}

    def metric_series(self):
        """All series, kept up to date incrementally: only series that received rows since the last
        call are recomputed (a 300k-row history is no longer rescanned for every new point)."""
        db = self.rdb
        with db.lock, self._metric_lock:        # (the connection's lock first: public_snapshot holds it too)
            top = (db.one("SELECT MAX(id) AS m FROM metrics") or {}).get("m") or 0
            if top > self._metric_seen:
                for r in db.q("SELECT DISTINCT run, name FROM metrics WHERE id > ? AND id <= ?", (self._metric_seen, top)):
                    m = self._series(db, r["run"], r["name"])
                    if m:
                        # keyed by the pair itself: "a|b" + "c" and "a" + "b|c" are different series
                        self._metric_cache[(r["run"], r["name"])] = m
                self._metric_seen = top
            # the state (and the dashboard) know a series as "<run>|<name>"
            return {"%s|%s" % k: m for k, m in self._metric_cache.items()}

    def public_metric_series(self):
        """Series for the public snapshot, as a list. Nothing is taken from the local cache: each one is
        built from the rows that are publishable for exactly that (run, name) pair, every row checked
        against its stored owners now (not when it was written), all in one read transaction, so the
        check and the numbers come from the same state of the database."""
        db = self.rdb
        out = []
        with db.read_tx():
            rows = self._visible_sql(db)
            for r in db.q("SELECT run, name FROM metrics m WHERE %s GROUP BY run, name" % rows):
                m = self._series(db, r["run"], r["name"], " AND " + rows)
                if m:
                    out.append(m)
        return out

    def build_state(self, compact=False):
        """Full API state, or the dashboard's live subset. History is read on demand.
        Keep the old API's seven-day window for clients that don't request compact frames.
        """
        t = now()
        db = self.rdb
        if compact:
            jobs = db.q("SELECT * FROM jobs WHERE archived_at IS NULL AND state!='finished' ORDER BY created_at DESC")
            jobs += db.q("SELECT * FROM jobs WHERE archived_at IS NULL AND state='finished' "
                         "ORDER BY COALESCE(ended_at,updated_at,created_at) DESC,id DESC LIMIT 20")
            # Keep context for current work even when its owner has signed off. Old inactive
            # sessions without work are looked up with their runs in History.
            sessions = db.q("SELECT * FROM sessions WHERE status='active' OR last_heartbeat>? "
                            "OR id IN (SELECT session_id FROM tabs) "
                            "OR id IN (SELECT session_id FROM jobs WHERE archived_at IS NULL AND state!='finished') "
                            "OR id IN (SELECT session_id FROM leases WHERE status IN ('granted','queued')) "
                            "OR id IN (SELECT session_id FROM jobs WHERE state='finished' AND archived_at IS NULL "
                            "ORDER BY COALESCE(ended_at,updated_at,created_at) DESC,id DESC LIMIT 20) ORDER BY created_at",
                            (t - 3600,))
        else:
            sessions = db.q("SELECT * FROM sessions WHERE status != 'ended' OR ended_at > ? ORDER BY created_at",
                            (t - 86400,))
            jobs = db.q("SELECT * FROM jobs WHERE archived_at IS NULL AND (state != 'finished' OR updated_at > ?) "
                        "ORDER BY created_at DESC", (t - 7 * 86400,))
        leases = db.q("SELECT * FROM leases WHERE status IN ('granted','queued') OR released_at > ? ORDER BY created_at",
                      (t - 3600,))
        tabs = db.q("SELECT * FROM tabs ORDER BY created_at")
        recaps = db.q("SELECT * FROM recaps ORDER BY created_at")
        decisions = db.q("SELECT * FROM decisions ORDER BY created_at")
        baselines = []
        for b in db.q("SELECT * FROM baselines ORDER BY created_at"):
            d = dict(b["data"] or {})
            d.update({"id": b["id"], "tab_id": b["tab_id"], "session_id": b["session_id"], "source": b["source"],
                      "private": b["private"], "created_at": b["created_at"]})
            baselines.append(d)
        reserved = {l["job_id"] for l in leases if l["status"] in ("queued", "granted")}
        for j in jobs:
            self.job_view(j)
            if (j["state"] in ("running", "pausing") and j["backend"] == "mac"
                    and not (j["pid"] or j["launch_pgid"] or j["id"] in reserved)
                    and t - max(j["last_progress_at"] or 0, j["created_at"] or 0) > HEARTBEAT_TIMEOUT_S):
                # A disconnected launcher is not proof of either execution or completion.
                j["unverified"] = True
            if compact:
                self._dashboard_job(j)
        for l in leases:
            l["waiting_since"] = l["created_at"] if l["status"] == "queued" else None
        owners = {s["id"]: s for s in sessions}
        for s in sessions:
            s.update(leases=[], jobs=[], tab_ids=[])
        for key, rows in (("leases", (l for l in leases if l["status"] == "granted")), ("jobs", jobs), ("tab_ids", tabs)):
            for row in rows:
                owner = owners.get(row["session_id"])
                if owner:
                    owner[key].append(row["id"])
        for tb in tabs:
            tb["plan"] = tb["plan"] or []
            tb["health"] = tb["health"] or []
            tb["facts"] = tb["facts"] or []
            tb["recap"] = [r for r in recaps if r["tab_id"] == tb["id"]]
            tb["decisions"] = [d for d in decisions if d["tab_id"] == tb["id"]]
            tb["baselines"] = [b for b in baselines if b["tab_id"] == tb["id"]]
        caps = {r["backend"]: dict(r["data"] or {}, session_id=r["session_id"], private=bool(r.get("private")))
                for r in db.q("SELECT * FROM capacity")}
        versions = db.q("SELECT * FROM versions ORDER BY created_at DESC LIMIT 500")
        for v in versions:
            v["where"] = v.pop("where_", None)
        try:
            import resource
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1048576.0
        except Exception:
            rss = None
        try:
            import psutil
            rss = psutil.Process().memory_info().rss / 1048576.0
        except Exception:
            pass
        st = self.settings()
        return {
            "server": {"version": VERSION, "started_at": self.started_at, "pid": os.getpid(),
                       "rss_mb": round(rss, 1) if rss else None, "uptime_s": round(t - self.started_at),
                       "relay_quarantined": db.one("SELECT COUNT(*) AS n FROM quarantine")["n"],
                       "mac_awake": self.mac_awake, "last_wake_at": self.last_wake_at, "public": False,
                       "publish": {"last_at": self.publish.get("last_at"), "last_ok": self.publish.get("last_ok"),
                                   "last_error": self.publish.get("last_error"), "site_url": st["public_site_url"],
                                   "configured": bool(st["public_site_url"])}},
            "platform": oslayer.PLATFORM,
            "mac": self.mac_view(), "guard": dict(self.guard), "heat": dict(self.heat),
            "mac_history": self.mac_history if compact else (),
            "cpu_cap": dict(self.cpu_cap), "gpu_cap": dict(self.gpu_cap),
            "cloud": {"colab": caps.get("colab"), "kaggle": caps.get("kaggle")},
            "settings": st, "sessions": sessions, "tabs": tabs, "jobs": jobs, "leases": leases,
            "history": db.one("SELECT (SELECT COUNT(*) FROM jobs WHERE state='finished' AND archived_at IS NULL) AS finished, "
                              "(SELECT COUNT(*) FROM jobs WHERE archived_at IS NOT NULL) AS archived, "
                              "(SELECT MAX(archived_at) FROM jobs) AS last_archive_at"),
            "queue": self.queue(db),
            "events": db.q("SELECT * FROM events ORDER BY id DESC LIMIT 200"),
            "flags": db.q("SELECT * FROM flags WHERE resolved_at IS NULL ORDER BY id DESC"),
            "versions": versions, "baselines": baselines,
            "panels": db.q("SELECT * FROM panels ORDER BY updated_at"),
            "metrics": self.metric_series(),
        }

    def job_view(self, j):
        """A job row as the local state and GET /jobs show it: with its progress (0-1), how far the fan
        limit slows it, when it ended (for a job that finished before that was recorded: its last change)
        and, only while its relaunch waits for admission, since when."""
        j["progress"] = self.job_progress(j)
        j.pop("process_db", None)
        j["throttle"] = self.throttle_of(j["id"])
        if j["throttle"]:
            j["throttle_reasons"] = self.throttle_reasons(j["id"])
        j["frozen"] = j["id"] in self._frozen
        j["stop_after_save"] = bool(j.get("stop_after_epoch"))     # "Stop after next save" (local only)
        j["relaunches"] = int(j.get("relaunches") or 0)
        j["ended_at"] = (j.get("ended_at") or j["updated_at"]) if j["state"] == "finished" else None
        j["waiting_since"] = j.get("waiting_since") if j.get("relaunch_wait") and j["state"] == "resuming" else None
        return j

    def jobs_page(self, state=None, before=None, limit=None):
        """GET /jobs with parameters: jobs in `state` (any, if not given) that ended, or last changed,
        before `before` (a unix time), newest first, `limit` at most (default 50, 200 at most). The state
        lists finished jobs for 7 days only; this pages through all of them: ask again with `before` set
        to the last row's ended_at."""
        if state is not None and state not in JOB_STATES:
            raise ApiError(400, "state must be one of %s" % sorted(JOB_STATES))
        limit = 50 if limit is None else limit
        if not 1 <= limit <= 200:
            raise ApiError(400, "limit must be from 1 to 200")
        when = "COALESCE(ended_at, updated_at, created_at)"
        sql, args = "SELECT * FROM jobs WHERE archived_at IS NULL", []
        if state is not None:
            sql += " AND state=?"
            args.append(state)
        if before is not None:
            sql += " AND %s < ?" % when
            args.append(float(before))
        return [self.job_view(j) for j in self.db.q(sql + " ORDER BY %s DESC, rowid DESC LIMIT ?" % when, args + [int(limit)])]

    @staticmethod
    def _dashboard_job(row):
        # Do not stream launch scripts, relay secrets and filesystem paths to
        # every open browser. Local technical details are loaded on demand.
        for key in ("job_token", "token_hash", "resume_cmd", "checkpoint_dir", "cwd",
                    "process_db", "relay_sent", "relay_seq"):
            row.pop(key, None)

    def job_details(self, jid, before=None, limit=20):
        """Local details for one job, including history outside the rolling dashboard window."""
        if not 1 <= limit <= 100 or (before is not None and not 1 <= before < 2**63):
            raise ApiError(400, "expected limit 1 to 100 and a positive event id")
        db = self.rdb
        with db.read_tx():
            j = db.one("SELECT id,cwd,resume_cmd,checkpoint_dir FROM jobs WHERE id=?", (jid,))
            if j is None:
                raise ApiError(404, "unknown job")
            rows = db.q("SELECT id,job_id,created_at,msg,level,source FROM events WHERE job_id=? "
                        "AND id<? ORDER BY id DESC LIMIT ?", (jid, before or 2**63-1, limit+1))
            page = {"events": rows[:limit], "next": rows[limit-1]["id"] if len(rows)>limit else None}
            if before is None:
                cmd = j.get("resume_cmd")
                if isinstance(cmd, str) and cmd:
                    j["resume_cmd"] = scrub_text(cmd[:4096]) + ("…" if len(cmd) > 4096 else "")
                else:
                    j["resume_cmd"] = None
                page["technical"] = j
                # Jobs may reuse the same run name and metric. Never combine
                # separate attempts in a chart for one historical job.
                keys = db.q("SELECT run, name FROM metrics WHERE job_id=? GROUP BY run, name "
                            "ORDER BY MAX(id) DESC LIMIT 4", (jid,))
                page["metrics"] = [self._series(db, r["run"], r["name"], " AND m.job_id=?", (jid,)) for r in keys]
        return page

    def job_history(self, kind="finished", q="", outcome="", cursor="", limit=30, tab_id=""):
        """Search all retained jobs. Use an id tie-breaker so a batch archived together
        can span any number of pages without repeats or skipped rows."""
        if kind not in ("finished", "archived") or not 1 <= limit <= 100:
            raise ApiError(400, "kind must be finished or archived and limit must be 1 to 100")
        if outcome and (kind != "finished" or outcome not in ("done", "failed", "cancelled", "stopped", "refused")):
            raise ApiError(400, "invalid history outcome")
        if len(q) > 200:
            raise ApiError(400, "search is limited to 200 characters")
        when = "j.archived_at" if kind == "archived" else "COALESCE(j.ended_at,j.updated_at,j.created_at)"
        where = ["j.archived_at IS NOT NULL" if kind == "archived" else "j.state='finished' AND j.archived_at IS NULL"]
        args = []
        if outcome:
            where.append("COALESCE(j.end_reason,'done')=?")
            args.append(outcome)
        if tab_id:
            where.append("j.tab_id=?")
            args.append(tab_id)
        if q.strip():
            fields = ("j.label", "j.explanation", "s.name", "j.id", "j.session_id", "j.backend", "t.title")
            where.append("(" + " OR ".join("instr(lower(%s),lower(?))>0" % k for k in fields) + ")")
            args.extend([q.strip()] * len(fields))
        if cursor:
            try:
                stamp, key = cursor.split(":", 1)
                stamp = float(stamp)
                if not math.isfinite(stamp) or not key:
                    raise ValueError()
            except ValueError:
                raise ApiError(400, "invalid history cursor")
            where.append("(%s, j.id) < (?, ?)" % when)
            args.extend((stamp, key))
        sql = ("SELECT j.*, s.name AS session_name, s.task AS session_task, t.title AS tab_title, " + when +
               " AS history_at FROM jobs j LEFT JOIN sessions s ON s.id=j.session_id LEFT JOIN tabs t ON t.id=j.tab_id "
               "WHERE " + " AND ".join(where) + " ORDER BY " + when + " DESC, j.id DESC LIMIT ?")
        rows = self.rdb.q(sql, args + [limit + 1])
        more = len(rows) > limit
        rows = rows[:limit]
        for row in rows:
            self.job_view(row)
            self._dashboard_job(row)
        return {"items": rows, "next": ("%s:%s" % (rows[-1]["history_at"], rows[-1]["id"])) if more else None}

    @staticmethod
    def job_progress(j):
        return (min(1.0, j["step"] / float(j["total_steps"])) if j["total_steps"] and j["step"] is not None
                else (1.0 if j["state"] == "finished" else None))

    # ------------------------------------------------------------------ public snapshot (allowlist)
    def scrub_literals(self):
        """Strings that are replaced wherever they appear in public text: every job token in the DB,
        the macOS user name, and the Mac's host / computer names. Rebuilt for each snapshot
        (public_snapshot reads the names again first)."""
        lit = dict(machine_names())
        for h in {self.hostname, self.hostname.split(".")[0]}:
            if h and len(h) > 2:
                lit.setdefault(h.lower(), "[host]")
        for r in self.rdb.q("SELECT job_token FROM jobs WHERE job_token IS NOT NULL AND job_token != ''"):
            lit[str(r["job_token"]).lower()] = "[secret]"
        for t in list(self.secrets):        # the publish token (app.get_token): it has no telling prefix
            if isinstance(t, str) and len(t) >= 8:
                lit[t.lower()] = "[secret]"
        parts = []
        for k in sorted(lit, key=len, reverse=True):
            # a user name only as a whole word: a short one would otherwise eat parts of other words
            parts.append(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(k) if lit[k] == "[user]" else re.escape(k))
        self._lit = (re.compile("|".join(parts), re.I) if parts else None, lit)
        return self._lit

    def scrub(self, v):
        """What leaves the Mac in a public snapshot goes through here. Best effort, not a guarantee: it
        knows the usual shapes of paths, addresses, names and credentials, and anything it does not
        recognise gets through. What must not be public is marked private; this is the second line."""
        if isinstance(v, str):
            rx, lit = self._lit or self.scrub_literals()
            if rx is not None:
                v = rx.sub(lambda m: lit.get(m.group(0).lower(), "[secret]"), v)
            return scrub_text(v)
        if isinstance(v, (list, tuple)):
            return [self.scrub(x) for x in v]
        if isinstance(v, dict):
            # (a value under a credential-like key is replaced whole: an opaque password matches no pattern)
            return {(self.scrub(k) if isinstance(k, str) else k):
                    ("[secret]" if isinstance(k, str) and k.strip().lower() in SECRET_KEYS else self.scrub(x))
                    for k, x in v.items()}
        return v

    def public_snapshot(self, state=None):
        """Everything is read in one read transaction: owners, records and metric rows all come from
        the same state of the database."""
        # the Computer Name and host name as they are now (the Mac may have been renamed); asked before
        # the read transaction, which holds the read connection
        machine_names(refresh=True)
        self.hostname = _try(socket.gethostname) or self.hostname
        with self.rdb.read_tx():
            return self._public_snapshot(state)

    def _public_snapshot(self, state):
        s = state or self.build_state()
        db = self.rdb
        self.scrub_literals()
        pick = lambda d, keys: {k: self.scrub(d.get(k)) for k in keys if k in d}  # noqa
        # A record is hidden if it is private itself or if its session, tab or job is private or no
        # longer exists. Owners are resolved here, from the DB, every time a snapshot is built: not from
        # the flag stored when the record was written (older rows predate that check, and an owner can
        # change afterwards), and not from the state, which lists only recent sessions and jobs.
        pub_s = {r["id"] for r in db.q(_PUB_S)}
        pub_t = {r["id"] for r in db.q(_PUB_T)}
        all_jobs = db.q("SELECT id, label FROM jobs")
        pub_j = {r["id"] for r in db.q(_PUB_J)}

        def hidden(r):
            return bool(r.get("private") or (r.get("session_id") and r["session_id"] not in pub_s) or
                        (r.get("tab_id") and r["tab_id"] not in pub_t) or
                        (r.get("job_id") and r["job_id"] not in pub_j))

        ok = lambda rows: [r for r in rows if not hidden(r)]  # noqa
        job_ids = {j["id"] for j in s["jobs"] if j["id"] in pub_j}
        tab_ids = {t["id"] for t in s["tabs"] if t["id"] in pub_t}
        # activity written before events carried a job id can only be tied to a hidden job by its
        # quoted label ("'label' is paused"): leave such lines out
        hidden_labels = ["'%s'" % j["label"] for j in all_jobs if j["id"] not in pub_j and len(j["label"] or "") > 2]
        # ...and a line from that time that names no job (a relayed message, free text) may still be about
        # one: if its session owns anything private, it is withheld
        mixed = {r["session_id"] for r in db.q("SELECT session_id FROM jobs WHERE id NOT IN (%s) UNION "
                                               "SELECT session_id FROM tabs WHERE id NOT IN (%s)" % (_PUB_J, _PUB_T))}
        legacy = lambda e: e["id"] < self.legacy_events_before and not e.get("job_id") and e.get("session_id") in mixed  # noqa
        # Records from before owners were recorded (see legacy_rows_before) that name no owner at all,
        # Overview panels and baselines: nothing says whose they were, so while anything is private they
        # are withheld. Anomaly flags from that time were stored without their metric's privacy: one whose
        # series has any row that is not publishable is withheld, and its activity line with it.
        cut = self.legacy_rows_before
        any_private = bool(db.one("SELECT 1 AS x WHERE EXISTS (SELECT 1 FROM sessions WHERE private=1) OR "
                                  "EXISTS (SELECT 1 FROM tabs WHERE private=1) OR EXISTS (SELECT 1 FROM jobs WHERE private=1)"))

        def orphan(r, at):
            return any_private and (r.get(at) or 0) < cut and not (r.get("session_id") or r.get("tab_id") or r.get("job_id"))

        old_flags = db.q("SELECT id, rule, key, msg FROM flags WHERE created_at < ? AND rule IN ('loss_spike','nan','stalled')", (cut,))
        hidden_series = {"%s|%s" % (r["run"], r["name"]) for r in
                         db.q("SELECT DISTINCT run, name FROM metrics m WHERE NOT %s" % PUBLIC_ROW)} if old_flags else set()
        old_flags = [f for f in old_flags if re.sub(r"\|(?:nan|spike|stall)(?:\|private)?$", "", f["key"] or "") in hidden_series]
        hidden_flags = {f["id"] for f in old_flags}
        hidden_flag_lines = {"Anomaly flag: %s" % f["msg"] for f in old_flags}
        # (a relaunch that waited for its lease used to quote why: a quota or a reservation that may have been private)
        quoted = lambda e: e["id"] < self.quoted_events_before and "; waiting: its lease is queued (" in (e["msg"] or "")  # noqa
        old_ok = bool((s.get("settings") or self.settings()).get("publish_unmarked"))     # the user's word (a local setting)
        # An anomaly computed from metric rows is published only while all of its inputs would be (_inputs_public);
        # a line from before that was recorded is told by its words, and withheld
        made_public = lambda lo: self._inputs_public(lo, any_private, old_ok)  # noqa

        def anomaly_ok(e):
            if e.get("inputs_from") is not None:
                return made_public(e["inputs_from"])
            return not _METRIC_FLAG_RE.match(e["msg"] or "")
        events = [e for e in db.q("SELECT * FROM events ORDER BY id DESC LIMIT 600")
                  if not hidden(e) and not legacy(e) and not quoted(e) and not any(l in (e["msg"] or "") for l in hidden_labels)
                  and not (e["id"] < self.legacy_events_before and e["msg"] in hidden_flag_lines) and anomaly_ok(e)][:150]
        # the queue as the public sees it: positions count publishable leases only, and a reason that
        # was decided by a private capacity report is not quoted
        # ...nor is the stored reason published at all: it may have been worked out from a capacity
        # report or a lease that is private (or was, when it was written). The public reason is worked
        # out here, from what this snapshot itself shows: the publishable capacity cards and leases, the
        # Mac's numbers and the guard.
        pub_caps = {b: (c if c and not hidden({"session_id": c.get("session_id"), "private": c.get("private")}) else None)
                    for b, c in s["cloud"].items()}
        pub_granted = [l for l in ok(s["leases"]) if l["status"] == "granted"]
        paused = {j["id"] for j in s["jobs"] if j["id"] in pub_j and
                  (j["desired"] == "paused" or j["state"] in ("paused", "pausing"))}
        queue, ahead = [], set()
        for l in ok(s["queue"]):
            l = dict(l, position=len(queue) + 1)
            if l.get("job_id") in paused:
                queue.append(dict(l, reason="paused while waiting"))
                continue
            fits, why = self._can_grant(l, pub_granted, caps=pub_caps)
            if l["backend"] in ahead:
                why = "waiting behind an earlier request"
            elif fits:      # what holds it back is not something this snapshot shows
                why = "waiting for %s quota" % {"kaggle": "Kaggle", "colab": "Colab"}[l["backend"]] \
                    if l["backend"] in ("kaggle", "colab") else "waiting"
            ahead.add(l["backend"])
            queue.append(dict(l, reason=why))
        rec_keys = ("msg", "source", "created_at")
        snap = {
            "generated_at": now(),
            "server": {"version": VERSION, "public": True, "mac_awake": s["server"]["mac_awake"],
                       "started_at": s["server"]["started_at"],
                       "publish": {"last_at": now()}},
            "platform": oslayer.PLATFORM,
            "mac": pick(s["mac"], ("cpu_pct", "cores", "ram_total_gb", "ram_available_gb", "ram_used_pct", "pressure",
                                   "swap_used_mb", "swap_total_mb", "gpu_pct", "ts")),
            "guard": pick(s["guard"], ("mode", "status", "reason", "headroom_gb", "free_gb")),
            "cloud": {b: (pick(c, ("gpu", "gpu_count", "vram_total_gb", "vram_used_gb", "runtime_left_min",
                                   "weekly_quota_left_h", "weekly_quota_total_h", "reported_at"))
                          if c and not hidden({"session_id": c.get("session_id"), "private": c.get("private")}) else None)
                      for b, c in s["cloud"].items()},
            "sessions": [pick(x, ("id", "name", "task", "priority", "status", "last_heartbeat", "created_at",
                                  "holding", "leases", "jobs", "tab_ids")) for x in ok(s["sessions"])],
            "tabs": [],
            # (a pause for the fan limit is published as a pause, without its reason; see _public_reason)
            "jobs": [pick(dict(j, reason=self._public_reason(j.get("reason"))),
                          ("id", "session_id", "tab_id", "backend", "label", "state", "reason", "end_reason",
                           "needs_mac", "step", "total_steps", "epoch", "progress", "last_checkpoint_at",
                           "last_progress_at", "compute_s", "vram_pct", "created_at", "updated_at"))
                     for j in s["jobs"] if j["id"] in job_ids],
            "leases": [pick(l, ("id", "session_id", "job_id", "backend", "cpu_cores", "ram_gb", "gpu", "vram_gb",
                                "est_minutes", "status", "created_at", "granted_at")) for l in ok(s["leases"])],
            "queue": [pick(l, ("id", "session_id", "session_name", "job_id", "backend", "cpu_cores", "ram_gb", "gpu",
                               "vram_gb", "est_minutes", "status", "reason", "position", "priority", "created_at"))
                      for l in queue],
            "events": [pick(e, ("id", "session_id", "tab_id", "msg", "level", "source", "created_at")) for e in events],
            "flags": [pick(f, ("id", "session_id", "job_id", "tab_id", "rule", "msg", "created_at")) for f in ok(s["flags"])
                      if f["id"] not in hidden_flags and (f.get("rule") not in METRIC_RULES or made_public(f.get("inputs_from")))],
            "versions": [pick(v, ("id", "artifact", "version", "kind", "session_id", "tab_id", "metric", "change",
                                  "source", "created_at")) for v in ok(s["versions"])],
            "baselines": [], "panels": [], "metrics": {},
        }
        bkeys = ("id", "tab_id", "metric", "value", "source", "source_url", "title", "authors", "year", "comparable",
                 "setup", "note", "run", "created_at")
        lease_ids = {l["id"] for l in snap["leases"]}
        for x in snap["sessions"]:      # don't list ids of hidden jobs/tabs/leases either
            x["jobs"] = [i for i in x.get("jobs") or [] if i in job_ids]
            x["tab_ids"] = [i for i in x.get("tab_ids") or [] if i in tab_ids]
            x["leases"] = [i for i in x.get("leases") or [] if i in lease_ids]
        for t in s["tabs"]:
            if t["id"] not in tab_ids:
                continue
            # rows stored before text fields were coerced on write get the same treatment here
            dicts = lambda rows: [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []  # noqa
            idea = t.get("idea") if isinstance(t.get("idea"), dict) and not t["idea"].get("private") else None
            # what the tab held before the visibility boundary stays on the Mac unless the user included it
            fresh = lambda at: old_ok or (t.get(at) or 0) >= self.boundary["at"]  # noqa
            health, plan, facts = ((t[k] if fresh(at) else []) for k, at in (
                ("health", "health_checked_at"), ("plan", "plan_at"), ("facts", "facts_at")))
            snap["tabs"].append({
                "id": t["id"], "session_id": t["session_id"], "title": self.scrub(text(t["title"], 300)), "source": t["source"],
                "created_at": t["created_at"], "updated_at": t["updated_at"],
                "idea": pick(clean_idea(idea), ("idea", "why", "success", "source")) if idea else None,
                "plan": [pick(clean_plan_item(p), ("step", "state", "note", "source")) for p in ok(dicts(plan))],
                "health": [pick(clean_health_item(h), ("metric", "now", "expected", "verdict", "why", "checked_at", "source"))
                           for h in ok(dicts(health))],
                "health_checked_at": t.get("health_checked_at") if fresh("health_checked_at") else None,
                "recap": [pick(r, rec_keys) for r in ok(t["recap"]) if old_ok or r["id"] >= self.boundary["recaps"]],
                "decisions": [pick(d, ("id", "what", "why", "source", "created_at")) for d in ok(t["decisions"])],
                "facts": [pick(dict(f, label=text(f.get("label"), 300), value=scalar(f.get("value"))),
                               ("label", "value", "source")) for f in ok(dicts(facts))],
                "baselines": [pick(clean_baseline(b), bkeys) for b in ok(t["baselines"])]})
        snap["baselines"] = [pick(clean_baseline(b), bkeys) for b in ok(s["baselines"]) if not orphan(b, "created_at")]
        snap["panels"] = [pick(dict(p, title=text(p.get("title"), 300), spec=public_spec(p.get("kind"), p.get("spec"))),
                               ("panel_id", "tab_id", "title", "kind", "spec", "source", "zone", "updated_at"))
                          for p in ok(s["panels"]) if not orphan(p, "updated_at")]
        # the key repeats the run name, so build it from the scrubbed parts (panels look series up by
        # "<run>|<metric>" from their own scrubbed spec)
        snap["metrics"] = {"%s|%s" % (self.scrub(m["run"]), self.scrub(m["name"])):
                           pick(m, ("run", "name", "tab_id", "source", "points", "last", "best"))
                           for m in self.public_metric_series()}
        return snap

    @staticmethod
    def _public_reason(r):
        """A job's reason as the public snapshot shows it. A pause for the fan limit: none. A detached job: the
        generic words, also for a reason an older version stored with the other job's label in it (that job
        may be private). A relaunch that waits: only that it waits (what for can be a local matter: a cap)."""
        if not isinstance(r, str):
            return r
        if r == "heat":
            return None
        if r.startswith(DETACHED):
            return DETACHED_REASON
        if r.startswith(WAITING):
            return WAITING
        return r

    def relay_control_doc(self, j):
        st = self.settings()
        doc = {"job_id": j["id"], "desired": j["desired"] or "running", "reason": j["reason"],
               "state": j["state"], "finished": j["state"] == "finished",
               "cancel": bool(j["cancel_requested"]), "stop_after_epoch": bool(j["stop_after_epoch"]),
               "stop_after_save": bool(j["stop_after_epoch"]),
               "exit_after_save": bool(j["exit_after_save"]),
               # A paused Kaggle job is never released for keep-warm (null = never): nothing has shown yet
               # that a Kaggle relaunch finds its checkpoints again. It keeps its runtime until Resume, or
               # until Kaggle's own session limit ends it. Colab is told the setting.
               "keep_warm_minutes": None if j["backend"] == "kaggle" else st["keep_warm_minutes"],
               "needs_mac": bool(j["needs_mac"]),
               "pause_on_sleep": bool(st["pause_cloud_on_sleep"]), "mac_asleep": not self.mac_awake,
               # (see control; the fan limit never slows a cloud job: its throttle is always 0)
               "expected_step": int(j["step"] or 0), "fresh_start": bool(j.get("fresh_start")),
               "accept_older": bool(j.get("accept_older")), "throttle": self.throttle_of(j["id"]),
               "min_restore_step": self.min_restore_step(j), "updated_at": now()}
        slug = self.kaggle_slug(j)
        if slug:        # mlp.py restores from this notebook's own previous output under /kaggle/input, and from nothing else there
            doc["kaggle_slug"] = slug
        return doc

    def kaggle_slug(self, j):
        """"<user>/<notebook>" of a Kaggle job when the coordinator knows it: resume_cmd is the slug, or
        the notebook folder it names has one as `id` in kernel-metadata.json. Else None."""
        if j["backend"] != "kaggle" or not j["resume_cmd"]:
            return None
        kind, target = self.kaggle_target(j["resume_cmd"])
        slug = None
        if kind == "slug":
            slug = target
        elif kind == "folder":
            try:
                with open(os.path.join(target, "kernel-metadata.json")) as f:
                    meta = json.load(f)
                slug = meta.get("id") if isinstance(meta, dict) else None
            except (OSError, ValueError):
                slug = None
        return slug if isinstance(slug, str) and re.match(r"^[\w.-]+/[\w.-]+$", slug) and ".." not in slug else None

    def apply_relay_items(self, jid, items, which):
        """Apply drained relay items of one of a job's two lists, oldest first: "p" (state, progress and
        event items; the caller runs this on the event loop, in line with the HTTP handlers) or "m"
        (metrics items, the bulk; the caller runs it in a worker thread). Each item is applied exactly
        once: with what it changes, the item's relay sequence number is stored on the job
        (jobs.relay_seq), in the same transaction, and an item that is not newer than that is skipped.
        So the relay can keep items until they are acknowledged and hand them out again if the
        acknowledgement was lost. Items without `seq` (an older relay, which deletes what it returns)
        are always applied. -> True when every item was applied or deliberately skipped (the caller
        may acknowledge them); False when the database failed: nothing more is applied and nothing may
        be acknowledged, the items come again with the next drain."""
        for it in items:
            if not isinstance(it, dict):
                continue
            seq = it.get("seq") if isinstance(it.get("seq"), (int, float)) and not isinstance(it.get("seq"), bool) else None
            for attempt in ("apply", "set aside"):
                try:
                    with self.db.write_tx():
                        j = self.job(jid, must=False)
                        if j is None:
                            break
                        mark = dict(j["relay_seq"]) if isinstance(j.get("relay_seq"), dict) else {}
                        at, last, last_at = fnum(it.get("received_at")), mark.get(which), mark.get(which + "t")
                        if seq is not None and last is not None and seq <= last and not (
                                at is not None and last_at is not None and at > last_at + RELAY_SEQ_RESET_S):
                            break           # applied before: its acknowledgement did not reach the relay
                        if attempt == "apply":
                            self.apply_relay_item(jid, it)
                        else:               # it could not be applied (rolled back): kept in the quarantine table instead
                            self._quarantine(j, it.get("kind", "progress"), it, failed)
                        if seq is not None:
                            mark[which] = seq
                            if at is not None:
                                mark[which + "t"] = max(at, last_at or 0)
                            self.db.update("jobs", "id", jid, {"relay_seq": mark})
                    break
                except sqlite3.OperationalError:
                    LOG.exception("relay items for %s: database error, will be fetched again", jid)
                    return False
                except ApiError:
                    break                   # refused on purpose (e.g. a state the job cannot take): skipped
                except Exception as e:      # a bad item: it is set aside by itself, the others are applied, all may be acknowledged
                    if attempt != "apply":
                        LOG.exception("relay item for %s could not even be set aside", jid)
                        return False
                    failed = e
        return True

    def _quarantine(self, j, kind, item, err):
        """A relay item, or one metric row of one, that could not be applied: stored as it came (table
        quarantine, kept QUARANTINE_KEEP_DAYS), counted, logged by kind and error type only (never its
        content), and said once an hour per job. The caller acknowledges it like an applied one."""
        try:
            body = json.dumps(item, default=str)[:20000]
        except (TypeError, ValueError):
            body = str(item)[:20000]
        self.db.insert("quarantine", {"job_id": j["id"], "kind": str(kind)[:40], "item": body,
                                      "error": ("%s: %s" % (type(err).__name__, err))[:300], "created_at": now()})
        LOG.warning("relay %s for %s set aside (%s)", str(kind)[:40], j["id"], type(err).__name__)
        self.flag("quarantine", "%s|quarantine" % j["id"],
                  "a report from '%s' could not be stored and was set aside (the rest was applied)" % j["label"],
                  session_id=j["session_id"], job_id=j["id"], tab_id=j["tab_id"], cooldown=3600, private=True)

    def apply_relay_item(self, jid, item):
        """One buffered progress item from a cloud job (via the Vercel relay)."""
        kind = item.get("kind", "progress")
        j = self.job(jid, must=False)
        if j is None:
            return
        if kind == "event":
            self.event(item.get("msg", ""), level=item.get("level", "info"), session_id=j["session_id"], tab_id=j["tab_id"],
                       private=bool(j["private"]) or bool(item.get("private")), job_id=jid)
        elif kind == "metrics":
            for m in item.get("metrics") or []:
                if not isinstance(m, dict) or m.get("name") is None:
                    continue
                m = dict(m, session_id=j["session_id"], tab_id=j["tab_id"], job_id=jid)
                m.setdefault("run", j["label"])
                if item.get("private"):         # the item is private: so is every metric in it
                    m["private"] = True
                try:
                    with self.db.savepoint():   # row by row: one that cannot be stored does not undo the others
                        self.insert_metric(m)
                except sqlite3.OperationalError:
                    raise                       # the database, not the row: nothing is acknowledged
                except Exception as e:
                    self._quarantine(j, "metric", m, e)
        else:
            if item.get("state") == "running" and j["desired"] == "paused":
                item = dict(item)
                item.pop("state")      # stale report: the job will see desired=paused on its next poll
            self.progress(jid, item, via_relay=True)
