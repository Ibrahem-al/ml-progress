#!/usr/bin/env python3
"""Install, update, check or remove ML Progress for the current user. No administrator rights, standard library only.

    python3 install.py                 install, or update an installation in place (jobs and history are kept)
    python3 install.py --dry-run       only say what would be done
    python3 install.py doctor          check an installation with a small real job
    python3 install.py uninstall       take it out again (history stays; --purge removes that too)

Options for install:
    --native          macOS: also build the C++ coordinator (needs Apple's Command Line Tools; much lighter)
    --no-agents       do not touch the settings of Claude Code, Codex or Gemini CLI
    --no-autostart    do not start it at login
    --no-path         do not put `mlp` on the PATH
    --force           take over an installation that this program did not make (its code is backed up first)

Everything goes to ~/.ml-progress. What is changed outside it is listed at the end and in ~/.ml-progress/install.json,
and `uninstall` undoes exactly that. Files that are changed (not created) are backed up next to themselves first.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time

SRC = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
BASE = os.path.join(HOME, ".ml-progress")
WINDOWS, MACOS = os.name == "nt", sys.platform == "darwin"
PC = "PC" if WINDOWS else "Mac" if MACOS else "computer"
CODE = ["coordinator", "client", "bin", "web/dist", "skill", "rules", "docs", "requirements.txt", "install.py", "LICENSE"]
MARK_A, MARK_Z = "<!-- ml-progress: start (written by install.py; removed by its uninstall) -->", "<!-- ml-progress: end -->"
LABEL, UNIT = "com.mlprogress.coordinator", "ml-progress.service"
DRY = False
changes = []            # what was changed outside BASE: [kind, path or name, ...], for uninstall
marker = {}             # what install.json says: the mark of an installation made by this program


def say(msg=""):
    print(msg, flush=True)


def stop(msg):
    say("\nNot installed: " + msg)
    raise SystemExit(1)


def act(what):
    say(("would " if DRY else "") + what)
    return not DRY


def run(cmd, **kw):
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, **kw)


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def read_theirs(path, what):
    """A file of the user's that is to be changed. -> its text ("" if there is none), or None if it has to be left alone."""
    try:
        return read(path) or ""
    except (OSError, ValueError) as e:              # (another encoding, for example)
        say("! %s cannot be read (%s): left alone, so %s." % (path, e.__class__.__name__, what))
        return None


def write(path, text, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    path = os.path.realpath(path)               # (a settings file may be a link into somebody's dotfiles)
    tmp = "%s.mlp-%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    if mode is None and os.path.exists(path):
        shutil.copymode(path, tmp)
    elif mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def backup(path):
    if os.path.exists(path):
        shutil.copy2(path, "%s.before-ml-progress-%s" % (path, time.strftime("%Y%m%d-%H%M%S")))


def changed(what=None, **more):
    """Write down at once what was changed outside BASE, so that an installation that stops halfway can be repeated or undone."""
    if DRY:
        return
    if what and what not in changes:
        changes.append(what)
    marker.update(more, changes=changes)
    write(os.path.join(BASE, "install.json"), json.dumps(marker, indent=2) + "\n")


def installed():
    try:
        return json.loads(read(os.path.join(BASE, "install.json")) or "null")
    except ValueError:
        return None


def venv_python(windowless=False):
    return os.path.join(BASE, "venv", *(("Scripts", "pythonw.exe" if windowless else "python.exe") if WINDOWS else ("bin", "python")))


def ctl(*args, **kw):
    return run([venv_python(), os.path.join(BASE, "coordinator", "ctl.py")] + list(args), **kw)


# ----------------------------------------------------------------------------- steps of the install
def check_system(a):
    if sys.version_info < (3, 9):
        stop("Python 3.9 or newer is needed, this is %s." % sys.version.split()[0])
    if WINDOWS and sys.getwindowsversion().build < 17763:
        stop("Windows 10 version 1809 or newer is needed.")
    if not os.path.exists(os.path.join(SRC, "web", "dist", "index.html")):
        stop("web/dist is missing. Get the complete repository.")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        stop("run this as the user who will work with it, not as root.")
    if os.path.realpath(SRC) == os.path.realpath(BASE):
        stop("run install.py from the downloaded repository, not from ~/.ml-progress.")
    if os.path.exists(os.path.join(BASE, "coordinator")) and not installed() and not a.force:
        stop("%s holds an installation this program did not make. With --force it is taken over: its code is moved to "
             "%s first, its database and history stay." % (BASE, os.path.join(BASE, "backups")))


def busy_port():
    """Something that is not ML Progress answers on the port."""
    import socket
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", int(os.environ.get("MLP_PORT", "7777")))) == 0


def stop_running(have_code):
    if have_code and os.path.exists(venv_python()) and os.path.exists(os.path.join(BASE, "coordinator", "ctl.py")):
        if act("stop the running coordinator (jobs go on; frozen ones continue)"):
            ctl("stop", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)      # (fails when the last installation stopped halfway: then nothing runs)
    elif have_code and os.path.exists(os.path.join(BASE, "stop.sh")):
        if act("stop the running coordinator"):
            run(["/bin/bash", os.path.join(BASE, "stop.sh")])
    if not DRY and busy_port():
        stop("port 7777 is used by another program.")


def copy_code(before):
    if not act("copy the program to %s" % BASE):
        return
    os.makedirs(BASE, mode=0o700, exist_ok=True)
    os.chmod(BASE, 0o700)                                   # (commands and job tokens: for nobody else on this computer)
    if not installed() and os.path.exists(os.path.join(BASE, "coordinator")):
        old = os.path.join(BASE, "backups", "code-" + time.strftime("%Y%m%d-%H%M%S"))
        os.makedirs(old)
        for name in CODE:
            if os.path.lexists(os.path.join(BASE, name)):
                os.makedirs(os.path.dirname(os.path.join(old, name)), exist_ok=True)
                shutil.move(os.path.join(BASE, name), os.path.join(old, name))
    changes.extend(before.get("changes", []))
    changed(**before)
    skip = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")
    os.makedirs(os.path.join(BASE, "web"), exist_ok=True)
    for name in CODE:
        src, dst = os.path.join(SRC, name), os.path.join(BASE, name)
        new = dst + ".new"
        if os.path.isdir(new):
            shutil.rmtree(new)
        if not os.path.exists(src):
            continue
        if os.path.isdir(src):
            shutil.copytree(src, new, ignore=skip)
            keep = os.path.join(dst, "mlp-run")             # (built by --native, not part of the repository)
            if name == "bin" and os.path.exists(keep):
                shutil.copy2(keep, os.path.join(new, "mlp-run"))
            if os.path.isdir(dst):
                shutil.rmtree(dst)
        else:
            shutil.copy2(src, new)
        os.replace(new, dst)
    if not WINDOWS:
        os.chmod(os.path.join(BASE, "bin", "mlp"), 0o755)
    for d in ("logs", "run"):
        os.makedirs(os.path.join(BASE, d), exist_ok=True)


def make_venv():
    """The coordinator's own Python environment, with the versions in requirements.txt."""
    if not act("create its Python environment and install %s" % ", ".join(
            line.split("==")[0] for line in (read(os.path.join(SRC, "requirements.txt")) or "").split())):
        return
    venv = os.path.join(BASE, "venv")
    if os.path.exists(venv_python()):
        r = run([venv_python(), "-c", "import sys; print(sys.version_info >= (3, 9))"], capture_output=True, text=True)
        if r.stdout.strip() != "True":
            shutil.rmtree(venv)                             # (its Python was removed or replaced)
    if not os.path.exists(venv_python()):
        r = run([sys.executable, "-m", "venv", venv], capture_output=True, text=True)
        if r.returncode:
            shutil.rmtree(venv, ignore_errors=True)
            stop("Python could not create a virtual environment.%s\n%s" % (
                "" if WINDOWS or MACOS else " On Debian or Ubuntu: sudo apt install python3-venv", (r.stdout + r.stderr)[-800:]))
    pip = [venv_python(), "-m", "pip", "--disable-pip-version-check", "install", "--quiet"]
    r = run(pip + ["-r", os.path.join(BASE, "requirements.txt")], capture_output=True, text=True)
    if r.returncode:
        stop("pip could not install the requirements (is there an internet connection?)\n" + r.stderr[-1500:])


def windows_path_entry(folder, add):
    """Put a folder into, or take it out of, the user's own PATH (registry), and tell open programs. -> changed"""
    import ctypes
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            value, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            value, kind = "", winreg.REG_EXPAND_SZ
        parts = [p for p in value.split(";") if p]
        same = [p for p in parts if os.path.normcase(os.path.expandvars(p).rstrip("\\")) == os.path.normcase(folder)]
        if bool(same) == add:
            return False
        parts = parts + [folder] if add else [p for p in parts if p not in same]
        winreg.SetValueEx(key, "Path", 0, kind, ";".join(parts))
    done = ctypes.c_size_t()
    ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x1A, 0, ctypes.c_wchar_p("Environment"), 2, 3000, ctypes.byref(done))
    return True


MAKE_EXE = r"""
import os, sys
from pip._vendor.distlib.scripts import ScriptMaker
target, cli = sys.argv[1:3]
m = ScriptMaker(None, target)
m.variants, m.clobber = {""}, True
m.script_template = "import runpy, sys\nsys.argv[0] = %r\nrunpy.run_path(%r, run_name='__main__')\n" % (cli, cli)
m.script_template = m.script_template.replace("%", "%%")
print(m.make("mlp = mlp:main"))
"""


def make_launcher(a):
    """`mlp` for every shell. Windows: a small mlp.exe (cmd, PowerShell, Git Bash and programs all find it)."""
    if WINDOWS:
        folder, cli = os.path.join(BASE, "cmd"), os.path.join(BASE, "bin", "mlp")
        if act("create the command mlp in %s" % folder):
            os.makedirs(folder, exist_ok=True)
            r = run([venv_python(), "-c", MAKE_EXE, folder, cli], capture_output=True, text=True)
            if r.returncode or not os.path.exists(os.path.join(folder, "mlp.exe")):
                write(os.path.join(folder, "mlp.cmd"), '@"%~dp0..\\venv\\Scripts\\python.exe" "%~dp0..\\bin\\mlp" %*\r\n')
                write(os.path.join(folder, "mlp"), '#!/bin/sh\nd=$(cd "$(dirname "$0")/.." && pwd)\n'
                                                   'exec "$d/venv/Scripts/python.exe" "$d/bin/mlp" "$@"\n')
        if not a.no_path and act("add that folder to your PATH") and windows_path_entry(folder, True):
            changed(["windows-path", folder])
        return
    folder = os.path.join(HOME, ".local", "bin")
    target = os.path.join(folder, "mlp")
    script = '#!/bin/sh\nexec "%s" "%s" "$@"\n' % (venv_python(), os.path.join(BASE, "bin", "mlp"))
    if a.no_path:
        return
    try:
        old = None if os.path.islink(target) else read(target)
    except (OSError, ValueError):                   # (a compiled program)
        old = None
    if os.path.lexists(target) and old != script and not (os.path.realpath(target).startswith(os.path.realpath(BASE) + os.sep)
                                                          or ".ml-progress" in (old or "")):
        say("! %s is another program: left alone. Use %s instead." % (target, os.path.join(BASE, "bin", "mlp")))
        return
    if act("create the command %s" % target):
        if os.path.islink(target):
            os.remove(target)
        write(target, script, 0o755)
        changed(["file", target])
    if folder in os.environ.get("PATH", "").split(os.pathsep):
        return
    shell = os.path.basename(os.environ.get("SHELL", ""))
    line = '\nexport PATH="$HOME/.local/bin:$PATH"  # added by ml-progress\n'
    for name in {"zsh": [".zshrc"], "bash": [".bashrc", ".bash_profile" if MACOS else ".profile"]}.get(shell, [".profile"]):
        rc = os.path.join(HOME, name)
        text = read_theirs(rc, "~/.local/bin was not added to your PATH there")
        if text is not None and "# added by ml-progress" not in text and act("add ~/.local/bin to your PATH in ~/%s" % name):
            backup(rc)
            write(rc, text + line)
            changed(["line", rc, line.strip()])


def build_native():
    """macOS: the C++ coordinator, and the helpers for sleep and fans that the Python one uses."""
    if not MACOS:
        return False
    src = os.path.join(SRC, "macos", "native")
    if not act("build the C++ coordinator (about a minute)"):
        return True
    out = os.path.join(BASE, "native", "build")
    r = run(["make", "-j%d" % max(2, (os.cpu_count() or 4) // 2), "-C", src, "B=" + out], capture_output=True, text=True)
    if r.returncode:
        say("! It could not be built, so the Python coordinator is used. The end of the output:\n%s" % (r.stdout + r.stderr)[-1200:])
        return False
    for name, dst in (("mlpd", os.path.join(BASE, "native", "mlpd")), ("mlp-run", os.path.join(BASE, "bin", "mlp-run"))):
        shutil.copy2(os.path.join(out, name), dst + ".new")
        os.chmod(dst + ".new", 0o755)
        os.replace(dst + ".new", dst)               # (never written over: macOS ends a signed program whose file changes)
    shutil.rmtree(out, ignore_errors=True)
    return True


def build_helpers():
    """macOS, Python coordinator: sleepwatch (saves jobs before the lid sleeps the Mac) and fanwatch (reads the fans)."""
    folder = os.path.join(BASE, "sleepwatch")
    missing = [n for n in ("sleepwatch", "fanwatch") if not os.path.exists(os.path.join(folder, n))]
    if not missing or not act("build the sleep and fan helpers"):
        return
    os.makedirs(folder, exist_ok=True)
    for n in missing:
        try:
            r = run(["/usr/bin/xcrun", "swiftc", "-O", os.path.join(SRC, "macos", "sleepwatch", n + ".swift"), "-o",
                     os.path.join(folder, n)], capture_output=True, text=True, timeout=300)
            ok = r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        if not ok:
            say("! %s could not be built (Apple's Command Line Tools are missing: xcode-select --install). Everything else "
                "works; there is no %s." % (n, "fan limit" if n == "fanwatch" else "saving of jobs before sleep"))


SYSTEMD = """[Unit]
Description=ML Progress compute coordinator

[Service]
ExecStart={python} -m coordinator
WorkingDirectory={base}
Restart=on-failure
RestartSec=10
KillMode=process
Environment=PYTHONUNBUFFERED=1
StandardOutput=append:{base}/logs/coordinator.log
StandardError=append:{base}/logs/coordinator.log

[Install]
WantedBy=default.target
"""
PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.mlprogress.coordinator</string>
  <key>ProgramArguments</key>
  <array><string>@BASE@/venv/bin/python</string><string>-m</string><string>coordinator</string></array>
  <key>WorkingDirectory</key><string>@BASE@</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>AbandonProcessGroup</key><true/>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin:@HOME@/.local/bin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>StandardOutPath</key><string>@BASE@/logs/coordinator.log</string>
  <key>StandardErrorPath</key><string>@BASE@/logs/coordinator.log</string>
</dict>
</plist>
"""


def autostart(native):
    if WINDOWS:
        import winreg
        cmd = '"%s" "%s" start' % (venv_python(windowless=True), os.path.join(BASE, "coordinator", "ctl.py"))
        if act("start it when you sign in (your own Run key in the registry)"):
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
                winreg.SetValueEx(key, "MLProgress", 0, winreg.REG_SZ, cmd)
            changed(["run-key", "MLProgress"])
    elif MACOS:
        path = os.path.join(HOME, "Library", "LaunchAgents", LABEL + ".plist")
        if act("start it at login (%s)" % path):
            from xml.sax.saxutils import escape
            text = read(os.path.join(SRC, "macos", "native", "launchd", LABEL + ".plist")) if native else PLIST
            write(path, text.replace("@BASE@", escape(BASE)).replace("@HOME@", escape(HOME)), 0o644)
            changed(["launchd", path])
    elif shutil.which("systemctl") and run(["systemctl", "--user", "show-environment"], capture_output=True).returncode == 0:
        path = os.path.join(HOME, ".config", "systemd", "user", UNIT)
        if act("start it at login (systemd user service)"):
            write(path, SYSTEMD.format(python=venv_python(), base=BASE))
            run(["systemctl", "--user", "daemon-reload"])
            run(["systemctl", "--user", "enable", UNIT], capture_output=True)
            changed(["systemd", path])
    else:
        say("! No systemd user services here: it starts with the first `mlp run` or agent session instead.")


# ----------------------------------------------------------------------------- agent programs
def rules_text():
    fan = " `mlp fan quiet` does it by fan speed." if MACOS else ""
    shot = " Screenshots: `mlp screen shot -o <file.png>`." if WINDOWS or MACOS else ""
    return read(os.path.join(SRC, "rules", "AGENT-RULES.md")).replace("{PC}", PC).replace("{FAN}", fan).replace("{SHOT}", shot)


def put_block(path):
    """The rules between two marks in an instructions file, e.g. ~/.codex/AGENTS.md. The rest of the file stays."""
    text = read_theirs(path, "the rules were not written into it")
    if text is None:
        return
    block = "%s\n%s\n%s\n" % (MARK_A, rules_text().strip(), MARK_Z)
    if MARK_A in text and MARK_Z in text:
        new = text[:text.index(MARK_A)] + block + text[text.index(MARK_Z) + len(MARK_Z):].lstrip("\n")
    elif "127.0.0.1:7777" in text and "mlp run" in text:
        say("! %s already has rules for this coordinator: left alone." % path)
        return
    else:
        new = text + ("\n" if text and not text.endswith("\n\n") else "") + block
    if new != text and act("write the rules into %s" % path):
        if text and MARK_A not in text:
            backup(path)
        write(path, new)
    changed(["block", path])


def put_skill(folder):
    dst = os.path.join(folder, "ml-progress")
    if os.path.islink(dst):
        say("! %s is a link of yours: left alone." % dst)
        return
    if act("install the skill in %s" % dst):
        if os.path.isdir(dst):
            if not os.path.exists(os.path.join(dst, ".installed-by-ml-progress")):
                kept = os.path.join(BASE, "backups", "skill-%s-%d" % (time.strftime("%Y%m%d-%H%M%S"), len(changes)))
                os.makedirs(os.path.dirname(kept), exist_ok=True)
                shutil.move(dst, kept)
                changed(["your-skill", dst, kept])
            else:
                shutil.rmtree(dst)
        shutil.copytree(os.path.join(SRC, "skill", "ml-progress"), dst)
        write(os.path.join(dst, ".installed-by-ml-progress"), "")
        changed(["skill", dst])


def hook_command():
    """One line that bash, cmd and PowerShell all understand: no quotes unless a path has a space, forward slashes."""
    parts = [venv_python(), os.path.join(BASE, "coordinator", "ctl.py")]
    if WINDOWS and " " in BASE:             # (PowerShell takes a quoted first word for a text: use the short names C:/Users/ANNA~1/…)
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        for i, p in enumerate(parts):
            if 0 < ctypes.windll.kernel32.GetShortPathNameW(p, buf, 1024) < 1024:
                parts[i] = buf.value
    parts = [p.replace("\\", "/") for p in parts]
    return " ".join('"%s"' % p if " " in p else p for p in parts) + " hook"


def is_our_hook(h):
    c = (h.get("command", "") if isinstance(h, dict) else "").replace("\\", "/")
    return "coordinator/ctl.py" in c or "COORDI~1/ctl.py" in c or ".ml-progress/start.sh" in c     # (hook_command: short names)


def put_hook(path):
    """Claude Code: at the start of a session, start the coordinator and give the agent its rules."""
    text = read_theirs(path, "the session hook was not added")
    if text is None:
        return
    try:
        conf = json.loads(text) if text and text.strip() else {}
        groups = conf.setdefault("hooks", {}).setdefault("SessionStart", [])
        for g in groups:
            g["hooks"] = [h for h in g.get("hooks", []) if not is_our_hook(h)]
        groups[:] = [g for g in groups if g.get("hooks")]
    except (ValueError, AttributeError, TypeError, KeyError):
        say("! %s cannot be read as settings: the session hook was not added." % path)
        return
    groups.append({"hooks": [{"type": "command", "command": hook_command(), "timeout": 10}]})
    if act("add a session-start hook to %s" % path):
        new = json.dumps(conf, indent=2, ensure_ascii=False) + "\n"
        if new != text:
            backup(path)
            write(path, new)
        changed(["hook", path])


def agents():
    found = []
    claude, codex, gemini = (os.path.join(HOME, d) for d in (".claude", ".codex", ".gemini"))
    if os.path.isdir(claude) or shutil.which("claude"):
        found.append("Claude Code")
        put_skill(os.path.join(claude, "skills"))
        put_hook(os.path.join(claude, "settings.json"))
    if os.path.isdir(codex) or shutil.which("codex"):
        found.append("Codex")
        put_skill(os.path.join(codex, "skills"))
        put_block(os.path.join(codex, "AGENTS.md"))
    if os.path.isdir(gemini) or shutil.which("gemini"):
        found.append("Gemini CLI")
        put_block(os.path.join(gemini, "GEMINI.md"))
    if not DRY:
        write(os.path.join(BASE, "rules", "AGENT-RULES.md"), rules_text())
    return found


# ----------------------------------------------------------------------------- the commands
def install(a):
    global DRY
    DRY = a.dry_run
    before = installed()
    check_system(a)
    say("ML Progress for this %s, for the user %s\n" % (PC, os.path.basename(HOME)))
    stop_running(os.path.exists(os.path.join(BASE, "coordinator")))
    copy_code(before or {})
    make_venv()
    native = bool(a.native or (before or {}).get("native")) and build_native()
    if MACOS and not native:
        build_helpers()
    make_launcher(a)
    if not a.no_autostart and "MLP_PORT" not in os.environ:
        autostart(native)
    names = [] if a.no_agents else agents()
    if DRY:
        return 0
    changed(installed_at=time.strftime("%Y-%m-%d %H:%M:%S"), native=native)
    say("\nChecking it:")
    if ctl("start").returncode:
        stop("the coordinator did not start. See %s" % os.path.join(BASE, "logs", "coordinator.log"))
    failed = ctl("doctor").returncode
    say("\nDashboard:  http://127.0.0.1:%s" % os.environ.get("MLP_PORT", "7777"))
    say("Agents:     %s" % (", ".join(names) if names else "none set up; give yours the rules in %s" % os.path.join(BASE, "rules", "AGENT-RULES.md")))
    say("Use it:     mlp run --cpu 4 --ram 4 --label \"My build\" --why \"What it is for\" -- <command>")
    if "Codex" in names:
        say("Codex:      in its default sandbox it cannot reach the coordinator; see \"Codex\" in the repository's AGENTS.md")
    if not a.no_path:
        say("New terminals and agent sessions know `mlp`; ones that are open now have to be restarted.")
    return failed


def uninstall(a):
    global DRY
    DRY = a.dry_run
    info = installed()
    if not info:
        say("There is no installation made by install.py in %s." % BASE)
        return 1
    if os.path.exists(venv_python()) and act("stop the coordinator"):
        run([venv_python(), os.path.join(BASE, "bin", "mlp"), "awake", "--off"], stdout=subprocess.DEVNULL)
        ctl("stop")
    for c in sorted(info.get("changes", []), key=lambda c: c[0] == "your-skill"):      # (the last ones: they go where ours was)
        kind, what = c[0], c[1]
        if not act("undo: %s %s" % (kind, what)):
            continue
        try:
            if kind == "file" and ".ml-progress" in (read(what) or ""):
                os.remove(what)
            elif kind == "skill" and os.path.exists(os.path.join(what, ".installed-by-ml-progress")):
                shutil.rmtree(what)
            elif kind == "your-skill" and os.path.isdir(c[2]) and not os.path.lexists(what):
                shutil.move(c[2], what)
            elif kind == "line":
                t = (read(what) or "").replace("\n" + c[2] + "\n", "")
                write(what, t) if t.strip() else os.remove(what)
            elif kind == "block":
                t = read(what) or ""
                if MARK_A in t and MARK_Z in t:
                    t = (t[:t.index(MARK_A)].rstrip("\n") + "\n" + t[t.index(MARK_Z) + len(MARK_Z):].lstrip("\n")).lstrip("\n")
                    write(what, t) if t.strip() else os.remove(what)
            elif kind == "hook":
                conf = json.loads(read(what) or "{}")
                groups = conf.get("hooks", {}).get("SessionStart", [])
                for g in groups:
                    g["hooks"] = [h for h in g.get("hooks", []) if not is_our_hook(h)]
                groups[:] = [g for g in groups if g.get("hooks")]
                if not groups:
                    conf.get("hooks", {}).pop("SessionStart", None)
                if not conf.get("hooks", True):
                    conf.pop("hooks")
                write(what, json.dumps(conf, indent=2, ensure_ascii=False) + "\n")
            elif kind == "launchd" and os.path.exists(what):
                os.remove(what)
            elif kind == "systemd":
                run(["systemctl", "--user", "disable", UNIT], capture_output=True)
                if os.path.exists(what):
                    os.remove(what)
                run(["systemctl", "--user", "daemon-reload"], capture_output=True)
            elif kind == "windows-path":
                windows_path_entry(what, False)
            elif kind == "run-key":
                import winreg
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0,
                                    winreg.KEY_WRITE) as key:
                    winreg.DeleteValue(key, what)
        except (OSError, ValueError) as e:
            say("! %s: %s" % (what, e))
    if not act("remove the program from %s%s" % (BASE, " with its history" if a.purge else " (state.db, logs and backups stay)")):
        return 0
    failed = 0
    for name in (os.listdir(BASE) if a.purge else CODE + ["web", "venv", "cmd", "native", "sleepwatch", "run", "install.json"]):
        p = os.path.join(BASE, name)
        for _ in range(10):                                 # (Windows: a program that is just ending still holds its file)
            try:
                shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.remove(p) if os.path.lexists(p) else None
                break
            except OSError as e:
                left = e
                time.sleep(0.5)
        else:
            failed = 1
            say("! %s could not be removed (is a job still running from it?): %s" % (p, left))
    if a.purge and not os.listdir(BASE):
        os.rmdir(BASE)
    say("Removed, except for what is named above: delete that by hand." if failed else "Removed.")
    return failed


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", nargs="?", default="install", choices=("install", "doctor", "uninstall"))
    for flag in ("--dry-run", "--native", "--no-agents", "--no-autostart", "--no-path", "--force", "--purge"):
        p.add_argument(flag, action="store_true", help=argparse.SUPPRESS)
    a = p.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    if a.command == "doctor":
        if not os.path.exists(venv_python()):
            say("ML Progress is not installed in %s." % BASE)
            return 1
        return ctl("doctor").returncode
    return install(a) if a.command == "install" else uninstall(a)


if __name__ == "__main__":
    sys.exit(main())
