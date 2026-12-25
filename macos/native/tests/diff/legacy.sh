#!/bin/bash
# The HTTP-only suites of the Python version (tests/smoke_api.py, tests/e2e_local.py, client/mlp_selftest.py of this repo) against a native mlpd.
#
#   legacy.sh [<mlpd>]      default: $MLPD, else macos/native/build/mlpd
#   legacy.sh --ref         the same suites against the Python reference
#
# Two instances with temp homes: port 7825 for e2e_local (which starts a throwaway one on 7827), 7826 for the other two.
# The suites run from copies in a temp folder that stands in for ~/.ml-progress: nothing in the repo or in the live folder
# is written. The only changes to the copies: that folder, and the program e2e_local starts as "the coordinator that comes up late".
# Exit status 1 when a suite fails. KEEP=1 keeps the temp folder.
HERE=$(cd "$(dirname "$0")" && pwd -P); REPO=$(cd "$HERE/../../../.." && pwd -P)
PY=$REPO/venv/bin/python
BIN=${1:-${MLPD:-$HERE/../../build/mlpd}}
for v in $(env | /usr/bin/sed -n 's/^\(MLP_[A-Z0-9_]*\)=.*/\1/p'); do unset "$v"; done
if [ "$BIN" != --ref ]; then
  [ -x "$BIN" ] || { echo "no native build at $BIN" >&2; exit 2; }
  BIN=$(cd "$(dirname "$BIN")" && pwd -P)/$(basename "$BIN")
fi
T=$(mktemp -d "${TMPDIR:-/tmp}/mlpd-legacy.XXXXXX") && T=$(cd "$T" && pwd -P) || exit 2
B=$T/base PIDS=
mkdir -p "$B/venv/bin" "$B/tests" "$T/h1" "$T/h2"
cp -R "$REPO/coordinator" "$REPO/client" "$B/"
cp "$REPO/tests/smoke_api.py" "$REPO/tests/e2e_local.py" "$B/tests/"
printf '#!/bin/sh\nexec %s "$@"\n' "$PY" > "$B/venv/bin/python"; chmod +x "$B/venv/bin/python"
if [ "$BIN" = --ref ]; then
  START=("$PY" -m coordinator); LATE='[PY, "-m", "coordinator"]'
else
  START=("$BIN"); LATE="[\"$BIN\"]"
fi
"$PY" - "$B/tests/e2e_local.py" "$B" "$LATE" <<'PYEOF' || exit 2
import sys
p, base, late = sys.argv[1:]
s = open(p).read()
for a, b in (('os.path.expanduser("~/.ml-progress")', repr(base)), ('co = subprocess.Popen([PY, "-m", "coordinator"]', "co = subprocess.Popen(" + late)):
    if s.count(a) != 1:
        sys.exit("legacy.sh: e2e_local.py has changed: %r is there %d times" % (a, s.count(a)))
    s = s.replace(a, b)
if ".ml-progress" in s.replace(base, ""):
    sys.exit("legacy.sh: e2e_local.py still names the live folder")
open(p, "w").write(s)
PYEOF
export PYTHONPYCACHEPREFIX=$T/pycache PYTHONUNBUFFERED=1 MLP_NO_SLEEPWATCH=1 MLP_BASE=$B

cleanup() {
  trap - EXIT INT TERM; exec 2>/dev/null            # (bash would report each server that is ended here)
  for p in $PIDS; do kill "$p" 2>/dev/null; done
  for p in $PIDS; do for _ in $(seq 1 40); do kill -0 "$p" 2>/dev/null || break; sleep 0.1; done; kill -9 "$p" 2>/dev/null; done
  # training processes a suite may have left: only those that run the copy in this temp folder
  /usr/bin/pkill -9 -f "$B/client/mlp_selftest.py" 2>/dev/null
  [ -n "$KEEP" ] && echo "kept: $T" || rm -rf "$T"
}
trap cleanup EXIT; trap 'exit 130' INT TERM

start() {                                               # port, home
  if /usr/sbin/lsof -nP -t -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1; then echo "port $1 is in use" >&2; exit 2; fi
  (cd "$B" && MLP_PORT=$1 MLP_HOME=$2 MLP_DB=$2/state.db exec "${START[@]}" > "$2/server.log" 2>&1) &
  PIDS="$PIDS $!"
  for _ in $(seq 1 100); do [ "$(curl -s -m 1 "http://127.0.0.1:$1/health")" = ok ] && return; sleep 0.1; done
  echo "the instance on port $1 did not start:" >&2; tail -20 "$2/server.log" >&2; exit 2
}
start 7825 "$T/h1"; start 7826 "$T/h2"

one() {                                                 # name, port, home, file
  local t=$SECONDS
  (cd "$B" && MLP_URL=http://127.0.0.1:$2 MLP_HOME=$3 "$PY" "$4" > "$T/$1.log" 2>&1); echo "$? $((SECONDS - t))" > "$T/$1.rc"
}
one e2e_local 7825 "$T/h1" "$B/tests/e2e_local.py" & E=$!
one smoke_api 7826 "$T/h2" "$B/tests/smoke_api.py"
one mlp_selftest 7826 "$T/h2" "$B/client/mlp_selftest.py"
wait $E
bad=0
for s in smoke_api mlp_selftest e2e_local; do
  read -r rc secs < "$T/$s.rc"
  if [ "$rc" = 0 ] && ! grep -q "FAIL" "$T/$s.log"; then echo "PASS  $s  ($secs s)  $(grep -v '^ *$' "$T/$s.log" | tail -1 | cut -c1-150)"
  else bad=1; echo "FAIL  $s  (exit status $rc, $secs s)"; grep -n "FAIL\|Error\|Traceback" "$T/$s.log" | head -20; echo "  ... last lines:"; tail -25 "$T/$s.log" | sed 's/^/  /'; fi
done
for h in h1 h2; do grep -i "error\|traceback\|not ported" "$T/$h/server.log" | sort | uniq -c | sort -rn | head -8; done
exit $bad
