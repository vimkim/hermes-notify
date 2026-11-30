# Show available commands.
default:
    @just --list

alias install := sync

# Run tests and smoke-check the CLI entrypoint.
check: test
    uv run hermes-notify --help >/dev/null
    uv run hermes-notify --version >/dev/null

# Run behavior tests.
test *args:
    uv run python -m unittest discover -s tests -v {{args}}

# Execute one tick cycle once.
run *args:
    uv run hermes-notify tick {{args}}

# Install or refresh hermes-notify on user PATH.
sync:
    #!/usr/bin/env bash
    set -euo pipefail
    uv tool install --reinstall .
    hermes-notify --help >/dev/null
    hermes-notify --version >/dev/null

# Verify prerequisites, CLI, initialized state, Discord routes, and systemd unit.
doctor *args:
    @PYTHONPATH=src python3 -m hermes_notify.service doctor {{args}}

# Configure the systemd user service unit (does not start it).
setup *args:
    PYTHONPATH=src python3 -m hermes_notify.service setup {{args}}

# Start the background notifier service.
up:
    PYTHONPATH=src python3 -m hermes_notify.service up

# Stop the background notifier service.
down:
    PYTHONPATH=src python3 -m hermes_notify.service down

# Restart the background notifier service.
restart:
    PYTHONPATH=src python3 -m hermes_notify.service restart

# Show systemd service state and hermes-notify summary.
status *args:
    @PYTHONPATH=src python3 -m hermes_notify.service status {{args}}

# Follow the systemd user service logs.
logs:
    PYTHONPATH=src python3 -m hermes_notify.service logs

# Run the notifier loop in the foreground.
serve *args:
    PYTHONPATH=src python3 -m hermes_notify.service serve {{args}}

# Enable or disable boot autostart for the background notifier service.
autostart mode:
    PYTHONPATH=src python3 -m hermes_notify.service autostart {{quote(mode)}}

# List CI passes from the outbox for a KST date (default today) and the /run command that started each run.
passed date=`TZ=Asia/Seoul date +%F`:
    #!/usr/bin/env bash
    set -euo pipefail
    db="${XDG_STATE_HOME:-$HOME/.local/state}/hermes-notify/notify.sqlite3"
    from=$(date -u -d "{{date}} 00:00 +0900" +%FT%TZ)
    to=$(date -u -d "{{date}} 00:00 +0900 + 1 day" +%FT%TZ)
    rows=$(sqlite3 -separator ' ' "$db" "select created_at, pr_number, json_extract(payload_json, '$.run_url') from notifications where kind = 'ci_passed' and created_at >= '$from' and created_at < '$to' order by id")
    [ -n "$rows" ] || { echo "no ci_passed notifications on {{date}} (KST)"; exit 0; }
    while read -r sent pr url; do
        run_id=${url##*/}
        started=$(gh run view "$run_id" -R CUBRID/cubrid --json createdAt --jq .createdAt 2>/dev/null || echo "")
        trigger=$(gh api "repos/CUBRID/cubrid/issues/$pr/comments" --paginate \
            --jq ".[] | select(.created_at <= \"$started\" and (.body | startswith(\"/run\"))) | .body" 2>/dev/null | tail -1)
        printf 'PR #%-5s  sent %s  trigger: %-24s  %s\n' "$pr" "$sent" "${trigger:-?}" "$url"
    done <<< "$rows"
