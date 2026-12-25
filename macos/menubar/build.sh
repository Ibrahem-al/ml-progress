#!/bin/sh
# Builds "ML Progress.app" next to this script (or in the folder given as $1), signed ad hoc.
set -eu
cd "$(dirname "$0")"
app="${1:-.}/ML Progress.app"
rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
clang -Os -fobjc-arc -mmacosx-version-min=14.0 -Wall -Wextra -Wno-unused-parameter main.m -framework AppKit \
  -Wl,-dead_strip -o "$app/Contents/MacOS/ML Progress"
strip -x "$app/Contents/MacOS/ML Progress" 2>/dev/null
cp Info.plist "$app/Contents/Info.plist"
[ -f AppIcon.icns ] && cp AppIcon.icns "$app/Contents/Resources/"
codesign --force --sign - "$app" 2>/dev/null
codesign --verify --strict "$app"
echo "$app"
