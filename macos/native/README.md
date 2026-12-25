# ML Progress for macOS, in C++

This folder is a second version of the coordinator in `coordinator/` (Python), for macOS only. It has the same HTTP API, the same
database file and the same dashboard, and makes the same decisions, but it needs far less memory and CPU (about 1 MB at rest with a 13 MB
database), and it exits when there is nothing to do: launchd starts it again on the next request. You can go back to the Python version
at any time, on the same database.

| program | what it does |
|---|---|
| `mlpd` | the coordinator. It also watches sleep and wake and reads the fans, so it needs no helper programs |
| `mlp-run` | the part of `mlp run` that waits while your command runs, in about a twentieth of the memory. `bin/mlp` starts it by itself |
| `ML Progress.app` | a menu bar item with the running jobs (source: `../menubar`). Works with both versions |
| `sleepwatch`, `fanwatch` | sleep and fan helpers for the **Python** coordinator (source: `../sleepwatch`). `mlpd` does not use them |

## Build

You need Apple's Command Line Tools (`xcode-select --install`). Xcode is not needed, and nothing is downloaded. The code uses functions of
macOS 14; so far it has been built and tested only on macOS 27 with Apple silicon.

    make                 # build/mlpd and build/mlp-run
    make app             # build/ML Progress.app
    make helpers         # build/sleepwatch and build/fanwatch
    make install-check   # lists every file, where it goes, and whether it is built

`make B=<folder>` builds somewhere else.

## Install

`python3 install.py --native` in the repo's main folder builds and installs the coordinator; only the menu bar app is left to you. This is
what it does, for doing it by hand. `<base>` is the folder ML Progress is installed in, normally `~/.ml-progress`.

| file | goes to | needed |
|---|---|---|
| `build/mlpd` | `<base>/native/mlpd` | yes |
| `build/mlp-run` | `<base>/bin/mlp-run`, beside the real `mlp` file | yes. Without it `mlp run` still works, in Python |
| `launchd/com.mlprogress.coordinator.plist` | `~/Library/LaunchAgents/com.mlprogress.coordinator.plist` | yes |
| `web/dist` of this repo, built | `<base>/web/dist` | for the dashboard |
| `build/ML Progress.app` | `/Applications` or `~/Applications` | no |
| `build/sleepwatch`, `build/fanwatch` | `<base>/sleepwatch/` | only with the Python coordinator |

1. Put the files in place with `install` or `mv`, not with `cp` over an old file: macOS kills a program whose signed file was changed
   in place.
2. The plist is a template. Write the absolute path of `<base>` for every `@BASE@` and that of the home folder for every `@HOME@`,
   with `&` and `<` escaped as in XML (launchd does not understand `~`). Create `<base>/logs`.
3. Stop the other coordinator first. Both need port 7777, and only one may use the database.
4. `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.mlprogress.coordinator.plist`
   (to stop it: `launchctl bootout gui/$(id -u)/com.mlprogress.coordinator`)
5. `curl http://127.0.0.1:7777/health` answers `ok`.

`mlpd` takes the folder above its own (`<base>/native/mlpd` → `<base>`) as the installation: the dashboard comes from `<base>/web/dist`
and the Kaggle tool from `<base>/venv/bin/kaggle`. launchd holds the port (`Sockets`, named `Listener`), so the program can exit when idle.

### Environment variables

The plist sets what is needed: `PATH` (jobs that are started again inherit it), `PYTHONUNBUFFERED=1` (for those jobs), and
`MallocSpaceEfficient=1`, `MallocMaxMagazines=1`, `MallocNanoZone=0` (they keep `mlpd` small; jobs do not inherit them).
Everything else is optional:

| variable | meaning |
|---|---|
| `MLP_HOME` | folder of the database, logs and run files; default `~/.ml-progress` |
| `MLP_PORT` | default 7777. With launchd the port is the one in the plist's `Sockets`: change both |
| `MLP_DB` | the database file; default `<MLP_HOME>/state.db` |
| `MLP_BASE` | the installation, if it is not the folder above the program |
| `MLP_PUBLISH_TOKEN` | token for the public site; default: the Keychain item `mlprogress-publish`, account `mlprogress` |
| `MLP_NO_SLEEPWATCH`, `MLP_NO_AUTO_ARCHIVE` | `1` switches that part off |
| `MLP_IDLE_EXIT=1` | exit when idle also without launchd |
| `MLP_DEV=1` | allow the dashboard's development server (port 5173) |
| `MLP_RUN_HELPER` | for `mlp`: path of `mlp-run`; `0` = do without it |

An instance with another port, database or home folder counts as a test instance. It never reads the Keychain, runs the Kaggle tool or
reads the fans unless `MLP_ALLOW_KEYCHAIN=1`, `MLP_ALLOW_KAGGLE=1` or `MLP_ALLOW_FANWATCH=1` says so, and it refuses to open
`~/.ml-progress/state.db`.

## Test

The tests compare this version with the Python one in `../../coordinator`: the same requests and calls to both, equal answers, equal
database rows, equal states of the test processes. They need the repo's `venv` (Python 3.9 or later with psutil, fastapi and uvicorn).

    make test                      # everything: about 5 cores for 7 minutes
    make test ONLY="diff leases"   # only checks whose name contains one of these words

Every test has its own port (7802-7897) and temporary home folder. The coordinator you use, `~/.ml-progress` and other programs are not
touched; one test loads a launchd agent named `com.mlprogress.test7807` and removes it again.

- `tests/all.py` lists all checks and how to start each one alone.
- `tests/diff/` sends whole scenarios (`run.py`) and random requests (`fuzz.py`) to both versions.
- With `MLP_TEST=1` a test instance of `mlpd` has `POST /_test`, which moves its clock, sets the readings of the machine and runs the
  background loop: `{"auto": false, "clock_add": s, "wall_add": s, "sample": {...}, "fan": {...}, "tick": n, "slow": n}`.

## Known differences from the Python version

- Whole numbers beyond 64 bits become floating-point numbers. Python keeps them and answers 400 where the database cannot store them.
- `GET /jobs?before=1_000` gets 422 (Python reads it as 1000), and `before=9223372036854775808` in `/jobs/<id>/details` gets a 400 with
  another text.
- The words of 422 answers differ, and so may the words after `bad input:`.
- JSON answers have `é` where Python writes `\u00e9`. Both mean the same.
- Two additions for the dashboard and the menu bar: `GET /stream?delta=1` sends only what changed, `GET /stream?view=menu` a short list.
- `mlpd` ends with status 0 when it was idle, so that launchd leaves it alone until the next request.

## Source

`src/core.h` declares everything that `coordinator/core.py` has; functions have the same names in both.

| file | content |
|---|---|
| `main.cpp`, `conf.cpp` | start, stop, idle exit; paths and environment |
| `loop.cpp`, `http.cpp`, `sys.cpp`, `sys.heap.cpp`, `sys.time.cpp` | event loop (kqueue, one thread), HTTP server, readings of the machine, memory allocator, time zone |
| `v.cpp`, `db.cpp`, `re.cpp`, `util.cpp` | Python-like values and JSON, SQLite, regular expressions, helpers |
| `records.cpp`, `jobs.cpp`, `progress.cpp`, `leases.cpp`, `lifecycle.cpp` | sessions and records, jobs, reports, leases and memory guard, archive |
| `proc.cpp`, `throttle.cpp` | looking at processes; fan, CPU and GPU limits |
| `app.cpp`, `state.cpp`, `relay.cpp`, `public.cpp` | routes and loops, state and live streams, public site, what is taken out before publishing |
| `stubs.cpp` | stand-ins for functions that do not exist yet (`make missing` lists them; now none) |
| `run/mlp-run.c` | `mlp-run` |
