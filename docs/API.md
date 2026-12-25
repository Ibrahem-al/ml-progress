# ML Progress coordinator API

The coordinator is a local HTTP server that lets several agents share one computer. It listens on
`127.0.0.1` only, on port 7777 unless `MLP_PORT` says otherwise. The `mlp` command line tool, `mlp.py` and
the dashboard all use this API.

Contents: [Conventions](#conventions) · [Sessions](#sessions) · [Tabs and records](#tabs-and-records) ·
[Jobs](#jobs) · [Leases](#leases) · [Progress and metrics](#progress-and-metrics) ·
[Pause, resume, stop](#pause-resume-stop-and-cancel) · [Relaunch](#relaunch) · [Settings](#settings) ·
[Guard and throttling](#memory-guard-and-throttling) · [History and archive](#history-and-archive) ·
[Sleep and wake](#sleep-and-wake) · [Public site](#public-site-and-relay) · [State](#state-shape) ·
[Platform support](#platform-support) · [Environment](#environment-variables)

The data keys use the name `mac` for the computer the coordinator runs on, on every system: `state.mac`,
backend `"mac"`, `mac_gpu_slots`.

## Conventions

- Requests and responses are JSON. An empty body counts as `{}`.
- **Local only.** The `Host` header must be `127.0.0.1:<port>` or `localhost:<port>`. An `Origin` header, if
  sent, must be the same (the Vite dev server on port 5173 is allowed only with `MLP_DEV=1`). Requests marked
  `Sec-Fetch-Site: cross-site` get 403, except a top-level page load. There is no other authentication: any
  program running on the computer can use the API.
- Responses carry `X-Frame-Options: DENY`, `Content-Security-Policy: frame-ancestors 'none'` and
  `X-Content-Type-Options: nosniff`.
- **Errors** are `{"error": "..."}`: 400 bad input, 403 not local, 404 unknown id, 409 not possible in the
  current state, 413 body over 2 MB, 500 internal error. JSON nested more than 64 levels gets 400.
- **IDs** are a prefix and 12 hex characters: `s_` session, `t_` tab, `j_` job, `l_` lease.
- **Times** are Unix seconds (float).
- **Common fields.** `source` is `claude` (the default, meaning any agent), `research` (a published number) or
  `user`. `private: true` keeps a record off the public site; everything owned by a private session, tab or job
  is left out too.
- **Text** is stored as strings (an object sent by mistake becomes JSON text) and cut to a maximum length.
- `GET /health` answers the plain text `ok`.

## Sessions

One session is one agent working.

| Method and path | Body | Result |
|---|---|---|
| `POST /sessions` | `name`, `task`, `priority` (1 high, 2, 3 low), `cwd`, `private` | `{session_id}` |
| `GET /sessions` | | list |
| `POST /sessions/{id}/heartbeat` | `status?`, `holding?`, `capacity?`, `keepalive?` | see below |
| `GET /sessions/{id}/inbox?peek=1` | | unread messages; `peek=0` marks them read |
| `DELETE /sessions/{id}` | | ends the session and releases its leases (a job that is still running keeps its own) |
| `POST /sessions/{id}/priority` | `priority` | `{ok, priority}` |
| `POST /sessions/{id}/notes` | `text` | a private note to the agent, delivered by heartbeat |
| `POST /sessions/{id}/commands` | `kind`, `job_id?`, `value?` | `kind`: `pause`, `resume`, `stop_after_save` (alias `stop_after_epoch`), `cancel`, `set_priority` |
| `POST /sessions/{id}/pause`, `.../resume` | | pauses or resumes all of the session's jobs |

A heartbeat answers with `{ok, server_time, commands, notes, job_changes, flags, lease_changes, settings,
guard, heat, cpu_cap, gpu_cap, explanation_requests?}` and marks the delivered messages as read. With
`keepalive: true` (for background helpers) notes and commands stay unread and only their counts come back
(`unread_notes`, `unread_commands`). `explanation_requests` lists up to ten running jobs that have no
explanation yet; it repeats until they have one.

`capacity` (also `POST /capacity` with `session_id`) reports a cloud runtime: `backend` (`colab` or
`kaggle`), `gpu`, `gpu_count`, `vram_total_gb`, `vram_used_gb`, `runtime_left_min`, `weekly_quota_left_h`,
`weekly_quota_total_h`, `private`.

A session that stops sending heartbeats for 2 minutes loses its leases, except those of jobs that are still
alive.

## Tabs and records

A tab is one experiment's page in the dashboard.

| Method and path | Body |
|---|---|
| `POST /tabs` | `session_id`, `title` (required), `source?` → `{tab_id}` |
| `GET /tabs`, `GET /tabs/{id}`, `DELETE /tabs/{id}` | |
| `PUT /tabs/{id}/idea` | `{idea, why, success, private?}` |
| `PUT /tabs/{id}/plan` | array of `{step, state: done\|running\|next\|skipped, note, private?}` |
| `PUT /tabs/{id}/health` | array of `{metric, now, expected, verdict: normal\|watch\|unusual\|not_comparable, why, private?}` |
| `PUT /tabs/{id}/facts` | array of `{label, value, source}` |
| `POST /tabs/{id}/recap` | array of 1 to 4 `{msg, source}` |
| `POST /decisions` | `tab_id`, `what`, `why`, `source` |
| `POST /events` | `msg`, `level: info\|warn\|error`, `session_id?`, `tab_id?`, `job_id?`, `source` |
| `GET /events?limit=&tab_id=` | |
| `POST /versions` | `artifact`, `version`, `kind?: model\|dataset\|script\|config`, `session_id`, `tab_id?`, `where` (never published), `metric`, `change` |
| `POST /baselines` | `metric`, `value`, `tab_id?`, `session_id?`, `source`, `source_url?`, `title?`, `authors?`, `year?`, `comparable?`, `setup?`, `note?`, `run?` |
| `POST /panels` | `panel_id` (upsert key), `title`, `kind`, `spec`, `tab_id?` (none = overview), `zone?: curves\|research\|tiles` |
| `DELETE /panels/{panel_id}` | |

Panel kinds and their `spec`:

- `line`: `{x_label?, y_label?, series: [{name, source, run?, metric?, points?: [[x, y], ...]}]}`. A series
  with `run` and `metric` is filled from the stored metrics.
- `bar`: `{y_label?, bars: [{label, value, source}]}`
- `table`: `{columns: [...], rows: [[...]]}`
- `stat`: `{value, label, sub?}`
- `text`: `{text}`
- `comparison`: `{metric, higher_is_better?, rows: [{label, value, source, source_url?, note?}]}`

## Jobs

A job is one run. States: `running`, `pausing`, `paused`, `resuming`, `needs_relaunch`, `finished`. Pause
reasons: `user`, `sleep`, `guard`, `quota`, `heat`. A finished job has `end_reason`: `done`, `cancelled`,
`failed` or `stopped`.

`POST /jobs`

- `session_id`, `tab_id?`, `backend: mac|colab|kaggle`, `label`
- `explanation`: one plain sentence saying what runs and why it matters (up to 600 characters; common
  sensitive patterns are removed)
- `resume_cmd?`, `checkpoint_dir?`, `cwd?` (absolute; a relaunch starts there), `total_steps?`
- `pid?`, `self_pid?` (the reporting process is the job itself), `self_pgid?` (it leads its own process group)
- `needs_mac?` (cloud jobs: the job depends on this computer being awake), `managed_command?` (set by
  `mlp run`), `private?`

It returns `{job_id, state, job_token?, explanation_needed?}`. Cloud jobs get a `job_token` for the relay.

| Method and path | Purpose |
|---|---|
| `GET /jobs` | jobs as in the state |
| `GET /jobs?state=&before=&limit=` | page through jobs, newest first (`limit` 1 to 200, default 50) |
| `GET /jobs/{id}` | one job |
| `GET /jobs/{id}/details?limit=20&before=` | its events, local technical details and up to four metric series; pass `next` as `before` for older events |
| `PUT /jobs/{id}/explanation` | `{explanation, session_id?}` |
| `POST /jobs/{id}/state` | report the real state: `{state, reason?, exited?, released?, end_reason?, pid?, cwd?}` (a bare state name works too) |
| `GET /jobs/{id}/control` | the control object |

The **control object** is what a job should do: `{job_id, state, desired: running|paused, reason,
exit_after_save, stop_after_epoch, stop_after_save, cancel, expected_step, fresh_start, accept_older,
throttle, min_restore_step}`. `stop_after_save` and `stop_after_epoch` are the same thing.

`finished` is final. The one exception: a `running` report from a new process on this computer reopens the
job.

## Leases

A lease is the permission to use CPU, RAM and GPU.

`POST /leases {session_id, job_id?, backend, cpu_cores, ram_gb, gpu, vram_gb, est_minutes, private?}` →
`{lease_id, status: granted|queued|refused, reason, position?, claim_required?}`

`GET /leases` lists granted and queued ones. `DELETE /leases/{id}` releases one; do it after the worker has
exited.

- **Order:** priority (1 first), then age, per backend. Nothing overtakes the head of its queue. A paused
  job keeps its place but does not block others.
- **On this computer** a lease is granted when the backend is on, the memory guard has not tripped, the fans
  are not over the limit, the caps in [Settings](#settings) allow it, the cores and a GPU slot are free, and
  free RAM minus the RAM already promised minus this request stays at or above `ram_headroom_gb`.
- **RAM promise:** a granted lease keeps counting the RAM its job has not allocated yet (`ram_gb` minus the
  private memory of its process tree). Without a process to measure, the full `ram_gb` counts until release.
- **Cloud:** a GPU lease respects the reported `gpu_count` and, on Kaggle, the weekly quota.
- **Refused:** the backend is off, or the request can never fit.
- **Claiming** (used by `mlp run`): register the job with `managed_command: true` and request the lease with
  `waiter_pid` and `claim_required: true`. Once `claim_required` comes back, poll
  `POST /leases/{id}/claim {session_id, job_id, waiter_pid}` until it returns `{status: "granted", claimed:
  true}`, then start the process. A grant that was never claimed is taken back if the launcher exits.

## Progress and metrics

`POST /jobs/{id}/progress {step, total_steps?, epoch?, last_checkpoint_at?, compute_s?, vram_pct?, state?,
pid?, run?, metrics?: {name: value}, resumed_from_step?, private?}` answers with the control object. Jobs
poll it every few seconds; `mlp.py` does this from a background thread.

`POST /metrics` takes one object or a list: `{run, name, value, step, version?, session_id?, tab_id?,
job_id?, source?, private?}`. An envelope `{private?, session_id?, tab_id?, job_id?, metrics: [...]}` applies
to all of its items. Answer: `{ok, count}`. `GET /metrics?run=&name=&tab_id=&limit=5000` reads them.

**Anomaly flags** are raised for: VRAM above 90 %, a loss that is NaN or jumps to over 3x its rolling median,
no new best value for `stall_steps` steps, and no checkpoint for 15 minutes. They go to the session's inbox
and to `state.flags`.

A cloud job that should be reporting and says nothing for 10 minutes is taken to have lost its runtime
(30 minutes for a freshly pushed Kaggle notebook).

## Pause, resume, stop and cancel

| Method and path | Effect |
|---|---|
| `POST /jobs/{id}/pause {reason?}` | pause; a `user` pause is never undone automatically |
| `POST /jobs/{id}/resume` | resume; an exited job is [relaunched](#relaunch) |
| `POST /jobs/{id}/stop` | save if possible and end the process to free its RAM; the job stays paused |
| `POST /jobs/{id}/stop-after-save` | stop after the next checkpoint, then stay paused (old name: `stop-after-epoch`) |
| `POST /jobs/{id}/cancel` | end the job (`end_reason: cancelled`) |
| `POST /pause-all`, `POST /resume-all` | every unfinished job; resume-all covers every pause reason |

A job that uses `mlp.py` pauses cooperatively: it reads `desired: paused`, saves, and reports `paused`. A
command the coordinator or `mlp run` started in its own process group is frozen in place instead (0 % CPU,
RAM still held, nothing lost). Resume continues it at once.

## Relaunch

Resume on a job whose process or runtime is gone starts it again:

- **This computer, with `resume_cmd`:** the coordinator runs it in the job's recorded directory, in a new
  process group, once the old process is verifiably gone, the guard allows it and a lease of the same size is
  granted. Meanwhile the job is `resuming` with the reason `waiting for resources`. Output goes to
  `logs/job_<id>.log` in the data folder.
- **Kaggle, with `resume_cmd`** (a notebook folder, a `user/notebook` slug, or
  `kaggle kernels push -p <folder>`): the coordinator pushes the notebook with the Kaggle CLI.
- **Anything else** (Colab, no `resume_cmd`): the job becomes `needs_relaunch` and its session gets a
  `relaunch` command.

A job that restarts from no checkpoint, or from one more than 15 minutes of work behind, is held until Resume
is pressed again.

## Settings

`GET /settings`, `PUT /settings {partial}`. A change is checked as a whole: if one value is refused, nothing is
saved. Unknown keys are ignored.

| Key | Default | Meaning |
|---|---|---|
| `backends` | `{mac, colab, kaggle: true}` | where new work may be scheduled |
| `ram_headroom_gb` | an eighth of the RAM, 2 to 8 | RAM to keep free |
| `guard_mode` | `growth` | `growth` or `strict` |
| `swap_growth_mb` | 64 macOS, 1024 Windows, 256 Linux | allowed swap growth in `growth` mode |
| `pause_cloud_on_sleep` | false | pause cloud jobs while this computer sleeps |
| `keep_warm_minutes` | 20 | how long an idle Colab runtime is kept |
| `stall_steps` | 500 | steps without a new best before a flag |
| `public_site_url` | `""` | your own public site; empty or `https://...` |
| `wake_grace_s` | 180 | no leases are reclaimed this long after waking |
| `max_mac_jobs` | 0 | leases granted at once on this computer (0 = no limit) |
| `max_cpu_cores`, `max_ram_gb` | 0 | caps on what those leases add up to (0 = no cap) |
| `mac_gpu_slots` | 1 | GPU jobs at once on this computer (0 = none) |
| `cpu_cap_pct`, `gpu_cap_pct` | 0 | usage targets: 0 (off) or 10 to 95 |
| `fan_limit` | `full` | `quiet` (2000 RPM), `balanced` (3500), `full` (no limit), `custom`; only `full` outside macOS (400) |
| `fan_max_rpm` | 3000 | the `custom` limit, 1500 to 7000 (macOS only) |
| `throttle_agent_children` | true | lower the priority of unregistered agent processes (macOS and Windows) |
| `throttle_agent_duty` | false | also slow those using over two cores for 30 seconds |
| `publish_unmarked` | false | also publish records written by versions that did not yet store their privacy flag |

`publish_auto_minutes` no longer exists (400): publishing is always manual.

## Memory guard and throttling

**Memory guard.** It trips after two bad samples in a row: free RAM under `ram_headroom_gb`, swap use above
the allowed growth (`growth`) or any swap at all (`strict`), or critical memory pressure. While tripped, no
new lease is granted, and it asks the newest lowest-priority job on this computer to save and stop, one at a
time. If the process is still there after 45 seconds it is force-stopped only if the coordinator can prove it
is the job's own process; otherwise its session gets a `stop_job` command. A Resume pressed during a trip is
kept and carried out afterwards.

**CPU and GPU targets** (`cpu_cap_pct`, `gpu_cap_pct`) refer to total use of the computer. Tracked jobs are
slowed in short stop-and-continue slices, never below 20 % run time. The GPU target slows only jobs that hold
a GPU lease, and is suspended while there is no fresh GPU reading. Bursts and other applications can exceed a
target. `state.cpu_cap` and `state.gpu_cap` show `{limit_pct, total_pct, active, duty, unreachable, action,
...}`.

**Fan limit** (macOS only). A helper reports fan speeds and the thermal state. Above the limit, tracked jobs
are slowed in steps and, if that is not enough, the lowest-priority one is paused with reason `heat` until it
has cooled. `state.heat` is `{limit_rpm, status: ok|over|cooling|no_readings, level, since, action}`.

A slowed job has `throttle` (level 1 to 5) and `throttle_reasons` (`CPU`, `GPU`, `fans`). Whatever was stopped
is continued when the coordinator exits, and by a watchdog if it dies.

## History and archive

- `GET /job-history?kind=finished|archived&q=&outcome=&tab_id=&limit=30&cursor=` → `{items, next}`. `limit` is
  1 to 100, `q` up to 200 characters, `outcome` (finished only) is `done`, `failed`, `cancelled`, `stopped` or
  `refused`.
- `POST /jobs/cleanup {}` previews which abandoned jobs would be archived and why others are kept;
  `{"apply": true}` archives them.
- `POST /jobs/{id}/restore` brings an archived job back. It never starts anything, and restored jobs are left
  alone for seven days. Other actions on an archived job get 409.

The coordinator also archives by itself (at most once a minute, never during a guard or fan intervention, and
never a job with a live process, a lease or an action in flight):

| Job with no activity | Owner gone | Owner connected |
|---|---:|---:|
| Registration that never reported | 15 minutes | 1 hour |
| Plain command with evidence it exited | 1 hour | 6 hours |
| Training, checkpoint or cloud work | 24 hours | 72 hours |

Archiving changes nothing else about a job. A new report or lease request from it brings it back.
`MLP_NO_AUTO_ARCHIVE=1` turns the automatic sweep off.

## Sleep and wake

`POST /system/sleep` pauses local jobs (and cloud jobs with `pause_cloud_on_sleep`); `POST /system/wake`
resumes the jobs that were paused for sleep. On macOS a helper process calls them. A large gap in the clock is
also treated as a wake.

## Public site and relay

Optional and off until `public_site_url` is set and a publish token exists. See `public-site/README.md`.

- `GET /publish/preview` returns exactly what would be published.
- `POST /publish` sends it. It answers `{ok, bytes, rev}`, or `{ok: false, error}` with 400 (not set up),
  413 (over 4 MB) or 502 (the site failed). Nothing is ever published on a timer.
- The snapshot is built from an allowlist: no settings, paths, commands, process ids, tokens, notes, fan or
  throttle data, and nothing private. Text is scrubbed (`[path]`, `[email]`, `[ip]`, `[secret]`, `[host]`,
  `[user]`).

While a cloud job is live and a site is set, the site also relays its control: the coordinator pushes control
documents within about half a second of a change, and reads buffered progress once a minute, acknowledging it
after it has been stored. Notebooks use:

| Path on the site | Use |
|---|---|
| `GET /api/job/control` | the job's control document (`Authorization: Bearer <job_token>`) |
| `POST /api/job/progress` | `{items: [...]}`, at most 20 per request; 429 when a buffer is full, 410 when the job has finished |
| `POST /api/snapshot`, `POST /api/progress-drain` | the coordinator only (publish token) |

## State shape

`GET /state` returns everything. `GET /state?compact=1` is what the dashboard uses: unfinished jobs plus the 20
most recently finished, without launch commands, folders or tokens, plus recent `mac_history` samples. The
full form lists finished jobs of the last seven days.

`GET /stream` (and `/stream?compact=1`) is a Server-Sent Events stream: `event: state` with the whole state on
connect and after changes (at most every 250 ms), and `event: sys` every 1 to 2 seconds with `{mac, guard,
heat, cpu_cap, gpu_cap, ts}`.

```
{
  platform: "macos" | "windows" | "linux",     // missing means "macos"; the dashboard words itself by it
  server: {version, started_at, pid, rss_mb, uptime_s, relay_quarantined, mac_awake, last_wake_at,
           public: false, publish: {last_at, last_ok, last_error, site_url, configured}},
  mac: {cpu_pct, cores, ram_total_gb, ram_available_gb, ram_used_pct, pressure: normal|warn|critical,
        swap_used_mb, swap_total_mb, gpu_pct, ts, fans: [{rpm, max}] | null, thermal | null},
  guard: {mode, status: ok|watch|tripped, reason, swap_baseline_mb, headroom_gb, free_gb, ...},
  heat: {...}, cpu_cap: {...}, gpu_cap: {...}, mac_history: [[ts, cpu, gpu, ram, fan_rpm], ...],
  cloud: {colab: Capacity|null, kaggle: Capacity|null},
  settings: {...},
  history: {finished, archived, last_archive_at},
  sessions: [{id, name, task, priority, status: active|stale|ended, last_heartbeat, created_at, holding,
              leases, jobs, tab_ids, cwd}],
  tabs: [{id, session_id, title, source, created_at, updated_at, idea, plan, health, health_checked_at,
          recap, decisions, facts, baselines}],
  jobs: [{id, session_id, tab_id, backend, label, explanation, state, reason, end_reason, needs_mac, step,
          total_steps, epoch, progress (0-1 | null), last_checkpoint_at, last_progress_at, compute_s,
          vram_pct, throttle, frozen, relaunches, created_at, updated_at, ended_at, waiting_since,
          archived_at, unverified?, ...}],
  leases: [{id, session_id, job_id, backend, cpu_cores, ram_gb, gpu, vram_gb, est_minutes, status, reason,
            created_at, granted_at, waiting_since}],
  queue: [queued leases in scheduling order, with position, priority, session_name],
  events: [the last 200, newest first],
  flags: [open anomaly flags],
  versions: [...], baselines: [...], panels: [...],
  metrics: {"<run>|<name>": {run, name, tab_id, source, points: [[step, value], ...], last, best}}
}
```

The public snapshot has the same shape cut down to the allowlist, with `generated_at`, the same `platform`
and `server.public: true`.

## Platform support

The API is the same on macOS, Windows and Linux. `platform` in the state says which one is running, and server
messages name the computer "Mac", "PC" or "computer" to match.

| Feature | macOS | Windows | Linux |
|---|---|---|---|
| Sessions, jobs, leases, progress, caps, pause, resume, stop | yes | yes | yes |
| GPU usage reading (needed for the GPU target) | yes | yes | NVIDIA or AMD |
| Fan readings, fan limit, thermal state | yes | no | no |
| Lowering the priority of processes | yes | yes | no |
| Automatic sleep and wake helper | yes | no (`/system/sleep`, `/system/wake`, or a clock gap) | no (same) |
| Publish token | Keychain | file | file |

The publish token is `MLP_PUBLISH_TOKEN` if set. Otherwise it is read from the Keychain (service
`mlprogress-publish`, account `mlprogress`) on macOS, and from the file `mlprogress-publish.token` in the data
folder elsewhere. Keep that file readable by your user only.

## Environment variables

| Variable | Effect |
|---|---|
| `MLP_HOME` | data folder (default `~/.ml-progress`) |
| `MLP_DB` | database file (default `state.db` in the data folder) |
| `MLP_PORT` | port (default 7777) |
| `MLP_DEV=1` | allow the Vite dev server's origin |
| `MLP_PUBLISH_TOKEN` | publish token for the public site |
| `MLP_NO_SLEEPWATCH=1` | do not start the sleep helper |
| `MLP_NO_AUTO_ARCHIVE=1` | do not archive abandoned jobs automatically |

A coordinator with its own port, database or data folder is a **test instance**: it does not read the publish
token, call the Kaggle CLI, or start the sleep or fan helpers. `MLP_ALLOW_KEYCHAIN=1`, `MLP_ALLOW_KAGGLE=1`
and `MLP_ALLOW_FANWATCH=1` allow each one.
