#!/usr/bin/env python3
"""The undocumented call that src/sys.cpp asks IOKit with (mach_msg2_internal), after a macOS update that took it away or changed it: mlpd starts all the same, answers, and reads the GPU through the framework.
gone: a copy of mlpd that asks for it under a name no macOS has. broken: a library put before the program lets it always fail (for the framework as well, so there is nothing to read then).
And nothing else is imported that no header of the SDK names, unless it is a weak import.      usage: python3 tests/update_check.py <mlpd>"""
import json, os, re, shutil, socket, subprocess, sys, tempfile, time, urllib.request

MLPD, NAME = os.path.abspath(sys.argv[1]), b"_mach_msg2_internal\0"
bad = []


def start(what):
    t = tempfile.mkdtemp(prefix="mlpd-update-")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith("MLP")}
    env.update(MLP_TEST="1", MLP_HOME=t, MLP_DB=t + "/state.db", MLP_BASE=t, MLP_PORT=str(port), MLP_NO_SLEEPWATCH="1")
    p = None
    try:
        b = open(MLPD, "rb").read(); assert b.count(NAME)
        if what == "gone": b = b.replace(NAME, b"_mach_msg2_was_here\0")
        open(t + "/mlpd", "wb").write(b); os.chmod(t + "/mlpd", 0o755); subprocess.run(["codesign", "-f", "-s", "-", t + "/mlpd"], check=True, stderr=subprocess.DEVNULL)
        if what == "broken":
            open(t + "/b.c", "w").write('extern int mach_msg2_internal(void); static int no(void) { return 5; }\n__attribute__((used, section("__DATA,__interpose"))) static struct { const void *a, *b; } l[] = {{(void*)no, (void*)mach_msg2_internal}};\n')
            subprocess.run(["clang", "-dynamiclib", t + "/b.c", "-o", t + "/b.dylib"], check=True); env["DYLD_INSERT_LIBRARIES"] = t + "/b.dylib"
        p = subprocess.Popen([t + "/mlpd"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=open(t + "/log", "w"), start_new_session=True)
        gpu, end = None, time.time() + 15
        while gpu is None and time.time() < end and p.poll() is None:
            try: gpu = json.load(urllib.request.urlopen("http://127.0.0.1:%d/state?compact=1" % port, timeout=5))["mac"].get("gpu_pct", None); up = True
            except OSError: up = False
            if what == "broken" and up: break
            time.sleep(0.1)
        said = open(t + "/log").read()
        if p.poll() is not None or not up: bad.append("%s: it does not answer (%s): %s" % (what, p.poll(), said[:300]))
        if ("using IOKit.framework" in said) != (what != "as it is"): bad.append("%s: it says %r" % (what, said[:300]))
        return gpu
    finally:
        if p and p.poll() is None: p.terminate(); p.wait(10)
        shutil.rmtree(t, ignore_errors=True)


gpu = {what: start(what) for what in ("as it is", "gone", "broken")}
if gpu["as it is"] is not None and gpu["gone"] is None: bad.append("the framework reads no GPU")
sdk = subprocess.run(["xcrun", "--show-sdk-path"], stdout=subprocess.PIPE, check=True, universal_newlines=True).stdout.strip() + "/usr/include"
names = [m for m in re.findall(r"\(undefined\) external _(\S+) \(from", subprocess.run(["nm", "-mu", MLPD], stdout=subprocess.PIPE, check=True, universal_newlines=True).stdout) if not m.startswith("_Z")]      # (weak ones say "weak external")
left = {n.split("$")[0] for n in names if n not in ("__chkstk_darwin", "__stack_chk_fail", "__stack_chk_guard", "__gxx_personality_v0")}      # (the compiler's own)
for folder, _, files in os.walk(sdk):
    for f in files:
        if left and f.endswith(".h"): left -= set(re.findall(r"\w+", open(os.path.join(folder, f), errors="replace").read()))
if len(names) < 100: bad.append("nm lists only %d names" % len(names))
if left: bad.append("in no header of the SDK, and not a weak import: %s" % sorted(left))
print("%d names; GPU %s; %s" % (len(names), gpu, "; ".join(bad) or "right")); sys.exit(bool(bad))
