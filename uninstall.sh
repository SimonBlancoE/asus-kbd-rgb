#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required but not found." >&2
  exit 1
fi

if [ "$(id -u)" -eq 0 ]; then
  exec python3 "$SCRIPT_DIR/kbd-rgb.py" uninstall "$@"
fi

exec sudo python3 "$SCRIPT_DIR/kbd-rgb.py" uninstall "$@"
