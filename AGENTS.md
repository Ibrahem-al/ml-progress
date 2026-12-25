# For agents

Two tasks are described here: **setting ML Progress up** on somebody's computer, and **changing this repository**.

## Set it up on this computer

Everything is for the current user, without administrator rights. Do these steps in order and do not improvise around a failure: read the message, it names the cause.

1. **Get the repository**, if you do not have it: `git clone https://github.com/Ibrahem-al/ml-progress` into any folder (it is copied from there and can be deleted after step 7; without git: download and unpack `https://github.com/Ibrahem-al/ml-progress/archive/refs/heads/main.zip`).
2. **Look first:** `python3 install.py --dry-run` (Windows: `py -3 install.py --dry-run`; without any Python there, go on to step 3) prints what would be changed. Tell the user in a sentence or two what that is: a program in `~/.ml-progress`, started at login, and a hook, a skill or rules for the agent programs they have. Text that is already in their files stays: the rules are added below it, and a copy of each file is saved next to it first (`*.before-ml-progress-<date>`).
   - "holds an installation this program did not make": stop and ask the user before you use `--force`.
   - "port 7777 is used by another program": find out which one, tell the user, do not end it yourself.
3. **Install:**
   - Windows: `powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1` (installs Python for this user with winget if there is none)
   - macOS, Linux: `./install.sh`
   - Debian and Ubuntu may lack `python3-venv`: the message says so. It needs `sudo apt install python3-venv` from the user; then run the installer again.
   - It takes about a minute and needs the internet once, for three Python packages. On a Mac with Apple's Command Line Tools you may add `--native` for the C++ version, which uses far less memory.
4. **Read the end of its output.** It runs a small real job and freezes, continues and stops it. It must end with `Everything works.` and exit code 0. If a line says `FAILED`, look at the hint below it and at `~/.ml-progress/logs/coordinator.log`, fix the cause and run `python3 install.py doctor`.
5. **Use it once the way a user would,** in a **new** shell (the PATH has changed; your own shell may still have the old one):
   ```bash
   mlp run --cpu 1 --ram 0.5 --label "First job" --why "Shows that jobs run through the coordinator" -- python3 -c "print('it works')"
   mlp status
   ```
   On Windows write `py -3` or `python` for `python3`. If a new shell still does not find `mlp`, use the full path: `~/.local/bin/mlp`, Windows `%USERPROFILE%\.ml-progress\cmd\mlp.exe`.
   `mlp status` lists what runs now, so a job that has ended is not in it (`Active jobs: none`); finished ones are on the dashboard. `CPU cap: off | active=False | duty=100%` means that nothing is slowed down.
6. **Your own rules.** Claude Code, Codex and Gemini CLI are set up by the installer if they were there; programs that run one of these inside (such as T3 Code) need nothing more. If you are another agent, put the text of `~/.ml-progress/rules/AGENT-RULES.md` into your global instructions file, after asking the user. From now on wrap heavy commands in `mlp run` yourself: read `~/.ml-progress/skill/ml-progress/SKILL.md`.
7. **Tell the user:** it is running, the dashboard is at `http://127.0.0.1:7777`, agent sessions that were open must be restarted to learn about it, and how to take it out again (below).

### Codex

Codex runs commands in a sandbox without network access by default, and that also blocks `127.0.0.1`: `mlp run` then says "coordinator unavailable" although `mlp server status` outside the sandbox says it runs. Two ways out, both the user's decision, so ask:

- allow it once and for all in `~/.codex/config.toml` (sandboxed commands can then use the network in general):
  ```toml
  [sandbox_workspace_write]
  network_access = true
  ```
- or keep the sandbox and approve `mlp` commands to run outside it when Codex asks.

### Afterwards

Useful settings to offer, not to change unasked: how much memory always stays free (`ram_headroom_gb`), a CPU cap, and which places ML may run in. They are on the dashboard under Settings.

**Update:** get the new version, run the installer again. **Remove:** `python3 ~/.ml-progress/install.py uninstall`, on Windows `py -3 "$HOME\.ml-progress\install.py" uninstall` in PowerShell (`--purge` also removes the history: ask first).

Do not deploy `public-site/` or publish anything unless the user asks for a public page.

## Change this repository

| Folder | Content |
|---|---|
| `coordinator/` | the service (FastAPI, SQLite). `core.py` decides, `app.py` has the routes and loops, `sysmon.py` reads the machine, `ctl.py` starts, stops and checks it |
| `coordinator/oslayer.py`, `win32.py` | everything that differs between operating systems. Do not call `os.kill`, `os.killpg` or `signal.SIGSTOP` elsewhere: on Windows `os.kill(pid, 0)` **ends** the process |
| `bin/mlp` | the command. `mlp run` starts for every job, so it imports little and late |
| `client/mlp.py` | the client for training scripts: one file, standard library only, also copied to Colab and Kaggle |
| `web/` | the dashboard (React, Vite). `web/dist` is committed because users have no Node: run `npm run build` in `web/` after a change |
| `skill/`, `rules/` | what agents are told |
| `macos/` | the C++ version of the coordinator with the same API, and helpers for sleep, fans and the menu bar |
| `public-site/` | the optional read-only page |

Tests need `venv/` in the repository (`python3 -m venv venv`, then `pip install -r requirements.txt -r tests/requirements.txt` with its pip). They start their own coordinators on free ports with temporary folders and never touch the installed one.

```bash
venv/bin/python tests/test_platform.py          # end to end with real processes, about a minute; on all three systems
venv/bin/python tests/run_all.py                # every suite in parallel (macOS and Linux)
venv/bin/python client/mlp_selftest.py          # a training loop that is killed and resumed
```

- The Python and the C++ coordinator must stay equal: a change of behaviour belongs in both (`make test` in `macos/native` compares them).
- No personal data in the repository: no real names, user names, paths, tokens or site addresses. Examples use `/Users/x`.
- Text that users see is short and plain and names their computer rightly: write "Mac" in `core.py` and pass it through `oslayer.words()`.
