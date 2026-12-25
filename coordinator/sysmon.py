"""Cheap readings of this machine: CPU, RAM, swap, memory pressure and GPU use, about once a second.
macOS: swap and pressure from sysctl (no process is started), the GPU from ioreg. Windows: performance counters
(win32.py). Linux: /proc, and nvidia-smi or the amdgpu driver for the GPU."""
import ctypes
import ctypes.util
import glob
import re
import shutil
import subprocess
import time

import psutil

from . import oslayer

if oslayer.MACOS:
    _libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)


class _XswUsage(ctypes.Structure):
    _fields_ = [
        ("xsu_total", ctypes.c_uint64),
        ("xsu_avail", ctypes.c_uint64),
        ("xsu_used", ctypes.c_uint64),
        ("xsu_pagesize", ctypes.c_uint32),
        ("xsu_encrypted", ctypes.c_bool),
    ]


def _sysctl_struct(name, struct):
    size = ctypes.c_size_t(ctypes.sizeof(struct))
    rc = _libc.sysctlbyname(name.encode(), ctypes.byref(struct), ctypes.byref(size), None, 0)
    if rc != 0:
        raise OSError(ctypes.get_errno(), "sysctlbyname %s failed" % name)
    return struct


def swap_usage_mb():
    """Same numbers as `sysctl vm.swapusage` (total, used) in MB."""
    s = _sysctl_struct("vm.swapusage", _XswUsage())
    return s.xsu_total / 1048576.0, s.xsu_used / 1048576.0


def pressure_level():
    """kern.memorystatus_vm_pressure_level: 1 normal, 2 warn, 4 critical."""
    v = _sysctl_struct("kern.memorystatus_vm_pressure_level", ctypes.c_int())
    return {1: "normal", 2: "warn", 4: "critical"}.get(v.value, "normal")


def _linux_pressure(vm):
    """From the kernel's own measure (how long programs waited for memory in the last 10 s), and from what is free."""
    some = full = 0.0
    try:
        with open("/proc/pressure/memory") as f:
            for line in f:
                m = re.match(r"(some|full) avg10=([\d.]+)", line)
                if m:
                    some, full = (float(m.group(2)), full) if m.group(1) == "some" else (some, float(m.group(2)))
    except (OSError, ValueError):
        pass                        # (an old kernel, or switched off: judged by free memory alone)
    free = vm.available / float(vm.total or 1)
    if full > 10 or free < 0.03:
        return "critical"
    return "warn" if some > 10 or free < 0.07 else "normal"


_GPU_RE = re.compile(rb'"Device Utilization %"=(\d+)')
_gpu_cache = {"t": 0.0, "v": None}
_smi = shutil.which("nvidia-smi") if oslayer.LINUX else None


def _read_gpu():
    if oslayer.WINDOWS:
        return oslayer.win32.gpu_pct()
    if oslayer.MACOS:
        out = subprocess.run(["/usr/sbin/ioreg", "-r", "-d", "1", "-c", "IOAccelerator"], capture_output=True, timeout=3).stdout
        m = _GPU_RE.search(out)
        return int(m.group(1)) if m else None
    if _smi:
        out = subprocess.run([_smi, "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"], capture_output=True,
                             text=True, timeout=3).stdout
        busy = [int(x) for x in out.split() if x.isdigit()]
    else:
        busy = []
        for path in glob.glob("/sys/class/drm/card*/device/gpu_busy_percent"):
            with open(path) as f:
                busy.append(int(f.read()))
    return max(busy) if busy else None


def gpu_pct(max_age=6.0):
    now = time.time()
    if now - _gpu_cache["t"] < max_age:
        return _gpu_cache["v"]
    _gpu_cache["t"] = now
    try:
        _gpu_cache["v"] = _read_gpu()
    except Exception:
        _gpu_cache["v"] = None
    return _gpu_cache["v"]


psutil.cpu_percent(None)  # prime


def sample(gpu_fast=False):
    vm = psutil.virtual_memory()
    try:
        if not oslayer.MACOS:
            raise OSError
        swap_total, swap_used = swap_usage_mb()
    except OSError:
        sw = psutil.swap_memory()
        swap_total, swap_used = sw.total / 1048576.0, sw.used / 1048576.0
    try:
        pressure = pressure_level() if oslayer.MACOS else oslayer.win32.pressure() if oslayer.WINDOWS else _linux_pressure(vm)
    except OSError:
        pressure = "normal"
    return {
        "cpu_pct": round(psutil.cpu_percent(None), 1),
        "cores": psutil.cpu_count(logical=True),
        "ram_total_gb": round(vm.total / 1073741824.0, 2),
        # psutil 'available' on macOS = free + inactive (+ purgeable)
        "ram_available_gb": round(vm.available / 1073741824.0, 2),
        "ram_used_pct": round(vm.percent, 1),
        "pressure": pressure,
        "swap_used_mb": round(swap_used, 1),
        "swap_total_mb": round(swap_total, 1),
        "gpu_pct": gpu_pct(max_age=0.0 if gpu_fast else 6.0),
        "ts": time.time(),
    }
