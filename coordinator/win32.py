"""Windows side of coordinator/oslayer.py: process groups, stop/continue, background priority, readings.

Windows has no process groups, SIGSTOP or SIGTERM. What the coordinator needs of them is built from:

- A process group is a *Job Object* named after its leader (pid and creation time). `mlp run` and the coordinator start
  a command suspended, put it into its job object and only then let it run, so every process it ever starts is a member.
  A job object only groups here: it never kills anything by itself (no KILL_ON_JOB_CLOSE).
- Stop / continue is NtSuspendProcess / NtResumeProcess on every member. Suspends are counted by Windows, so what this
  process has suspended is remembered and resumed exactly once.
- "Please exit" is Ctrl+Break for a group (console programs exit; mlp.py saves first), or a named event that mlp.py and
  the coordinator listen on. Without either, the process is ended.
- Background priority is the IDLE priority class plus Windows' power throttling (EcoQoS), undone the same way.

Run as a program it is one of the small helpers: `break <pid>`, `watchdog`, `awake <seconds>`.
Needs only ctypes and psutil.
"""
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from ctypes import wintypes as W

import psutil

SIGTERM, SIGKILL, SIGCONT, SIGSTOP = 15, 9, 18, 19
KILLED = 137                                    # exit code of what is ended by force, as a shell shows a SIGKILL
CTRL_EXIT = 0xC000013A                          # exit code of a program ended by Ctrl+C / Ctrl+Break

CREATE_SUSPENDED = 0x4
DETACHED_PROCESS = 0x8
CREATE_NEW_PROCESS_GROUP = 0x200
CREATE_BREAKAWAY_FROM_JOB = 0x1000000
CREATE_NO_WINDOW = 0x8000000

_TERMINATE, _SUSPEND_RESUME, _DUP_HANDLE = 0x1, 0x800, 0x40
_SET_INFO, _QUERY_LIMITED, _SYNCHRONIZE = 0x200, 0x1000, 0x100000
_JOB_ALL = 0x1F001F
_IDLE, _NORMAL = 0x40, 0x20
_STILL_ACTIVE = 259

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")
_H, _D, _B, _P = W.HANDLE, W.DWORD, W.BOOL, ctypes.c_void_p


def _sig(dll, name, res, *args):
    f = getattr(dll, name)
    f.restype, f.argtypes = res, list(args)
    return f


_OpenProcess = _sig(k32, "OpenProcess", _H, _D, _B, _D)
_CloseHandle = _sig(k32, "CloseHandle", _B, _H)
_GetProcessTimes = _sig(k32, "GetProcessTimes", _B, _H, *[ctypes.POINTER(ctypes.c_uint64)] * 4)
_GetExitCodeProcess = _sig(k32, "GetExitCodeProcess", _B, _H, ctypes.POINTER(_D))
_TerminateProcess = _sig(k32, "TerminateProcess", _B, _H, W.UINT)
_CreateJobObject = _sig(k32, "CreateJobObjectW", _H, _P, W.LPCWSTR)
_OpenJobObject = _sig(k32, "OpenJobObjectW", _H, _D, _B, W.LPCWSTR)
_AssignProcessToJobObject = _sig(k32, "AssignProcessToJobObject", _B, _H, _H)
_TerminateJobObject = _sig(k32, "TerminateJobObject", _B, _H, W.UINT)
_IsProcessInJob = _sig(k32, "IsProcessInJob", _B, _H, _H, ctypes.POINTER(_B))
_QueryInformationJobObject = _sig(k32, "QueryInformationJobObject", _B, _H, ctypes.c_int, _P, _D, ctypes.POINTER(_D))
_DuplicateHandle = _sig(k32, "DuplicateHandle", _B, _H, _H, _H, ctypes.POINTER(_H), _D, _B, _D)
_GetCurrentProcess = _sig(k32, "GetCurrentProcess", _H)
_GetPriorityClass = _sig(k32, "GetPriorityClass", _D, _H)
_SetPriorityClass = _sig(k32, "SetPriorityClass", _B, _H, _D)
_SetProcessInformation = _sig(k32, "SetProcessInformation", _B, _H, ctypes.c_int, _P, _D)
_CreateEvent = _sig(k32, "CreateEventW", _H, _P, _B, _B, W.LPCWSTR)
_OpenEvent = _sig(k32, "OpenEventW", _H, _D, _B, W.LPCWSTR)
_SetEvent = _sig(k32, "SetEvent", _B, _H)
_WaitForSingleObject = _sig(k32, "WaitForSingleObject", _D, _H, _D)
_GenerateConsoleCtrlEvent = _sig(k32, "GenerateConsoleCtrlEvent", _B, _D, _D)
_AttachConsole = _sig(k32, "AttachConsole", _B, _D)
_FreeConsole = _sig(k32, "FreeConsole", _B)
_GetConsoleCP = _sig(k32, "GetConsoleCP", W.UINT)
_SetThreadExecutionState = _sig(k32, "SetThreadExecutionState", _D, _D)
_QueryUnbiasedInterruptTime = _sig(k32, "QueryUnbiasedInterruptTime", _B, ctypes.POINTER(ctypes.c_uint64))
_NtSuspendProcess = _sig(ntdll, "NtSuspendProcess", ctypes.c_long, _H)
_NtResumeProcess = _sig(ntdll, "NtResumeProcess", ctypes.c_long, _H)


class _Proc(object):
    """An open process handle, closed at the end of the `with` block. Raises OSError like the os functions do."""

    def __init__(self, pid, access):
        self.pid, self.access, self.h = int(pid), access, None

    def __enter__(self):
        self.h = _OpenProcess(self.access, False, self.pid) if self.pid > 0 else None
        if not self.h:
            err = ctypes.get_last_error() if self.pid > 0 else 87
            if err == 87:                       # ERROR_INVALID_PARAMETER: there is no such process
                raise ProcessLookupError(3, "no such process", str(self.pid))
            raise PermissionError(13, "this process cannot be opened (error %d)" % err, str(self.pid))
        return self.h

    def __exit__(self, *_a):
        _CloseHandle(self.h)


def _ticks_of(h):
    a, b, c, d = (ctypes.c_uint64() for _ in range(4))
    return a.value if _GetProcessTimes(h, a, b, c, d) else None


def ticks(pid):
    """The process's creation time (100 ns units): with the pid, its identity. None: no such process, or it has exited."""
    try:
        with _Proc(pid, _QUERY_LIMITED) as h:
            code = _D()
            if _GetExitCodeProcess(h, code) and code.value != _STILL_ACTIVE:
                return None
            return _ticks_of(h)
    except OSError:
        return None


# ----------------------------------------------------------------------------- process groups (job objects)
_groups = {}                    # leader pid -> job object handle
_susp = {}                      # (scope, pid) -> ticks: suspended by this process and not resumed yet
_prio = {}                      # (pid, ticks) -> its priority class before background()
_lock = threading.RLock()


def _job_name(pid, t):
    return "Global\\mlp-pg-%d-%x" % (pid, t)


def _event_name(pid, t):
    return "Global\\mlp-term-%d-%x" % (pid, t)


def _job_pids(h):
    """The live members of a job object, or None if it cannot be read."""
    n = 64
    while True:
        class _List(ctypes.Structure):
            _fields_ = [("assigned", _D), ("listed", _D), ("pids", ctypes.c_size_t * n)]
        buf = _List()
        if _QueryInformationJobObject(h, 3, ctypes.byref(buf), ctypes.sizeof(buf), None):
            return [int(p) for p in buf.pids[:buf.listed] if p]
        if ctypes.get_last_error() != 234 or n > 100000:        # ERROR_MORE_DATA
            return None
        n = max(n * 4, int(buf.assigned) + 64)


def _find_group(pid):
    """The job object handle of the group led by `pid`: known already, or opened by its name."""
    with _lock:
        h = _groups.get(pid)
        if h:
            return h
        t = ticks(pid)
        if t is None:
            return None
        h = _OpenJobObject(_JOB_ALL, False, _job_name(pid, t))
        if h:
            _groups[pid] = h
        return h or None


def spawn_group(args, console=True, **popen):
    """subprocess.Popen, with the new process as the leader of a group of its own. `console`: use this process's
    console if it has one (a job started from a terminal); otherwise the command gets a hidden one of its own."""
    flags = CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED | popen.pop("creationflags", 0)
    if not console or not has_console():
        flags |= CREATE_NO_WINDOW
    p = subprocess.Popen(args, creationflags=flags, **popen)
    h = W.HANDLE(int(p._handle))
    try:
        t = _ticks_of(h)
        job = _CreateJobObject(None, _job_name(p.pid, t)) if t else None
        if job:
            if _AssignProcessToJobObject(job, h):
                # A name lives as long as a handle: the leader gets one, so a restarted coordinator still finds the group.
                _DuplicateHandle(_GetCurrentProcess(), job, h, ctypes.byref(_H()), 0, False, 2)
                with _lock:
                    _groups[p.pid] = job
            else:
                _CloseHandle(job)               # (no group then: the leader and its descendants are used instead)
    finally:
        _NtResumeProcess(h)
    return p


def _tree(pid):
    try:
        p = psutil.Process(pid)
        return [pid] + [c.pid for c in p.children(recursive=True)]
    except psutil.Error:
        return []


def group_pids(pgid):
    """Live members of the group led by `pgid`, without those of a group started inside it. None: cannot be read."""
    pgid = int(pgid)
    h = _find_group(pgid)
    if h is None:
        return _tree(pgid) if ticks(pgid) is not None else []
    pids = _job_pids(h)
    if pids is None:
        return None
    if not pids:
        with _lock:
            if _groups.get(pgid) == h:
                _groups.pop(pgid)
                _CloseHandle(h)
        return []
    have = set(pids)
    with _lock:
        inner = [g for lead, g in _groups.items() if lead != pgid and lead in have]
    for g in inner:
        have -= set(_job_pids(g) or ()) - {pgid}
    return [p for p in pids if p in have]


def getpgid(pid):
    """The leader of the innermost group the process belongs to; 0 when it is in none of ours."""
    pid = int(pid)
    if pid == os.getpid():
        return pid
    if ticks(pid) is None:
        raise ProcessLookupError(3, "no such process", str(pid))
    if _find_group(pid):
        return pid
    with _lock:
        known = list(_groups.items())
    inside = []
    try:
        with _Proc(pid, _QUERY_LIMITED) as hp:
            for lead, job in known:
                yes = _B()
                if _IsProcessInJob(hp, job, yes) and yes.value:
                    inside.append(lead)
    except PermissionError:
        return 0
    if len(inside) > 1:                         # nested: the group whose leader is itself inside the others
        inside.sort(key=lambda lead: len(_job_pids(_groups.get(lead) or 0) or range(1 << 30)))
    return inside[0] if inside else 0


# ----------------------------------------------------------------------------- "signals"
def _suspend(scope, pid):
    t = ticks(pid)
    if t is None:
        return False
    with _lock:
        if _susp.get((scope, pid)) == t:
            return True
        try:
            with _Proc(pid, _SUSPEND_RESUME) as h:
                if _NtSuspendProcess(h) < 0:
                    return False
        except OSError:
            return False
        _susp[(scope, pid)] = t
    return True


def _resume(pid):
    try:
        with _Proc(pid, _SUSPEND_RESUME) as h:
            return _NtResumeProcess(h) >= 0
    except OSError:
        return False


def is_suspended(pid):
    try:
        return psutil.Process(int(pid)).status() == psutil.STATUS_STOPPED
    except psutil.Error:
        return False


def _continue(scope, pids):
    """Resume what this process suspended under `scope`. If it has suspended nothing there, an earlier coordinator may
    have: then every suspended member is resumed. (Not otherwise: a member may be suspended by its own program, e.g. a
    child of Git Bash that is just being set up, and would start too early.)"""
    done = False
    with _lock:
        mine = [k for k in _susp if k[0] == scope]
        for key in mine:
            t = _susp.pop(key)
            if ticks(key[1]) == t:
                done = _resume(key[1]) or done
        others = {k[1] for k in _susp}
    for pid in pids if not mine else ():
        if pid not in others and is_suspended(pid):
            done = _resume(pid) or done
    return done


def _set_term_event(pid):
    t = ticks(pid)
    h = _OpenEvent(0x2, False, _event_name(pid, t)) if t else None
    if not h:
        return False
    try:
        return bool(_SetEvent(h))
    finally:
        _CloseHandle(h)


def on_terminate(callback):
    """Call `callback()` (in a thread) when another program asks this process to exit. -> it is listening."""
    t = ticks(os.getpid())
    h = _CreateEvent(None, True, False, _event_name(os.getpid(), t)) if t else None
    if not h:
        return False

    def wait():
        _WaitForSingleObject(h, 0xFFFFFFFF)
        callback()
    threading.Thread(target=wait, name="mlp-terminate", daemon=True).start()
    return True


def _ctrl_break(pgid, pids):
    """Ctrl+Break for the group: straight away when it shares this process's console, else through a helper that
    joins the group's console for a moment (this process must not: closing that console would end it too)."""
    if has_console():
        try:
            mine = (ctypes.c_uint32 * 512)()
            n = k32.GetConsoleProcessList(mine, 512)
            if any(p in mine[:min(n, 512)] for p in pids) and _GenerateConsoleCtrlEvent(1, pgid):
                return True
        except OSError:
            pass
    for pid in ([pgid] if pgid in pids else []) + [p for p in pids if p != pgid][:3]:
        try:
            r = subprocess.run([python_exe(), os.path.abspath(__file__), "break", str(pid), str(pgid)], timeout=10,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=CREATE_NO_WINDOW)
            if r.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    return False


def _terminate(pid, code=KILLED):
    with _Proc(pid, _TERMINATE) as h:
        return bool(_TerminateProcess(h, code))


def killpg(pgid, sig):
    pgid = int(pgid)
    pids = group_pids(pgid)
    if pids is None:
        raise PermissionError(13, "this group cannot be read", str(pgid))
    if not pids:
        raise ProcessLookupError(3, "no such process group", str(pgid))
    if os.getpid() in pids:
        raise PermissionError(1, "that is this process's own group", str(pgid))
    if sig == 0:
        return
    scope = "g%d" % pgid
    if sig == SIGSTOP:
        ok = False
        for _ in range(6):                      # a member may start another process while it is being stopped
            new = [p for p in group_pids(pgid) or [] if (scope, p) not in _susp]
            if not new:
                break
            ok = [_suspend(scope, p) for p in new].count(True) > 0 or ok
        if not ok and not any(k[0] == scope for k in _susp):
            raise PermissionError(1, "no process of this group could be stopped", str(pgid))
    elif sig == SIGCONT:
        _continue(scope, pids)
    elif sig == SIGKILL:
        for _ in range(20):
            for p in pids:
                try:
                    _terminate(p)
                except OSError:
                    pass
            pids = group_pids(pgid)
            if not pids:
                break
            time.sleep(0.05)
    else:                                       # asked to exit
        told = [p for p in pids if _set_term_event(p)]
        if _ctrl_break(pgid, pids) or told:
            return
        for p in pids:                          # no console and nobody listening: the default action
            try:
                _terminate(p)
            except OSError:
                pass


def kill(pid, sig):
    """One process, never its group. (os.kill would end the process for any signal, even 0.)"""
    pid = int(pid)
    if ticks(pid) is None:
        raise ProcessLookupError(3, "no such process", str(pid))
    if sig == 0:
        return
    if sig == SIGSTOP:
        if not _suspend("p", pid):
            raise PermissionError(1, "this process could not be stopped", str(pid))
    elif sig == SIGCONT:
        with _lock:
            t = _susp.pop(("p", pid), None)
            others = any(k[1] == pid for k in _susp)
        if t is not None and ticks(pid) == t or t is None and not others and is_suspended(pid):
            _resume(pid)
    elif sig == SIGKILL or not _set_term_event(pid):
        _terminate(pid)


# ----------------------------------------------------------------------------- background priority
class _Throttling(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("control", ctypes.c_uint32), ("state", ctypes.c_uint32)]


def _set_priority(pid, cls, eco):
    with _Proc(pid, _SET_INFO | _QUERY_LIMITED) as h:
        if not _SetPriorityClass(h, cls):
            return False
        s = _Throttling(1, 1 if eco else 0, 1 if eco else 0)    # execution speed; control 0 = Windows decides again
        _SetProcessInformation(h, 4, ctypes.byref(s), ctypes.sizeof(s))
        return True


def background(pid, on, prev=None):
    """Background priority on, or back to what it was (`prev`, else as remembered, else normal). -> done."""
    t = ticks(pid)
    if t is None:
        return False
    try:
        if not on:
            return _set_priority(pid, prev or _prio.pop((pid, t), None) or _NORMAL, False)
        with _Proc(pid, _QUERY_LIMITED) as h:
            _prio[(pid, t)] = _GetPriorityClass(h) or _NORMAL
        if len(_prio) > 4000:                   # (processes that exited while they were in the background)
            for key in [k for k in _prio if ticks(k[0]) != k[1]]:
                _prio.pop(key, None)
        return _set_priority(pid, _IDLE, True)
    except OSError:
        return False


def is_background(pid):
    """True / False, or None when it cannot be told."""
    try:
        with _Proc(pid, _QUERY_LIMITED) as h:
            c = _GetPriorityClass(h)
            return None if not c else c == _IDLE
    except OSError:
        return None


# ----------------------------------------------------------------------------- the watchdog
class Watchdog(object):
    """What core.py holds instead of a Popen. One helper process serves every watchdog this coordinator arms: a new
    one only tells it what to look after now. If the coordinator goes away without a word, the helper resumes what is
    suspended at that moment and gives the background processes their priority back."""
    _proc = None
    _gen = 0
    _io = threading.Lock()

    def __init__(self, targets, bg, stopped, extra):
        cfg = {"targets": [], "bg": [], "stopped": [[k, int(p)] for k, p in stopped]}
        for n, (kind, pid, _s) in enumerate(list(targets) + list(extra)):
            t = ticks(pid)
            if t is None and not (kind == "group" and group_pids(pid)):
                if n < len(targets):
                    raise OSError("process %d could not be identified" % pid)
                continue
            cfg["targets"].append([kind, int(pid), t or 0])
        for pid, _s in bg:
            t = ticks(pid)
            if t is not None:
                cfg["bg"].append([int(pid), t, _prio.get((pid, t)) or _NORMAL])
        cls = Watchdog
        with cls._io:
            if cls._proc is None or cls._proc.poll() is not None:
                cls._proc = _popen_free([python_exe(), os.path.abspath(__file__), "watchdog"], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            cls._gen += 1
            self.gen, self.proc, self.stdin = cls._gen, cls._proc, self
            self.proc.stdin.write(b"cfg " + json.dumps(cfg).encode() + b"\n")
            if self.proc.stdout.readline().strip() != b"ok":        # it has the list and knows every process on it
                raise OSError("the watchdog did not answer")
        self.pid = self.proc.pid

    def write(self, data):
        with Watchdog._io:
            if data.strip() == b"x" and self.gen != Watchdog._gen:
                return                          # a newer list has replaced this one already
            self.proc.stdin.write(data)

    def flush(self):
        pass

    def close(self):
        pass

    def poll(self):
        return self.proc.poll()

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.proc.kill()


def _watchdog_main():
    inp, out = sys.stdin.buffer, sys.stdout.buffer
    cfg, held = {"targets": [], "bg": []}, set()
    while True:
        line = inp.readline()
        if not line:
            break
        op, _, rest = line.strip().partition(b" ")
        if op == b"cfg":
            cfg = json.loads(rest.decode())
            held = {(k, p) for k, p in cfg["stopped"]}
            for kind, pid, _t in cfg["targets"]:
                if kind == "group":
                    _find_group(pid)            # keep a handle: the group outlives its leader
            out.write(b"ok\n")
            out.flush()
        elif op in (b"s", b"c"):
            kind, _, pid = rest.decode().partition(" ")
            (held.add if op == b"s" else held.discard)((kind, int(pid)))
        elif op == b"x":
            cfg, held = {"targets": [], "bg": []}, set()
    # the pipe is closed: the coordinator has gone. Resume what it had stopped at that moment, and only that.
    for kind, pid, t in cfg["targets"]:
        if (kind, pid) not in held:
            continue
        for _ in range(8):
            left = [p for p in (group_pids(pid) or [] if kind == "group" else [pid] if ticks(pid) == t else []) if is_suspended(p)]
            if not left:
                break
            for p in left:
                _resume(p)
    for pid, t, prev in cfg["bg"]:
        if ticks(pid) == t:
            background(pid, False, prev)


# ----------------------------------------------------------------------------- readings
class _MemCounters(ctypes.Structure):
    _fields_ = [("cb", _D), ("faults", _D)] + [(n, ctypes.c_size_t) for n in (
        "peak_ws", "ws", "q1", "q2", "q3", "q4", "pagefile", "peak_pagefile", "private", "private_ws")] + [("shared", ctypes.c_uint64)]


_GetProcessMemoryInfo = _sig(k32, "K32GetProcessMemoryInfo", _B, _H, _P, _D)


def footprint(pid):
    """The process's private memory in RAM, in bytes (what Task Manager shows), or None."""
    try:
        with _Proc(pid, _QUERY_LIMITED | 0x10) as h:
            m = _MemCounters()
            m.cb = ctypes.sizeof(m)
            if _GetProcessMemoryInfo(h, ctypes.byref(m), m.cb):
                return int(m.private_ws)
            m.cb = _MemCounters.private_ws.offset           # Windows before 10 22H2
            if _GetProcessMemoryInfo(h, ctypes.byref(m), m.cb):
                return int(min(m.ws, m.private))
    except OSError:
        pass
    return None


class _PerfInfo(ctypes.Structure):
    _fields_ = [("cb", _D)] + [(n, ctypes.c_size_t) for n in (
        "commit", "commit_limit", "commit_peak", "phys", "avail", "cache", "k1", "k2", "k3", "page")] + [
        ("handles", _D), ("processes", _D), ("threads", _D)]


_GetPerformanceInfo = _sig(k32, "K32GetPerformanceInfo", _B, _P, _D)


def pressure():
    """normal | warn | critical, from free RAM and from how much of the memory Windows can promise is promised."""
    p = _PerfInfo()
    p.cb = ctypes.sizeof(p)
    if not _GetPerformanceInfo(ctypes.byref(p), p.cb) or not p.phys or not p.commit_limit:
        return "normal"
    free, commit = float(p.avail) / p.phys, float(p.commit) / p.commit_limit
    if free < 0.03 or commit > 0.97:
        return "critical"
    return "warn" if free < 0.07 or commit > 0.92 else "normal"


class _Gpu(object):
    """The busiest GPU engine, in percent, as Task Manager shows it (performance counter GPU Engine)."""

    def __init__(self):
        self.pdh = ctypes.WinDLL("pdh")
        for name, args in (("PdhOpenQueryW", (_P, _P, _P)), ("PdhAddEnglishCounterW", (_H, W.LPCWSTR, _P, _P)),
                           ("PdhCollectQueryData", (_H,)), ("PdhGetFormattedCounterArrayW", (_H, _D, _P, _P, _P))):
            _sig(self.pdh, name, ctypes.c_uint32, *args)
        self.q, self.c = _H(), _H()
        if self.pdh.PdhOpenQueryW(None, None, ctypes.byref(self.q)) or self.pdh.PdhAddEnglishCounterW(
                self.q, "\\GPU Engine(*)\\Utilization Percentage", None, ctypes.byref(self.c)):
            raise OSError("no GPU counters")
        self.pdh.PdhCollectQueryData(self.q)
        self.at = time.monotonic()

    class _Item(ctypes.Structure):
        _fields_ = [("name", W.LPCWSTR), ("status", _D), ("value", ctypes.c_double)]

    def read(self):
        gap = time.monotonic() - self.at
        if gap < 0.2:                           # a rate needs two readings some time apart
            time.sleep(0.2 - gap)
        if self.pdh.PdhCollectQueryData(self.q):
            return None
        self.at = time.monotonic()
        size, n = _D(0), _D(0)
        self.pdh.PdhGetFormattedCounterArrayW(self.c, 0x200, ctypes.byref(size), ctypes.byref(n), None)
        if not size.value:
            return None
        buf = ctypes.create_string_buffer(size.value + 4096)
        size = _D(len(buf))
        if self.pdh.PdhGetFormattedCounterArrayW(self.c, 0x200, ctypes.byref(size), ctypes.byref(n), buf):
            return None
        total = {}
        for it in ctypes.cast(buf, ctypes.POINTER(self._Item))[:n.value]:
            if it.status in (0, 1) and it.name:
                engine = it.name.partition("_luid_")[2] or it.name       # pid_123_luid_…_phys_0_eng_3_engtype_3D
                total[engine] = total.get(engine, 0.0) + it.value
        return int(round(min(100.0, max(total.values())))) if total else 0


_gpu = {"v": None}


def gpu_pct():
    try:
        if _gpu["v"] is None:
            _gpu["v"] = _Gpu()
        return _gpu["v"].read() if _gpu["v"] else None
    except (OSError, AttributeError, ValueError):
        _gpu["v"] = False                       # no counters on this PC: not asked again
        return None


def awake_clock():
    """Seconds, not counting time spent asleep."""
    t = ctypes.c_uint64()
    return t.value / 1e7 if _QueryUnbiasedInterruptTime(t) else time.monotonic()


# ----------------------------------------------------------------------------- small helpers
def has_console():
    return _GetConsoleCP() != 0


def python_exe():
    """python.exe of this installation (never pythonw.exe: the helpers use their standard streams)."""
    d, name = os.path.split(sys.executable)
    return os.path.join(d, "python.exe") if name.lower() == "pythonw.exe" else sys.executable


def _popen_free(args, **popen):
    """Start a program without a console, outside the job object an agent program may have put us into (that would end
    it together with the agent). Where such a job object does not allow it, inside it."""
    flags = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    try:
        return subprocess.Popen(args, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **popen)
    except PermissionError:
        return subprocess.Popen(args, creationflags=flags, **popen)


def spawn_detached(args, **popen):
    """Start a program that outlives this one and its console. -> Popen"""
    for k in ("stdin", "stdout", "stderr"):
        popen.setdefault(k, subprocess.DEVNULL)
    return _popen_free(args, close_fds=True, **popen)


def keep_awake(on=True):
    """No idle sleep while this thread runs (the screen may still go dark)."""
    _SetThreadExecutionState(0x80000001 if on else 0x80000000)


def screenshot(path, rect=None):
    """The whole desktop (all screens), or x,y,w,h of it, as a PNG file. Raises OSError when there is no desktop."""
    import struct
    import zlib
    u, g = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("gdi32", use_last_error=True)
    try:
        _sig(u, "SetProcessDpiAwarenessContext", _B, _P)(_P(-4))
    except AttributeError:
        pass
    GetDC, ReleaseDC = _sig(u, "GetDC", _H, _H), _sig(u, "ReleaseDC", ctypes.c_int, _H, _H)
    CreateDC, DeleteDC = _sig(g, "CreateCompatibleDC", _H, _H), _sig(g, "DeleteDC", _B, _H)
    CreateBmp = _sig(g, "CreateCompatibleBitmap", _H, _H, ctypes.c_int, ctypes.c_int)
    Select, Delete = _sig(g, "SelectObject", _H, _H, _H), _sig(g, "DeleteObject", _B, _H)
    BitBlt = _sig(g, "BitBlt", _B, _H, *[ctypes.c_int] * 4, _H, ctypes.c_int, ctypes.c_int, _D)
    GetDIBits = _sig(g, "GetDIBits", ctypes.c_int, _H, _H, W.UINT, W.UINT, _P, _P, W.UINT)
    x, y, w, h = rect or [u.GetSystemMetrics(i) for i in (76, 77, 78, 79)]
    screen = GetDC(None)
    if not screen or w <= 0 or h <= 0:
        raise OSError("there is no desktop to capture")
    mem = CreateDC(screen)
    bmp = CreateBmp(screen, w, h)
    old = Select(mem, bmp)
    try:
        if not BitBlt(mem, 0, 0, w, h, screen, x, y, 0x00CC0020 | 0x40000000):
            raise OSError("the desktop cannot be captured (locked, or not the signed-in user's session)")
        Select(mem, old)
        head = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        info = ctypes.create_string_buffer(head, 64)
        data = ctypes.create_string_buffer(w * h * 4)
        if GetDIBits(screen, bmp, 0, h, data, info, 0) != h:
            raise OSError("the picture could not be read")
    finally:
        Delete(bmp)
        DeleteDC(mem)
        ReleaseDC(None, screen)
    raw = memoryview(data.raw)[:w * h * 4]
    rgb = bytearray(w * h * 3)
    rgb[0::3], rgb[1::3], rgb[2::3] = raw[2::4], raw[1::4], raw[0::4]
    rows = b"".join(b"\0" + bytes(rgb[r * w * 3:(r + 1) * w * 3]) for r in range(h))

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))


def _break_main(pid, group):
    _FreeConsole()
    if not _AttachConsole(pid):
        return 2
    return 0 if _GenerateConsoleCtrlEvent(1, group) else 3


def main(argv):
    if argv[:1] == ["break"]:
        return _break_main(int(argv[1]), int(argv[2]))
    if argv[:1] == ["watchdog"]:
        _watchdog_main()
        return 0
    if argv[:1] == ["awake"]:
        keep_awake()
        time.sleep(max(0.0, float(argv[1])))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
