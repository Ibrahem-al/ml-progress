#!/bin/bash
# Start/stop an isolated coordinator on port 7778 (MLP_TEST_PORT picks another) with a throwaway DB,
# logs/ and run/ in a temp MLP_HOME, for disruptive tests like pause-all, guard trips and simulated
# sleep, so real jobs on 7777 are never touched. A test instance never reads the Keychain, never calls
# the kaggle CLI, never runs the sleep watcher or the fan monitor
# (see coordinator/core.py: ISOLATED; MLP_ALLOW_FANWATCH=1 switches that one on); tests feed
# fan readings in directly.
# Only a listener on the port that is our own coordinator (`-m coordinator`, run from this install dir)
# is stopped; anything else on the port is a conflict and is left alone.
PATH="$PATH:/usr/sbin:/usr/bin:/bin"
PORT="${MLP_TEST_PORT:-7778}"
if [ "$PORT" = 7777 ]; then echo "refusing: 7777 is the live coordinator" >&2; exit 2; fi
APP=$(cd "$(dirname "$0")/.." 2>/dev/null && pwd -P)
T="${TMPDIR:-/tmp}/mlp-test"; [ "$PORT" = 7778 ] || T="$T-$PORT"
listeners() { lsof -nP -t -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null; }
ours() {      # is pid $1 our coordinator: `-m coordinator`, run from this install dir?
  local CMD CWD REAL_CWD
  CMD=$(ps -o command= -p "$1" 2>/dev/null)
  CWD=$(lsof -a -p "$1" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -1)
  [ -n "$CWD" ] || return 1
  REAL_CWD=$(cd "$CWD" 2>/dev/null && pwd -P)
  case "$CMD" in
    *" -m coordinator"|*" -m coordinator "*) [ -n "$REAL_CWD" ] && [ "$REAL_CWD" = "$APP" ] ;;
    *) return 1 ;;
  esac
}
KILLED=""
for PID in $(listeners); do
  if ours "$PID"; then kill "$PID" 2>/dev/null; KILLED="$KILLED $PID"; continue; fi
  EXE=$(ps -o comm= -p "$PID" 2>/dev/null); EXE="${EXE##*/}"   # never its command line: it can hold credentials
  echo "port conflict: $PORT is used by pid $PID (${EXE:-unknown}), which is not our coordinator; left it running." >&2
  echo "Free the port or pick another one with MLP_TEST_PORT." >&2
  exit 3
done
# the process itself has to be gone, not just its port (up to 5 s; then, if it is still our coordinator, SIGKILL)
for PID in $KILLED; do
  for i in $(seq 1 20); do kill -0 "$PID" 2>/dev/null || break; sleep 0.25; done
  if kill -0 "$PID" 2>/dev/null && ours "$PID"; then
    kill -9 "$PID" 2>/dev/null
    for i in $(seq 1 8); do kill -0 "$PID" 2>/dev/null || break; sleep 0.25; done
  fi
done
for i in $(seq 1 20); do [ -z "$(listeners)" ] && break; sleep 0.25; done
if [ "$1" = "stop" ]; then rm -f "$T/pid"; exit 0; fi
mkdir -p "$T"; rm -f "$T"/test.db*
cd "$APP" && MLP_PORT="$PORT" MLP_HOME="$T" MLP_DB="$T/test.db" MLP_NO_SLEEPWATCH=1 \
  exec nohup ./venv/bin/python -m coordinator > "$T/coordinator.log" 2>&1 &
echo $! > "$T/pid"
for i in $(seq 1 40); do [ "$(curl -s -m 1 "http://127.0.0.1:$PORT/health")" = ok ] && { echo "test instance up on :$PORT"; exit 0; }; sleep 0.25; done
echo "test instance failed"; cat "$T/coordinator.log"; exit 1
