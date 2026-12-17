#!/usr/bin/env bash
# Post-pull update, run by daily-update-cubrid-dev2 after a fast-forward of main.
# Installs .venv from uv.lock and global CLIs, then restarts active units only.
# Stopped services stay stopped. Never rewrites unit files.
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo"

uv sync --locked
uv tool install --reinstall .
hermes-notify --version >/dev/null
hermes-notify-web --help >/dev/null

for unit in hermes-notify.service hermes-notify-web.service; do
    if systemctl --user is-active --quiet -- "$unit"; then
        systemctl --user restart -- "$unit"
        if ! systemctl --user is-active --quiet -- "$unit"; then
            echo "sync: $unit did not come back after restart" >&2
            exit 1
        fi
        echo "sync: restarted $unit"
    else
        echo "sync: $unit is not running; left stopped"
    fi
done
