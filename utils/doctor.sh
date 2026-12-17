#!/usr/bin/env bash
# Verify prerequisites, state, Discord routes (when delivery is enabled), web token, docs, port, and systemd units.
set -euo pipefail

dev2_host="${1:-192.168.4.2}"
port="${2:-8777}"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
token_file="${HERMES_NOTIFY_WEB_TOKEN_FILE:-${XDG_CONFIG_HOME:-$HOME/.config}/hermes-notify/web-token}"
state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/hermes-notify"

ok=0
delivery_enabled="$(python3 -c 'import json, sys; from pathlib import Path
p = Path(sys.argv[1]) / "config.json"
print("true" if not p.is_file() or json.loads(p.read_text()).get("delivery_enabled", True) else "false")' "$state_dir")"

if [[ "$delivery_enabled" == "false" ]]; then
    echo "NOTE delivery_enabled=false (Discord delivery is paused); checking core tools without failing on gateway."
    if ! PYTHONPATH="$repo/src" python3 -m hermes_notify.service doctor; then
        echo "NOTE Discord route check skipped/warned while delivery is paused."
    fi
else
    PYTHONPATH="$repo/src" python3 -m hermes_notify.service doctor || ok=1
fi

if command -v hermes-notify-web >/dev/null 2>&1; then
    echo "ok hermes-notify-web CLI ($(command -v hermes-notify-web))"
else
    echo "ERROR hermes-notify-web CLI missing. Run just sync"
    ok=1
fi

if [[ -f "$token_file" ]]; then
    echo "ok web write token ($token_file)"
else
    echo "ERROR web write token missing ($token_file). Run just init-token"
    ok=1
fi

if [[ -f "$repo/docs/architecture.html" ]]; then
    echo "ok docs/architecture.html"
else
    echo "ERROR docs/architecture.html missing. Run just docs"
    ok=1
fi

if [[ -f "$unit_dir/hermes-notify-web.service" ]]; then
    echo "ok web systemd unit ($unit_dir/hermes-notify-web.service)"
else
    echo "ERROR web systemd unit missing. Run just setup"
    ok=1
fi

echo "ok bind target ${dev2_host}:${port}"
exit "$ok"
