# Shared compute coordinator (`ml-progress`)

This {PC} runs a local compute coordinator at `http://127.0.0.1:7777` (`~/.ml-progress/`). **Every agent session** (Claude Code, Codex, Gemini and others, and all subagents) MUST use it for heavy work, so that jobs do not fight over CPU, memory and the GPU, and the {PC} never starts to swap.

- **When it applies:** any command likely to use **more than 2 CPU cores**, **more than 2 GB RAM**, **the GPU**, or to run **longer than 1 minute**: builds, parallel test suites, browser loops, renders, video encodes, simulations, data processing, ML, or several subagents running commands at once.
- **How:** wrap the command:
  ```bash
  mlp run --cpu <cores> --ram <gb> --label "<short title>" --why "<what it does and why it matters>" -- <command...>
  ```
  Add `--gpu` if it uses the GPU. `mlp run` starts the coordinator if needed, waits for a place, runs the command so that it can be slowed, paused and stopped cleanly, gives the place back at the end and returns the command's exit code.
- **If it waits, let it wait.** The {PC} is full at that moment. Never start the work outside `mlp run` to get around the queue. `mlp status` shows what is running.
- **Explain each job.** A short title and one sentence on what is running and why. No command lines, paths or secrets. Answer `explanation_requests` with `mlp explain <job_id> "<purpose>"`.
- **Pause, stop, resume** only through `mlp pause|stop|resume <job_id>`, never by signalling or killing a job's process. A job the user paused stays paused until the user says otherwise.
- **Long jobs** (more than 5 minutes) must lose at most 15 minutes of work when they are stopped: write results in pieces and skip finished ones, or use `~/.ml-progress/client/mlp.py` in training scripts. Load the `ml-progress` skill for that (`~/.ml-progress/skill/ml-progress/SKILL.md`).
- **Slower or quieter:** `mlp cap 30` holds total CPU use near 30 %, `mlp cap off` ends that.{FAN} Never write a throttling script of your own.
- **Keep it awake:** `mlp run` does so for its job; `mlp awake -m <minutes>` for other long work.{SHOT}
- **If the user types `ml-progress`,** use the coordinator for that task even if it is small.
- **Pass these rules to subagents** that may run builds, tests, browsers, renders or training.
