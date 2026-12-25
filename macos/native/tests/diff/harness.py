"""Two coordinators side by side: start them, send both the same requests, compare everything.

What is compared after every step: the answers (status, JSON, some headers), every row of every table, GET /state,
and the states of the test processes. Random ids, pids and tokens are matched pairwise (the first time two of them
meet they are bound to each other, from then on they must always meet); times may differ by TOL seconds.
"""
import ctypes
import ctypes.util
import http.client
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

import psutil

HERE = os.path.dirname(os.path.abspath(__file__))
NATIVE = os.path.abspath(os.path.join(HERE, "..", ".."))
REPO = os.path.abspath(os.path.join(NATIVE, "..", ".."))
PY = os.path.join(REPO, "venv", "bin", "python")
TMP = os.path.realpath(os.environ.get("TMPDIR") or "/tmp")
PORTS = range(7809, 7830)
TOL = 1.5
BOOT_TOL = 15.0             # what is stamped while an instance starts (the two do not start in the same instant)
SAMPLE = {"cpu_pct": 12.0, "cores": 10, "ram_total_gb": 64.0, "ram_available_gb": 40.0, "ram_used_pct": 37.5,
          "pressure": "normal", "swap_used_mb": 0.0, "swap_total_mb": 0.0, "gpu_pct": 5}
JSON_COLS = {"idea", "plan", "health", "facts", "spec", "data", "payload", "value", "resources", "relay_seq", "item"}
TABLES = ("sessions", "tabs", "jobs", "leases", "events", "outbox", "flags", "metrics", "recaps", "decisions", "versions",
          "baselines", "panels", "settings", "capacity", "kv", "quarantine")
ID = re.compile(r"(?<![A-Za-z0-9])[stjl]_[0-9a-f]{12}(?![0-9A-Za-z])")
TOK = re.compile(r"(?<![A-Za-z0-9])[stjl]_[0-9a-f]{12}(?![0-9A-Za-z])|\d+(?:\.\d+)?(?:e[+-]?\d+)?")
PID_KEYS = {"pid", "launch_pgid", "waiter_pid", "child_pid"}
# measured from the running process or the real load, not from the requests: only their type is compared
LOOSE = {"rss_mb", "uptime_s"}
BOOT = {"started_at", "at", "legacy_rows_before", "visibility_boundary"}
APPROX = {"controlled_pct": 0.7, "uncontrolled_pct": 0.7}


class Difference(Exception):
    def __init__(self, path, ref, got, what=""):
        Exception.__init__(self, path)
        self.path, self.ref, self.got, self.what = path, ref, got, what


class Stop(Exception):
    """Enough differences, or an instance is gone: the scenario ends here."""


# ------------------------------------------------------------------------------------------------ processes
_libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib", use_errno=True)


def background(pid):
    buf = (ctypes.c_int32 * 24)()
    if _libproc.proc_pidinfo(int(pid), 4, ctypes.c_uint64(0), ctypes.byref(buf), ctypes.sizeof(buf)) != ctypes.sizeof(buf):
        return False
    return buf[23] <= 4


def proc_state(pid, started):
    try:
        p = psutil.Process(pid)
        st = p.status()
        if st == psutil.STATUS_ZOMBIE or abs(p.create_time() - started) > 0.01:
            return "gone"
        return ("stopped" if st == psutil.STATUS_STOPPED else "runs") + ("/bg" if background(pid) else "")
    except psutil.Error:
        return "gone"


class Spawned(object):
    """A test process of one side: its own session and group, no terminal."""

    def __init__(self, cmd, own_group=True):
        self.p = subprocess.Popen(["/bin/sh", "-c", "exec " + cmd if " & " not in cmd and ";" not in cmd else cmd],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=own_group, cwd=TMP)
        self.pid, self.group = self.p.pid, own_group
        kids = cmd.count(" & ")
        end = time.time() + 5
        while time.time() < end:
            try:
                me = psutil.Process(self.pid)
                got = me.children(recursive=True)
                if len(got) >= kids and (kids or me.name() != "sh"):
                    break
            except psutil.Error:
                break
            time.sleep(0.005)
        else:
            got = []
        self.members = []
        for pid in [self.pid] + sorted(c.pid for c in got):
            try:
                self.members.append((pid, psutil.Process(pid).create_time()))
            except psutil.Error:
                self.members.append((pid, 0))

    def state(self):
        self.p.poll()
        return [proc_state(p, s) for p, s in self.members]

    def kill(self, sig=signal.SIGKILL):
        for pid, started in self.members:
            if proc_state(pid, started) != "gone":
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
        if sig == signal.SIGKILL:
            if self.group and self.p.poll() is None:
                try:
                    os.killpg(self.pid, sig)
                except OSError:
                    pass
            self.p.wait()


# ------------------------------------------------------------------------------------------------ instances
class Instance(object):
    def __init__(self, kind, port, binary=None, extra_env=None):
        assert port in PORTS
        self.kind, self.port, self.binary = kind, port, binary
        self.home = tempfile.mkdtemp(prefix="mlpdiff-%d-" % port, dir=TMP)
        self.db_path = os.path.join(self.home, "state.db")
        self.log_path = os.path.join(self.home, "server.log")
        self.extra_env = extra_env or {}
        self.conn = self.sql = self.proc = None
        self.rows, self.version, self.log_at = {}, None, 0

    def start(self):
        s = socket.socket()
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", self.port))
        except OSError:
            raise SystemExit("port %d is in use" % self.port)
        finally:
            s.close()
        env = {k: v for k, v in os.environ.items() if not k.startswith("MLP_")}
        env.update(MLP_TEST="1", MLP_HOME=self.home, MLP_DB=self.db_path, MLP_PORT=str(self.port), MLP_NO_SLEEPWATCH="1",
                   MLP_BASE=REPO,        # (else the native one looks for the dashboard in ~/.ml-progress)
                   PYTHONPYCACHEPREFIX=os.path.join(TMP, "mlpdiff-pycache"), **self.extra_env)
        cmd = [PY, os.path.join(HERE, "pyref.py")] if self.kind == "ref" else [self.binary]
        self.proc = subprocess.Popen(cmd, env=env, cwd=self.home, stdin=subprocess.DEVNULL, stdout=open(self.log_path, "ab"),
                                     stderr=subprocess.STDOUT, start_new_session=True)

    def ready(self, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            if self.proc.poll() is not None:
                raise Stop("%s instance did not start (exit status %s)\n%s" % (self.kind, self.proc.returncode, self.log_tail()))
            try:
                if self.request("GET", "/health")[0] == 200:
                    return
            except (OSError, http.client.HTTPException):
                self.close_conn()
            time.sleep(0.02)
        raise Stop("%s instance: no answer from /health in %d s\n%s" % (self.kind, timeout, self.log_tail()))

    def close_conn(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def request(self, method, path, data=None, headers=None, timeout=30):
        h = {"Host": "127.0.0.1:%d" % self.port}
        if data is not None:
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        for attempt in (0, 1):
            fresh = self.conn is None
            if fresh:
                self.conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
            try:
                self.conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
                for k, v in h.items():
                    self.conn.putheader(k, v.replace("{PORT}", str(self.port)) if isinstance(v, str) else v)
                if data is not None or method in ("POST", "PUT"):
                    self.conn.putheader("Content-Length", str(len(data or b"")))
                self.conn.endheaders(data or b"")
                r = self.conn.getresponse()
                out = r.read()
                if r.will_close:
                    self.close_conn()
                return r.status, {k.lower(): v for k, v in r.getheaders()}, out
            except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError):
                self.close_conn()
                if fresh or attempt:        # (an idle kept-alive connection may be closed by the server: once more)
                    raise

    def tables(self):
        """{table: rows} of what may have changed since the last call, or {} when nothing was written."""
        if self.sql is None:
            self.sql = sqlite3.connect("file:%s?mode=ro" % self.db_path, uri=True, isolation_level=None, timeout=5)
            self.cols = {t: [r[1] for r in self.sql.execute("PRAGMA table_info(%s)" % t)] for t in TABLES}
        v = self.sql.execute("PRAGMA data_version").fetchone()[0]
        if v == self.version:
            return self.rows
        self.version = v
        self.sql.execute("BEGIN")
        try:
            self.rows = {t: self.sql.execute("SELECT * FROM %s ORDER BY rowid" % t).fetchall() for t in TABLES}
        finally:
            self.sql.execute("COMMIT")
        return self.rows

    def schema(self):
        self.tables()
        out = {}
        for typ, name in self.sql.execute("SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite%' ORDER BY type, name"):
            if typ == "index" and self.sql.execute("SELECT sql LIKE 'CREATE UNIQUE%' FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()[0]:
                typ = "unique index"
            out["%s %s" % (typ, name)] = [list(r[1:]) for r in self.sql.execute("PRAGMA %s_info(%s)" % (typ.split()[-1], name))] \
                if typ.split()[-1] in ("table", "index") else None
        return out

    def log_new(self):
        try:
            with open(self.log_path, "rb") as f:
                f.seek(self.log_at)
                s = f.read()
        except OSError:
            return ""
        self.log_at += len(s)
        return s.decode("utf-8", "replace")

    def log_tail(self, n=12):
        try:
            with open(self.log_path, "rb") as f:
                return "\n".join(f.read().decode("utf-8", "replace").splitlines()[-n:])
        except OSError:
            return ""

    def stop(self):
        """SIGTERM as launchd sends it. -> how it went: "clean" (status 0, or the signal itself, as uvicorn
        ends; launchd: KeepAlive true starts it again either way), or what else happened."""
        self.close_conn()
        if self.sql is not None:
            self.sql.close()
            self.sql = None
        if self.proc is None:
            return None
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
                return "had to be killed (still running 8 s after SIGTERM)"
        return "clean" if self.proc.returncode in (0, -signal.SIGTERM) else "exit status %s" % self.proc.returncode

    def destroy(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        shutil.rmtree(self.home, ignore_errors=True)


# ------------------------------------------------------------------------------------------------ comparing
class Matcher(object):
    """Compares two values. `diffs`: what differs; `soft`: what differs without mattering to a JSON reader."""

    def __init__(self, homes):
        self.ab, self.ba, self.names, self.counts = {}, {}, {}, {}
        self.opaque = []            # (ref string, other string, name): job tokens and their hashes
        self.homes = homes
        self.diffs, self.soft = [], []

    def bind(self, a, b, kind):
        if a in self.ab or b in self.ba:
            return self.ab.get(a) == b and self.ba.get(b) == a
        self.ab[a], self.ba[b] = b, a
        self.counts[kind] = self.counts.get(kind, 0) + 1
        self.names[a] = self.names[b] = "%s%d" % (kind, self.counts[kind])
        return True

    def show(self, v):
        """A value with the canonical names in place of the random ones, for people."""
        s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
        for a, b, name in self.opaque:
            s = s.replace(a, name).replace(b, name)
        for h in self.homes:
            s = s.replace(h, "<HOME>")
        return ID.sub(lambda m: self.names.get(m.group(0), m.group(0)), s)

    def add(self, path, a, b, what=""):
        self.diffs.append(Difference(path, a, b, what))

    def number(self, a, b, key, boot=False):
        if a == b:
            return True
        if max(abs(a), abs(b)) >= 2 ** 63 and abs(a - b) <= 1e-15 * abs(a):
            self.soft.append(Difference("(whole numbers beyond 64 bits)", a, b, ""))
            return True
        if key in APPROX:
            return abs(a - b) <= APPROX[key]
        if key in ("step_rate",):
            return abs(a - b) <= 0.05 * max(abs(a), abs(b))
        if a > 1e12 and b > 1e12:
            return abs(a - b) <= 1000 * BOOT_TOL                # (milliseconds: publish_rev)
        if a > 1e9 and b > 1e9:
            return abs(a - b) <= (BOOT_TOL if boot or key in BOOT else TOL)
        return isinstance(a, int) and isinstance(b, int) and self.ab.get(a) == b

    def text(self, a, b, key):
        if a == b:
            return True
        for x, y, name in self.opaque:
            a, b = a.replace(x, name), b.replace(y, name)
        a, b = a.replace(self.homes[0], "<HOME>"), b.replace(self.homes[1], "<HOME>")
        if a == b:
            return True
        if TOK.sub("\0", a) != TOK.sub("\0", b):
            return False
        for x, y in zip(TOK.findall(a), TOK.findall(b)):
            if x == y:
                continue
            if x[1:2] == "_" and y[1:2] == "_":
                if x[0] != y[0] or not self.bind(x, y, x[0]):
                    return False
            elif x[1:2] == "_" or y[1:2] == "_":
                return False
            else:
                fx, fy = float(x), float(y)
                if fx == fy and fx >= 2 ** 63:
                    continue
                if fx == int(fx) and fy == int(fy) and self.ab.get(int(fx)) == int(fy):
                    continue                                    # a pid in a line of text
                if not (fx > 1e9 and fy > 1e9 and abs(fx - fy) <= (1000 * TOL if fx > 1e12 else TOL)):
                    return False
        return True

    def cmp(self, a, b, path, key=None):
        if key in LOOSE and type(a) is type(b):
            return
        if key == "process_db":
            if (a is None) != (b is None) or (b is not None and not re.match(r"^\d+-\d+$", b)):
                self.add(path, a, b)
            return
        if key in PID_KEYS and type(a) is int and type(b) is int:
            if a != b and not self.bind(a, b, "pid"):
                self.add(path, a, b, "another process than the one matched before")
            return
        if key in ("job_token", "token_hash") and isinstance(a, str) and isinstance(b, str):
            if a not in self.ab and b not in self.ba and len(a) == len(b) and re.match(r"^[\w-]+$", b):
                self.bind(a, b, "token" if key == "job_token" else "hash")
                self.opaque.append((a, b, self.names[a]))
            elif self.ab.get(a) != b:
                self.add(path, a, b, "token mismatch")
            return
        if isinstance(a, dict) and isinstance(b, dict):
            if any(ID.search(k) for k in b if k not in a):          # ({job id: state}, {"<job id>|loss": series})
                b = {ID.sub(lambda m: self.ba.get(m.group(0), m.group(0)), k): v for k, v in b.items()}
            for k in a:
                if k not in b:
                    self.add("%s.%s" % (path, k), a[k], "<missing>")
            for k in b:
                if k not in a:
                    self.add("%s.%s" % (path, k), "<missing>", b[k])
            both = [k for k in a if k in b]
            if both != [k for k in b if k in a]:
                self.soft.append(Difference(path, list(a), list(b), "order of keys"))
            for k in both:
                if k == "tab_id" and "points" in a and a[k] and b[k]:
                    continue                                        # (a series over several tabs names the one with the largest random id)
                self.cmp(a[k], b[k], "%s.%s" % (path, k), k)
        elif isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b):
                self.add(path + ".length", len(a), len(b), "ref %s\n         got %s" % (self.show(a)[:600], self.show(b)[:600]))
                return
            for i, (x, y) in enumerate(zip(a, self.ties(a, b))):
                self.cmp(x, y, "%s[%d]" % (path, i), key)
        elif isinstance(a, str) and isinstance(b, str):
            if not self.text(a, b, key):
                self.add(path, a, b)
        elif type(a) in (int, float) and type(b) in (int, float):
            if not self.number(a, b, key):
                self.add(path, a, b)
            elif type(a) is not type(b):
                if abs(a) >= 2 ** 63:       # by design: the native value type has 64-bit whole numbers and doubles
                    self.soft.append(Difference("(whole numbers beyond 64 bits)", a, b, ""))
                else:
                    self.add(path, repr(a), repr(b), "int or float")
        elif type(a) is not type(b) or a != b:
            self.add(path, a, b)

    def ties(self, a, b):
        """b, with rows of exactly the same time in the order of a: SQL orders those by their random ids."""
        if not all(isinstance(x, dict) and isinstance(x.get("id"), str) for x in a + b):
            return b
        at = {x["id"]: x for x in b}
        want = [at.get(self.ab.get(x["id"])) for x in a]
        if want == b or None in want or len(at) != len(b):
            return b
        for x, y in zip(want, b):
            if x is not y and not any(x.get(k) is not None and x.get(k) == y.get(k) for k in ("archived_at", "ended_at", "created_at", "requested_at")):
                return b
        return want

    def cell(self, a, b, path, col):
        """One database cell. JSON text: the values are compared, and that it is written as json.dumps writes it."""
        if col in JSON_COLS and isinstance(a, str) and isinstance(b, str):
            try:
                pa = json.loads(a)
            except ValueError:
                pa = None
            if pa is not None or a == "null":
                try:
                    pb = json.loads(b)
                except ValueError:
                    return self.add(path, a, b, "not JSON")
                n = len(self.diffs)
                self.cmp(pa, pb, path, col)
                if len(self.diffs) == n and a == json.dumps(pa) and b != json.dumps(pb):
                    self.add(path, a, b, "JSON text is not what json.dumps writes")
                return
        self.cmp(a, b, path, col)


# ------------------------------------------------------------------------------------------------ the DSL
class Pair(object):
    """A value that is not the same on both sides (an id, a pid). Usable in bodies as it is and in f-strings."""

    def __init__(self, both, a, b):
        self.v = (a, b)
        both.pairs.append(self)
        self.tag = "\x02%d\x03" % (len(both.pairs) - 1)

    def __str__(self):
        return self.tag

    def __format__(self, spec):
        return self.tag


class Resp(object):
    """An answer (or a part of one) of both sides."""

    def __init__(self, both, a, b, status=None):
        self.both, self.a, self.b, self.status = both, a, b, status

    def __getitem__(self, k):
        try:
            a, b = self.a[k], self.b[k]
        except (KeyError, IndexError, TypeError):
            raise Stop("the answer has no %r: ref %s, got %s" % (k, str(self.a)[:200], str(self.b)[:200]))
        if isinstance(a, (dict, list)) and isinstance(b, (dict, list)):
            return Resp(self.both, a, b)
        return a if a == b and type(a) is type(b) else Pair(self.both, a, b)

    def __len__(self):
        return len(self.a)


class Both(object):
    def __init__(self, ports, binary=None, ref_ref=False, max_diffs=1, ignore=(), strict_order=False, env=None, verbose=False):
        self.i = [Instance("ref", ports[0], extra_env=env),
                  Instance("ref" if ref_ref else "native", ports[1], binary, extra_env=env)]
        self.m = Matcher([x.home for x in self.i])
        self.pairs, self.procs, self.history, self.launched = [], [], [], {}
        self.serious = 0
        self.found, self.soft, self.max_diffs, self.ignore = [], {}, max_diffs, [re.compile(x) for x in ignore]
        self.known, self.cur, self.moved = {}, dict(SAMPLE), [0, 0]
        self.strict_order, self.verbose, self.steps, self.auto_state = strict_order, verbose, 0, True
        self.dir = tempfile.mkdtemp(prefix="mlpdiff-work-", dir=TMP)     # a folder both sides may use (cwd of jobs)

    # ---- life
    def start(self, tick=1):
        for x in self.i:
            x.start()
        for x in self.i:            # (whoever is up first stops its loops first: they start 2 s after the start)
            x.ready()
            x.request("POST", "/_test", b'{"auto": false}')
        self.m.bind(self.i[0].proc.pid, self.i[1].proc.pid, "server")
        a, b = self.i[0].schema(), self.i[1].schema()
        for k in [k for k in b if k not in a and k.startswith("index ")]:
            del b[k]                # (the native one adds plain indexes: no difference to any reader or writer; unique ones would show)
        self.m.cmp(a, b, "schema")
        self.test(auto=False, sample=self.cur, **({"tick": tick} if tick else {}))
        return self

    def stop(self):
        """Both are told to stop; nothing may be left stopped, nobody may need a SIGKILL."""
        self.note("SIGTERM to both")
        res = [x.stop() for x in self.i]
        if res[0] != res[1]:
            self.m.add("exit after SIGTERM", res[0], res[1])
        self.compare_procs()
        self.report()

    def close(self):
        for p in self.procs:
            for s in p.v_proc:
                s.kill()
        for (side, pgid), started in self.launched.items():     # what the instances launched themselves (resume_cmd)
            try:
                if abs(psutil.Process(pgid).create_time() - started) < 0.01 and os.getpgid(pgid) == pgid:
                    os.killpg(pgid, signal.SIGKILL)
            except (psutil.Error, OSError):
                pass
        for x in self.i:
            x.close_conn()
            x.destroy()
        shutil.rmtree(self.dir, ignore_errors=True)

    # ---- substitution
    def sub(self, v, side):
        if isinstance(v, Pair):
            return v.v[side]
        if isinstance(v, str):
            return re.sub("\x02(\\d+)\x03", lambda m: str(self.pairs[int(m.group(1))].v[side]), v) if "\x02" in v else v
        if isinstance(v, dict):
            return {self.sub(k, side): self.sub(x, side) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [self.sub(x, side) for x in v]
        return v

    def note(self, line):
        if os.getppid() == 1:
            raise SystemExit("the runner is gone")          # (a worker process; whoever stopped the runner wants no more tests)
        self.history.append(line)
        if self.verbose:
            print("    " + line)

    # ---- requests
    def req(self, method, path, body=None, raw=None, headers=None, state=None, soft_body=False):
        self.steps += 1
        res = []
        for side, x in enumerate(self.i):
            data = raw if raw is not None else None if body is None else json.dumps(self.sub(body, side)).encode()
            try:
                res.append(x.request(method, self.sub(path, side), data, headers))
            except (OSError, http.client.HTTPException) as e:
                time.sleep(0.1)
                rc = x.proc.poll()
                res.append((None, {}, ("no answer: %s%s" % (type(e).__name__, "; the process has exited: %s" % rc
                                                            if rc is not None else "")).encode()))
        (sa, ha, a), (sb, hb, b) = res
        shown = body if raw is None else raw[:200].decode("latin-1") + ("… (%d bytes)" % len(raw) if len(raw) > 200 else "")
        shown = "" if shown is None else " " + self.sub(json.dumps(shown, ensure_ascii=False) if raw is None else repr(shown), 0) \
            if raw is not None else " " + json.dumps(self.sub(shown, 0), ensure_ascii=False)
        self.note("%s %s%s%s -> %s" % (method, self.m.show(self.sub(path, 0)), self.m.show(shown)[:700],
                                       " " + json.dumps(headers) if headers else "", sa))
        if sa != sb:
            self.m.add("status", sa, sb, "ref %s\n         got %s" % (a[:300].decode("utf-8", "replace"), b[:300].decode("utf-8", "replace")))
        for k in ("x-frame-options", "content-security-policy", "x-content-type-options", "cache-control"):
            if ha.get(k) != hb.get(k):
                self.m.add("header " + k, ha.get(k), hb.get(k))
        ct = [h.get("content-type", "").split(";")[0] for h in (ha, hb)]
        if ct[0] != ct[1]:
            self.m.add("header content-type", ct[0], ct[1])
        try:
            ja = json.loads(a)
        except ValueError:
            ja = a.decode("utf-8", "replace")
        try:
            jb = json.loads(b)
        except ValueError:
            jb = b.decode("utf-8", "replace")
        if sa == sb:
            if sa == 422 or soft_body:          # FastAPI's own words for a bad query value: only the status counts
                pass
            elif sa == 400 and all(isinstance(x, dict) and str(x.get("error")).startswith("bad input: ") for x in (ja, jb)):
                if ja != jb:                    # (the words of a Python exception)
                    self.m.soft.append(Difference("(words after 'bad input:') " + re.sub(r"\d+", "N", ja["error"]), ja["error"], jb["error"], ""))
            else:
                self.m.cmp(ja, jb, "body")
        if sb is None and self.i[1].proc.poll() is not None or sa is None:
            self.report()
            raise Stop("instance gone")
        self.compare_db()
        self.compare_procs()
        if (self.auto_state if state is None else state) and method != "GET":
            self.compare_state()
        if self.settle and self.m.diffs and path == "/_test" and body.get("tick"):
            self.m.diffs, self.known = [], {}               # (everything is looked at again)
            time.sleep(0.25)
            for x in self.i:
                x.request("POST", "/_test", b'{"tick": 3}')
            self.compare_db()
            self.compare_procs()
            self.compare_state()
            self.ticks += 3
            self.note("(3 more ticks)")
        self.report()
        return Resp(self, ja, jb, sa)

    def get(self, path, **kw):
        return self.req("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.req("POST", path, body, **kw)

    def put(self, path, body=None, **kw):
        return self.req("PUT", path, body, **kw)

    def delete(self, path, body=None, **kw):
        return self.req("DELETE", path, body, **kw)

    def fetch(self, path):
        """GET on both, compared, not in the history unless it differs."""
        n, ns = len(self.m.diffs), len(self.m.soft)
        out = [x.request("GET", self.sub(path, k)) for k, x in enumerate(self.i)]
        if out[0][0] != out[1][0]:
            self.m.add("GET %s status" % path, out[0][0], out[1][0], out[1][2][:300].decode("utf-8", "replace"))
        else:
            try:
                self.m.cmp(json.loads(out[0][2]), json.loads(out[1][2]), "GET " + path + " ")
            except ValueError:
                self.m.cmp(out[0][2].decode("utf-8", "replace"), out[1][2].decode("utf-8", "replace"), "GET " + path + " ")
        return len(self.m.diffs) == n and len(self.m.soft) == ns

    def compare_state(self):
        self.fetch("/state")

    def check(self):
        """Every way to look at it."""
        for p in ("/state", "/state?compact=1", "/publish/preview", "/jobs", "/sessions", "/tabs", "/leases", "/settings",
                  "/events", "/metrics", "/jobs?limit=50", "/job-history", "/job-history?kind=archived"):
            self.fetch(p)
        ids = [r[0] for r in self.i[0].tables()["jobs"]][-6:]
        for j in ids:
            other = self.m.ab.get(j)
            if other is None:
                continue
            p = Pair(self, j, other)
            for tail in ("", "/control", "/details"):
                self.fetch("/jobs/%s%s" % (p, tail))
        self.report()

    # ---- /_test
    def test(self, **kw):
        if not self.settle:
            return self.post("/_test", kw)
        n = kw.pop("tick", 0)
        if kw.get("clock_add") or kw.get("wall_add"):
            while self.ticks % 3:
                self._tick()
        r = self._tick(**kw) if n else self.post("/_test", kw)
        for _ in range(n - 1):
            r = self._tick()
        return r

    def _tick(self, **kw):
        self.ticks += 1
        return self.post("/_test", dict(kw, tick=1))

    # For fuzz.py: every third tick looks for processes that have exited, right after the guard may have sent a signal. Whether
    # it sees the effect of that signal already is a race, with other words and flags in the database. Signals are due after
    # some time, so: with settle, ticks are sent one by one and the clock only jumps when the next two ticks do not look. What
    # is left: a difference after a tick that three more ticks remove does not count.
    settle, ticks = False, 0

    def tick(self, n=1, one_by_one=False):
        if one_by_one:
            for _ in range(n):
                self.test(tick=1)
        elif n:
            return self.test(tick=n)

    def clock(self, s, tick=0):
        self.moved[0] += s
        return self.test(clock_add=s, **({"tick": tick} if tick else {}))

    def nap(self, s):
        """The Mac slept for s seconds without telling anybody: only the wall clock moves."""
        self.test(tick=1)
        self.moved[1] += s
        self.test(wall_add=s)
        return self.test(tick=1)

    def sample(self, tick=0, **kw):
        self.cur.update(kw)
        return self.test(sample=self.cur, **({"tick": tick} if tick else {}))

    def fan(self, *rpm, **kw):
        t = kw.pop("tick", 0)
        s = {"fans": [{"rpm": r, "min": kw.get("min", 1200), "max": kw.get("max", 5777)} for r in rpm],
             "thermal": kw.get("thermal", "nominal"), "ok": kw.get("ok", True), "fans_known": kw.get("known", len(rpm))}
        return self.test(fan=s, **({"tick": t} if t else {}))

    def slow(self, n=1):
        return self.test(slow=n)

    # ---- processes
    def spawn(self, cmd="sleep 300", own_group=True):
        ps = [Spawned(cmd, own_group) for _ in self.i]
        p = Pair(self, ps[0].pid, ps[1].pid)
        p.v_proc = ps
        for (x, _), (y, _) in zip(ps[0].members, ps[1].members):
            self.m.bind(x, y, "pid")
        self.procs.append(p)
        self.note("spawn %r -> %s" % (cmd, self.m.names[ps[0].pid]))
        return p

    def kill(self, p, sig=signal.SIGKILL):
        self.note("kill -%d %s (and its children)" % (sig, self.m.names[p.v[0]]))
        for s in p.v_proc:
            s.kill(sig)

    def compare_procs(self):
        for p in self.procs:
            end = time.time() + 3.0         # (a signal takes a moment; a job run in slices is stopped only part of the time)
            while True:
                a, b = (s.state() for s in p.v_proc)
                if a == b or time.time() > end:
                    break
                time.sleep(0.03)
            if a != b:
                self.m.add("process %s" % self.m.names[p.v[0]], a, b, "state of the test process and its children")

    def expect(self, p, state, timeout=4):
        """Wait until the process is in this state on both sides (the comparison itself is done anyway)."""
        end = time.time() + timeout
        while time.time() < end:
            got = [s.state()[0].split("/")[0] for s in p.v_proc]
            if got == [state, state]:
                return
            time.sleep(0.03)
        self.m.add("process %s" % self.m.names[p.v[0]], "expected: " + state, "ref %s, got %s" % tuple(got), "by the scenario")
        self.report()

    def wire(self, data, parts=1, wait=1.0):
        """Bytes as they are on a connection of their own ("{PORT}" replaced), in `parts` pieces. Compared: the status codes and
        bodies of all answers, and whether the connection was closed."""
        def talk(x):
            d = data.replace(b"{PORT}", str(x.port).encode())
            with socket.create_connection(("127.0.0.1", x.port), timeout=5) as c:
                n = max(1, len(d) // parts)
                for i in range(0, len(d), n):
                    try:
                        c.sendall(d[i:i + n])
                    except OSError:
                        break
                    if parts > 1:
                        time.sleep(0.02)
                got, end, closed = b"", time.time() + wait, False
                while time.time() < end:
                    c.settimeout(max(0.01, min(0.25 if got else wait, end - time.time())))
                    try:
                        b = c.recv(65536)
                    except socket.timeout:
                        if got:
                            break
                        continue
                    except OSError:
                        closed = True
                        break
                    if not b:
                        closed = True
                        break
                    got += b
            out = []
            while got:
                head, _, rest = got.partition(b"\r\n\r\n")
                m = re.search(rb"(?i)content-length: *(\d+)", head)
                n = int(m.group(1)) if m else 0 if head.startswith(b"HTTP/1.1 100") else len(rest)
                body = rest[:n].decode("utf-8", "replace")
                try:
                    body = json.loads(body)
                except ValueError:
                    pass
                status = head.split(b" ")[1].decode() if b" " in head else repr(head[:80])
                out.append([status, "(any words)" if status == "400" and isinstance(body, str) else body])
                got = rest[n:]
            return {"answers": out, "closed": closed}
        self.steps += 1
        self.note("on the wire: %r%s" % (data[:300], " … (%d bytes)" % len(data) if len(data) > 300 else ""))
        self.m.cmp(talk(self.i[0]), talk(self.i[1]), "body")
        self.compare_db()
        self.report()

    # ---- things that take a while
    def later(self, method, path, body=None):
        """Send on both sides in the background; .join() compares the answers. (Other requests can go on meanwhile.)"""
        self.note("%s %s … (in the background)" % (method, self.m.show(self.sub(path, 0))))
        return Later(self, method, path, body)

    def stream(self, path):
        self.note("open %s" % path)
        return Stream(self, path)

    def restart(self, crash=False, sql=(), tick=1):
        """Stop both (SIGTERM, or SIGKILL with crash=True), run the statements on their databases, start them again on the
        same home folder with the same clock offsets. sql: statements, or (statement, args) with Pairs in args."""
        self.note("%s both%s, start again" % ("SIGKILL" if crash else "SIGTERM", ", then %d SQL statements" % len(sql) if sql else ""))
        for side, x in enumerate(self.i):
            x.close_conn()
            if crash:
                x.proc.kill()
                x.proc.wait()
            rc = x.stop()
            if not crash and rc != "clean":
                self.m.add("exit after SIGTERM", "clean", rc, "%s instance" % ("first", "second")[side])
        self.report()
        self.compare_procs()        # (what was frozen runs again: let go on the way out, or by the watchdog)
        self.report()
        for side, x in enumerate(self.i):
            if sql:
                con = sqlite3.connect(x.db_path, isolation_level=None)
                for q in sql:
                    q, args = q if isinstance(q, tuple) else (q, ())
                    con.execute(self.sub(q, side), [self.sub(a, side) for a in args])
                con.close()
            x.version = None
            x.start()
        self.known, self.ticks = {}, 0
        for x in self.i:
            x.ready()
            x.request("POST", "/_test", b'{"auto": false}')
        self.m.bind(self.i[0].proc.pid, self.i[1].proc.pid, "server")
        self.test(clock_add=self.moved[0], wall_add=self.moved[1], sample=self.cur, **({"tick": tick} if tick else {}))

    # ---- the database
    def compare_db(self):
        for wait in (0, 0.03, 0.1, 0.3, None):
            keep = len(self.m.diffs)
            seen = {}
            self._compare_db(seen)
            if len(self.m.diffs) == keep or wait is None:
                break
            if wait != 0.3:
                del self.m.diffs[keep:]
                time.sleep(wait)
            else:
                break
        self.known.update(seen)

    def _compare_db(self, seen):
        a, b = self.i[0].tables(), self.i[1].tables()
        for t in TABLES:
            ra, rb = a.get(t, []), b.get(t, [])
            ca, cb = self.i[0].cols[t], self.i[1].cols[t]
            if len(ra) != len(rb):
                self.m.add("db.%s: number of rows" % t, len(ra), len(rb), "last rows\n         ref %s\n         got %s" % (
                    [self.m.show(dict(zip(ca, r))) for r in ra[-2:]], [self.m.show(dict(zip(cb, r))) for r in rb[-2:]]))
            for i, (x, y) in enumerate(zip(ra, rb)):
                if self.known.get((t, i)) == (x, y):
                    continue
                da, dbb = dict(zip(ca, x)), dict(zip(cb, y))
                for c in ca:
                    if c in dbb:
                        self.m.cell(da[c], dbb[c], "db.%s[%s].%s" % (t, self.m.names.get(da[ca[0]], da[ca[0]]), c), c)
                seen[(t, i)] = (x, y)
        for side, x in enumerate((a, b)):
            col = {c: k for k, c in enumerate(self.i[side].cols["jobs"])}
            for r in x.get("jobs", []):
                if r[col["launch_pgid"]] and r[col["launch_started"]]:
                    self.launched[(side, r[col["launch_pgid"]])] = r[col["launch_started"]]

    # ---- results
    def report(self):
        """Turn what the matcher found into findings; stop the scenario when there are enough. A wrong answer that leaves the
        same data behind does not stop it (up to 12 of those), anything else does unless max_diffs says otherwise."""
        for d in self.m.soft:
            self.soft.setdefault(re.sub(r"\[[^]]*\]", "[]", d.path), d)
        if self.strict_order:
            self.m.diffs.extend(self.m.soft)
        self.m.soft = []
        minor = all(d.path.startswith(("body", "status", "header", "GET ")) for d in self.m.diffs)
        last = re.sub(r"[stjl]\d+\b", "x", self.history[-1].split(" {")[0].split(" -> ")[0]) if self.history else ""
        for d in self.m.diffs:
            g = re.sub(r"\[[^]]*\]", "[]", d.path)
            if minor:
                g = "%s of %s" % (g, last)
            if any(r.search(g) or r.search("%s: %s | %s" % (g, d.ref, d.got)) for r in self.ignore) or g in [x["group"] for x in self.found]:
                continue
            self.found.append({"group": g, "path": self.m.show(d.path), "ref": self.m.show(d.ref)[:1500], "got": self.m.show(d.got)[:1500],
                               "what": d.what, "history": list(self.history), "step": len(self.history),
                               "log": "\n".join(self.i[1].log_new().splitlines()[-14:])})
        self.m.diffs = []
        self.i[1].log_new()
        self.serious += not minor
        if self.serious >= self.max_diffs or len(self.found) >= 12 + self.max_diffs:
            raise Stop("differs")


class Later(object):
    def __init__(self, both, method, path, body):
        self.both, self.what, self.res = both, "%s %s" % (method, path), [None, None]

        def run(side, x):
            c = http.client.HTTPConnection("127.0.0.1", x.port, timeout=40)
            try:
                t0 = time.time()
                c.request(method, both.sub(path, side), json.dumps(both.sub(body, side)) if body is not None else b"")
                r = c.getresponse()
                self.res[side] = (r.status, r.read(), time.time() - t0)
            except (OSError, http.client.HTTPException) as e:
                self.res[side] = (None, str(e).encode(), 0)
            finally:
                c.close()
        self.ts = [threading.Thread(target=run, args=(k, x), daemon=True) for k, x in enumerate(both.i)]
        for t in self.ts:
            t.start()

    def join(self, timeout=30):
        for t in self.ts:
            t.join(timeout)
        both = self.both
        both.note("… answer of %s" % both.m.show(both.sub(self.what, 0)))
        a, b = [r or (None, b"no answer", 0) for r in self.res]
        both.m.cmp(a[0], b[0], "status")
        if abs(a[2] - b[2]) > 3:
            both.m.add("seconds to answer", round(a[2], 1), round(b[2], 1))
        try:
            both.m.cmp(json.loads(a[1]), json.loads(b[1]), "body")
        except ValueError:
            both.m.add("body", a[1].decode("utf-8", "replace")[:300], b[1].decode("utf-8", "replace")[:300])
        both.compare_db()
        both.compare_procs()
        both.compare_state()
        both.report()


class Stream(object):
    """GET /stream on both sides."""

    def __init__(self, both, path):
        self.both, self.buf, self.socks, self.heads = both, [b"", b""], [], []
        for x in both.i:
            s = socket.create_connection(("127.0.0.1", x.port), timeout=5)
            s.sendall(("GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nAccept: text/event-stream\r\n\r\n" % (path, x.port)).encode())
            self.socks.append(s)
        for side in (0, 1):
            while b"\r\n\r\n" not in self.buf[side]:
                self._more(side)
            head, self.buf[side] = self.buf[side].split(b"\r\n\r\n", 1)
            head = head.decode("latin-1").lower().split("\r\n")
            self.heads.append({"status": head[0].split(" ", 2)[1],
                               **{k: v for k, v in (h.split(": ", 1) for h in head[1:]) if k in
                                  ("content-type", "cache-control", "x-frame-options", "x-content-type-options", "x-accel-buffering")}})
        both.m.cmp(self.heads[0], self.heads[1], "stream headers")
        both.report()

    def _more(self, side):
        d = self.socks[side].recv(65536)
        if not d:
            raise Stop("the stream of the %s instance ended" % ("first", "second")[side])
        self.buf[side] += d

    def _frame(self, side, event, end):
        """The next frame of this kind (chunk sizes are dropped: they are lines of hex digits between the chunks)."""
        while time.time() < end:
            raw = re.sub(rb"(?:^|\r\n)[0-9a-fA-F]+\r\n", b"", self.buf[side])
            m = re.search(rb"event: " + event.encode() + rb"\ndata: ([^\n]*)\n\n", raw)
            if m:
                self.buf[side] = raw[m.end():]
                return json.loads(m.group(1))
            self.socks[side].settimeout(max(0.05, end - time.time()))
            try:
                self._more(side)
            except socket.timeout:
                break
        return None

    def frame(self, event="state", timeout=4, last=False):
        """Compare the next frame of this kind. last=True: the last one that comes within a second (frames may be merged)."""
        self.both.note("stream: next %r frame" % event)
        got = []
        for side in (0, 1):
            f = self._frame(side, event, time.time() + timeout)
            while last and f is not None:
                g = self._frame(side, event, time.time() + 0.7)
                if g is None:
                    break
                f = g
            got.append(f)
        self.both.m.cmp(got[0], got[1], "stream " + event)
        self.both.report()
        return got[0]

    def close(self):
        for s in self.socks:
            s.close()


def pretty(f, limit=40):
    h = f["history"]
    out = []
    if len(h) > limit:
        out.append("      … %d earlier steps" % (len(h) - limit))
    out += ["      %3d  %s" % (len(h) - min(len(h), limit) + k + 1, x) for k, x in enumerate(h[-limit:])]
    out += ["    differs at: %s" % f["path"], "         ref %s" % f["ref"], "         got %s" % f["got"]]
    if f["what"]:
        out.append("         (%s)" % f["what"])
    if f["log"]:
        out += ["    log of the second instance:"] + ["         " + x[:300] for x in f["log"].splitlines()]
    return "\n".join(out)
