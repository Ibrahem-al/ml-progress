#!/bin/sh
# The CLI and claim tests of the repo's tests/ folder on bin/mlp: once with mlp-run (B=<build dir>, default build), once without.
N=$(cd "$(dirname "$0")/.." && pwd) || exit 1
REPO=$(cd "$N/../.." && pwd) || exit 1
B=${B:-$N/build}
PY=${PY:-$REPO/venv/bin/python}
T=$(mktemp -d "${TMPDIR:-/tmp}/mlp-cli-tests.XXXXXX") && mkdir "$T/tests" || exit 1
trap 'rm -rf "$T"' EXIT
for d in bin client coordinator; do ln -s "$REPO/$d" "$T/$d"; done
cp "$REPO"/tests/test_run_explanations.py "$REPO"/tests/test_fast_throttle.py "$REPO"/tests/test_orphans.py "$T/tests/"
unset MLP_URL MLP_SESSION_ID MLP_JOB_ID MLP_WHY MLP_HOME
bad=0
for h in "$B/mlp-run" 0; do
  for t in ${*:-test_run_explanations test_fast_throttle test_orphans}; do
    if MLP_RUN_HELPER=$h $PY "$T/tests/$t.py" > "$T/out" 2>&1; then echo "ok   $t (helper: $h): $(tail -1 "$T/out")"
    else bad=1; echo "FAIL $t (helper: $h)"; tail -30 "$T/out"; fi
  done
done
exit $bad
