# ML Progress

One small program that lets several AI coding agents (and you) share one computer without fighting over it.

Claude Code, Codex, Gemini CLI and their subagents each start builds, test suites, renders and training runs as if they were alone. Two or three at once and the computer runs out of memory, swaps and stands still. With ML Progress they ask first:

```bash
mlp run --cpu 4 --ram 6 --label "Checkout tests" --why "Check that a retry cannot charge twice" -- npm test
```

The job waits until 4 cores and 6 GB are free, runs, shows up on a dashboard, and gives its place back at the end. You see everything that runs, and you can pause, resume or stop any of it.

![The dashboard](docs/dashboard.png)

- **A queue for CPU, GPU and memory.** Jobs start when they fit. No swapping.
- **A dashboard** at `http://127.0.0.1:7777`: every job, what it is for, who started it, and controls. Also on a phone-sized window.
- **Pause and resume** any job. It is frozen where it is; nothing is lost.
- **A cap on CPU use** (`mlp cap 30`) for when you want to work, play or have silence, without stopping the jobs. On a Mac also by fan speed.
- **A memory guard.** If memory runs short, the newest, least important job is asked to save and stop before the computer starts to swap.
- **Agents know the rules by themselves.** The installer adds a skill, a session-start hook (Claude Code) and instructions (Codex, Gemini CLI). No daily prompting.
- **For ML:** a one-file client for training loops with checkpoints, exact resume, live curves, experiment tabs and baselines, and relays for Colab and Kaggle.
- **Private.** It listens on this computer only, needs no account and sends nothing anywhere. A [read-only public page](public-site/README.md) is possible, optional and off.

Windows 10/11, macOS and Linux. Python 3.9 or newer. MIT licence.

## Set it up

**Let your agent do it.** Give Claude Code, Codex or any other coding agent this sentence:

> Set up https://github.com/Ibrahem-al/ml-progress on this computer. Follow its AGENTS.md.

**Or do it yourself:**

```bash
git clone https://github.com/Ibrahem-al/ml-progress
cd ml-progress
```

| System | Command |
|---|---|
| Windows (PowerShell) | `powershell -ExecutionPolicy Bypass -File install.ps1` |
| macOS, Linux | `./install.sh` |

No administrator rights are needed, except on a Debian or Ubuntu without `python3-venv` (`sudo apt install python3-venv`). The Windows script installs Python for your user if there is none. The installer ends with a check that runs, freezes, continues and stops a real job. Open a new terminal afterwards, and restart agent sessions that were open.

It copies itself to `~/.ml-progress`, so you can delete the clone. To update, get the new version and run the installer again: jobs, history and settings stay.

| Option | Meaning |
|---|---|
| `--dry-run` | Only say what would be done |
| `--no-agents` | Do not touch the settings of Claude Code, Codex and Gemini CLI |
| `--no-autostart` | Do not start it at login (the first `mlp run` starts it) |
| `--no-path` | Do not put `mlp` on the PATH |
| `--native` | macOS: build the [C++ version](macos/native/README.md) of the coordinator, which needs only about 3 MB of memory (Apple's Command Line Tools are enough) |

**Remove it:** `python3 ~/.ml-progress/install.py uninstall` (Windows: `py "$HOME\.ml-progress\install.py" uninstall`) undoes every change it made and puts back a skill of yours that it replaced. Your history stays in `~/.ml-progress` unless you add `--purge`.

<details><summary>What the installer changes outside <code>~/.ml-progress</code></summary>

| What | Windows | macOS | Linux |
|---|---|---|---|
| Start at login | your `Run` key in the registry | `~/Library/LaunchAgents/com.mlprogress.coordinator.plist` | systemd user service |
| `mlp` command | adds `~/.ml-progress/cmd` to your PATH | `~/.local/bin/mlp` | `~/.local/bin/mlp` |
| Claude Code, if you have it | `~/.claude/skills/ml-progress`, a hook in `~/.claude/settings.json` | same | same |
| Codex, if you have it | `~/.codex/skills/ml-progress`, a marked part of `~/.codex/AGENTS.md` | same | same |
| Gemini CLI, if you have it | a marked part of `~/.gemini/GEMINI.md` | same | same |

Files that exist are backed up beside themselves before the first change.
</details>

## Use it

```bash
mlp status                      # what runs, what waits, how full the computer is
mlp pause <job>                 # freeze it; mlp resume <job> continues it
mlp stop <job>                  # end it cleanly
mlp cap 30                      # hold total CPU use near 30 %; mlp cap off
mlp awake -m 60                 # keep the computer awake
mlp doctor                      # check the installation
```

Other agents (Cursor, Aider, your own): paste [rules/AGENT-RULES.md](rules/AGENT-RULES.md) into their instructions. The installer writes a copy with the right words for your system to `~/.ml-progress/rules/`.

The `mlp` command is a thin client of an [HTTP API](docs/API.md) on this computer. Training scripts use [client/mlp.py](client/mlp.py), a single file without dependencies; see [the training guide](skill/ml-progress/references/training.md).

## What works where

| | Windows | macOS | Linux |
|---|---|---|---|
| Queue, dashboard, pause, resume, stop, CPU cap, memory guard | yes | yes | yes |
| GPU use | any GPU | Apple GPU | NVIDIA, AMD |
| Fan limit | no | yes | no |
| Saves jobs before the lid sleeps the computer | no | yes | no |
| `mlp screen shot` | yes | yes, also with a dark screen | no |

How a job is frozen: with signals to its process group on macOS and Linux, with a job object and suspended processes on Windows. If the coordinator crashes, a small watchdog continues everything it had frozen.

Good to know:

- It is a gentlemen's agreement, not a fence: only work started through `mlp run` (or the client) is queued, paused and stopped. (While a CPU cap or fan limit is on, other programs that your agents have started also get a lower priority; `throttle_agent_children` in the [settings](docs/API.md#settings) switches that off.)
- Other computers and web pages cannot reach it. Every program on this computer can, though, also under **another user account**, and can start commands through it as you. Do not use it on a computer that you share with people you do not trust.
- A job counts until everything it started has ended. Helpers that stay in the background on purpose (a Gradle daemon, MSBuild nodes, `adb`) keep its place in the queue: turn them off for such jobs, e.g. `gradle --no-daemon`, `MSBUILDDISABLENODEREUSE=1`.
- Codex runs commands in a sandbox without network access by default, which also blocks this computer's own address: see [AGENTS.md](AGENTS.md#codex).
- Memory limits are the numbers a job announces, checked against what is really free. A job that takes more is caught by the memory guard, not at the start.

## Work on it

See [AGENTS.md](AGENTS.md) for the layout and the tests.
