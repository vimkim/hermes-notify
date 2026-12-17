#!/usr/bin/env bash
# Configure hermes-notify and hermes-notify-web systemd user units and write token without starting services.
set -euo pipefail

port="${1:-8777}"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
web_unit="$unit_dir/hermes-notify-web.service"
just_bin="$(command -v just)" || { echo "setup: 'just' not found in PATH" >&2; exit 1; }
uv_bin="$(command -v uv)" || { echo "setup: 'uv' not found in PATH" >&2; exit 1; }
path="$(dirname "$uv_bin"):$(dirname "$just_bin"):$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

PYTHONPATH="$repo/src" python3 -m hermes_notify.service setup

mkdir -p "$unit_dir"
tmpdir="$(mktemp -d "${TMPDIR:-/tmp}/hermes-notify-web-unit.XXXXXX")"
trap 'rm -rf "${tmpdir:?}"' EXIT
staged="$tmpdir/hermes-notify-web.service"
sed -e "s|@REPO@|$repo|g" -e "s|@JUST@|$just_bin|g" -e "s|@PATH@|$path|g" -e "s|@PORT@|$port|g" \
    "$repo/assets/systemd/hermes-notify-web.service.in" > "$staged"
systemd-analyze --user verify "$staged"

if [[ -f "$web_unit" ]] && cmp -s "$staged" "$web_unit"; then
    echo "setup: $web_unit is up to date"
else
    tmp="$(mktemp "$unit_dir/.hermes-notify-web.XXXXXX")"
    cp "$staged" "$tmp"
    chmod 600 "$tmp"
    mv "$tmp" "$web_unit"
    echo "setup: wrote $web_unit"
fi
systemctl --user daemon-reload
uv run --locked --quiet hermes-notify-web --init-token
echo "setup: registered hermes-notify-web.service. Start with: just web-up"
