# Sessions, tabs and results on the dashboard

Only for longer or comparative work. All calls are JSON over HTTP to `http://127.0.0.1:7777`; full reference: `~/.ml-progress/docs/API.md`.

1. **Session:** `POST /sessions {"name", "task", "priority": 1|2|3, "cwd"}` → `session_id`. Set `MLP_SESSION_ID` to it, and `mlp run` and `mlp.py` use it.
2. **Heartbeat:** `POST /sessions/{id}/heartbeat` about every 30 s while you work. The answer brings `commands` (pause, resume, stop_job, cancel, relaunch, set_priority …), the user's `notes`, `job_changes`, `lease_changes`, `flags` (something looks wrong) and `explanation_requests`. Act on them. A helper script that only keeps the session alive sends `{"keepalive": true}`, so it does not take messages meant for you.
3. **Tab:** `GET /tabs` first and join a matching one, else `POST /tabs {"session_id", "title": "<the question being answered>"}`.
   - `PUT /tabs/{id}/idea {"idea", "why", "success"}`: 1–3 plain sentences each. `success` is the number that decides.
   - `PUT /tabs/{id}/plan [{"step", "state": "done"|"running"|"next"|"skipped", "note"}]` at each change. A skipped step says why.
   - `PUT /tabs/{id}/health [{"metric", "now", "expected", "verdict": "normal"|"watch"|"unusual"|"not_comparable", "why"}]` at milestones, not more than every 15 minutes.
   - `POST /tabs/{id}/recap [{"msg", "source"}]` when something important has finished, for a reader who saw nothing earlier.
4. **Results:** `POST /metrics`, `POST /versions` (a new model, data set, script or config), `POST /decisions {"tab_id", "what", "why"}`, `POST /baselines`, `POST /panels` for charts.
5. **Say where each number comes from** with `"source"`: `claude` = run or computed here by an agent, `research` = from a paper or leaderboard (with `source_url`; never presented as ours), `user` = the user's data or decision.
6. **At the end:** a last recap and plan, release leases that are left, `DELETE /sessions/{id}`. The tab stays. Give the user the dashboard link and the result in two lines.

## Heavy work that `mlp run` cannot wrap

A job inside a program you control some other way (an editor, a render farm) can be registered by hand:

1. `POST /jobs {"session_id", "backend": "mac", "label", "explanation", "resume_cmd", "cwd"}` (`mac` is the name for "this computer" on every system).
2. `POST /leases {"session_id", "job_id", "backend": "mac", "cpu_cores", "ram_gb", "gpu", "est_minutes"}`. `granted`: start. `queued`: wait for `lease_changes`. `refused`: it never fits.
3. `POST /jobs/{id}/progress {"pid", "step", "total_steps"}` every minute or so.
4. When `job_changes` says `desired: paused`, or a `stop_job` command arrives: save, stop, then `POST /jobs/{id}/state {"state": "paused"}`.
5. When the process has ended: `POST /jobs/{id}/state {"state": "finished", "end_reason": "done"|"failed"|"cancelled"|"stopped"}` and `DELETE /leases/{id}`.
