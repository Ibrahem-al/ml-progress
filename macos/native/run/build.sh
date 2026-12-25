#!/bin/sh
# Builds build/mlp-run, the waiting half of `mlp run` (B=<dir>: another output directory).
# Installing: move it into place (`install`, `mv`), never `cp` over the old file: macOS kills a program whose signed file was changed in place.
cd "$(dirname "$0")/.." || exit 1
B=${B:-build}
mkdir -p "$B" &&
clang -std=c17 -Os -Wall -Wextra -Wno-missing-field-initializers -fvisibility=hidden -Wl,-dead_strip -Wl,-x -o "$B/mlp-run.new" run/mlp-run.c &&
mv -f "$B/mlp-run.new" "$B/mlp-run" && ls -l "$B/mlp-run"
