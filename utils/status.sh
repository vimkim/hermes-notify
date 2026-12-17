#!/usr/bin/env bash
# Read-only status summary for hermes-notify notifier, outbox, and web dashboard.
set -euo pipefail

dev2_host="${1:-192.168.4.2}"
port="${2:-8777}"
web_unit="${3:-hermes-notify-web.service}"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

PYTHONPATH="$repo/src" python3 -m hermes_notify.service status

if systemctl --user show "$web_unit" --property=LoadState,ActiveState,SubState,UnitFileState,MainPID >/dev/null 2>&1; then
    props="$(systemctl --user show "$web_unit" --property=ActiveState,SubState,UnitFileState,MainPID | tr '\n' ' ')"
    echo "web_service: $web_unit $props"
else
    echo "web_service: $web_unit unavailable"
fi

if curl -fsS --max-time 2 "http://${dev2_host}:${port}/healthz" >/dev/null 2>&1; then
    echo "web_http: ok (http://${dev2_host}:${port}/)"
else
    echo "web_http: unreachable (http://${dev2_host}:${port}/)"
fi
