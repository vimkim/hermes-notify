#!/usr/bin/env bash
# Rebuild docs/architecture.html from docs/architecture.archify.md using the archify CLI.
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
archify_arg="${ARCHIFY:-$HOME/.agents/skills/archify}"
if [[ -f "$archify_arg" ]]; then
    archify="$archify_arg"
elif [[ -f "$archify_arg/bin/archify.mjs" ]]; then
    archify="$archify_arg/bin/archify.mjs"
elif [[ -f "$HOME/.claude/skills/archify/bin/archify.mjs" ]]; then
    archify="$HOME/.claude/skills/archify/bin/archify.mjs"
else
    echo "build-docs: archify CLI not found at $archify_arg. Set ARCHIFY." >&2
    exit 1
fi

cd "$repo/docs"
node "$archify" finalize explainer architecture.archify.md architecture.html --json \
    | python3 -c 'import json, sys; d = json.load(sys.stdin); print("build-docs:", d["status"], d["artifact"]["path"]); sys.exit(0 if d["ok"] else 1)'
