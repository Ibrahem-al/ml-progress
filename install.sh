#!/bin/sh
# macOS and Linux: finds Python 3.9+ and runs install.py with the same arguments. Works from a clone, and alone:
#   curl -fsSL https://raw.githubusercontent.com/Ibrahem-al/ml-progress/main/install.sh | sh
set -eu
here=$(cd "$(dirname "$0")" 2>/dev/null && pwd || pwd)
if [ ! -f "$here/install.py" ] || [ ! -d "$here/coordinator" ]; then
    here=$(mktemp -d)
    trap 'rm -rf "$here"' EXIT
    echo "Downloading ML Progress ..."
    curl -fsSL https://github.com/Ibrahem-al/ml-progress/archive/refs/heads/main.tar.gz | tar -xz -C "$here" --strip-components 1
fi
for p in python3 python3.14 python3.13 python3.12 python3.11 python3.10 python3.9 /opt/homebrew/bin/python3 /usr/bin/python3; do
    if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
        "$p" "$here/install.py" "$@"
        exit $?
    fi
done
echo "Python 3.9 or newer is needed. macOS: xcode-select --install   Debian/Ubuntu: sudo apt install python3 python3-venv" >&2
exit 1
