"""What differs between macOS, Windows and Linux, in one place. The rest of the coordinator (and bin/mlp) calls these.

macOS and Linux have process groups and signals; on Windows coordinator/win32.py builds the same from job objects.
Signals are plain numbers here because Windows' `signal` module lacks half of them."""
import os
import re
import signal
import subprocess
import sys
import time

import psutil

WINDOWS = os.name == "nt"
MACOS = sys.platform == "darwin"
LINUX = sys.platform.startswith("linux")
PLATFORM = "windows" if WINDOWS else "macos" if MACOS else "linux"
PC = {"windows": "PC", "macos": "Mac"}.get(PLATFORM, "computer")       # what texts call this machine



def words(text):
    """A text for the user, written for a Mac, with this machine's name for itself."""
    if MACOS:
        return text
    return re.sub(r"\bMac\b", lambda m: PC if m.start() else PC[0].upper() + PC[1:], text)


if WINDOWS:
    from coordinator import win32
    SIGTERM, SIGKILL, SIGSTOP, SIGCONT = win32.SIGTERM, win32.SIGKILL, win32.SIGSTOP, win32.SIGCONT
else:
    win32 = None
    SIGTERM, SIGKILL, SIGSTOP, SIGCONT = signal.SIGTERM, signal.SIGKILL, signal.SIGSTOP, signal.SIGCONT

# How far swap may grow before the memory guard acts, in MB. Windows moves unused memory to its page file early
# (that alone is no shortage), macOS only when it has to.
SWAP_GROWTH_MB = {"windows": 1024, "macos": 64}.get(PLATFORM, 256)
BACKGROUND = not LINUX      # a process can be put at background priority and back (Linux needs root for the way back)
FANS = MACOS                # fan speeds can be read, so there can be a limit for them
# Memory that always stays free, unless the user sets another number: an eighth of what there is, 2 to 8 GB
RAM_RESERVE_GB = max(2, min(8, round(psutil.virtual_memory().total / 2 ** 30 / 8)))


# ---- signals and process groups
def getpgid(pid):
    return win32.getpgid(pid) if WINDOWS else os.getpgid(pid)


def getpgrp():
    return os.getpid() if WINDOWS else os.getpgrp()


def kill(pid, sig):
    return win32.kill(pid, sig) if WINDOWS else os.kill(pid, sig)


def killpg(pgid, sig):
    return win32.killpg(pgid, sig) if WINDOWS else os.killpg(pgid, sig)


def launch(command, cwd, env, log):
    """Start a shell command as the leader of a session and process group of its own, without a terminal. -> Popen"""
    if WINDOWS:
        return win32.spawn_group(command, console=False, shell=True, cwd=cwd, env=env, stdout=log, stderr=log,
                                 stdin=subprocess.DEVNULL)
    return subprocess.Popen(command, shell=True, cwd=cwd, env=env, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                            start_new_session=True)


def job_path(home, path):
    """PATH for a job the coordinator starts itself (it may run with a bare one)."""
    if WINDOWS:
        return path or ""
    extra = ["/opt/homebrew/bin"] if MACOS else []
    return ":".join(extra + ["/usr/local/bin", os.path.join(home, ".local", "bin"), path or "/usr/bin:/bin"])


def terminal(p):
    """The controlling terminal of a psutil.Process. Windows has no job control, so stopping a process there never
    hands a terminal back to a shell: none."""
    return None if WINDOWS else p.terminal()


# ---- this machine
def host_names():
    """Names of this machine besides its host name (they are taken out of what is published)."""
    names = []
    if MACOS:
        for key in ("ComputerName", "LocalHostName"):
            try:
                names.append(subprocess.run(["/usr/sbin/scutil", "--get", key], capture_output=True, text=True,
                                            timeout=3).stdout.strip())
            except (OSError, subprocess.SubprocessError):
                pass
    elif WINDOWS:
        names.append(os.environ.get("COMPUTERNAME", ""))
    return names


def awake_clock():
    """Seconds that do not advance while the machine sleeps (macOS' and Linux' monotonic clocks already do that)."""
    return win32.awake_clock() if WINDOWS else time.monotonic()


# ---- secrets
def read_secret(service, account, folder):
    """A stored token, or None: the Keychain on a Mac, else a file only this user can read, <folder>/<service>.token."""
    if MACOS:
        try:
            r = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", service, "-a", account, "-w"],
                               capture_output=True, text=True, timeout=5)
            return r.stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            return None
    try:
        with open(os.path.join(folder, service + ".token"), encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def process_name(p):
    """A process's program name in lower case, without a login shell's "-" and Windows' ".exe"."""
    return plain_name(p.name())


def plain_name(name):
    name = (name or "").lstrip("-").lower()
    return name[:-4] if WINDOWS and name.endswith((".exe", ".cmd", ".bat")) else name
