host := env_var_or_default("HOST", "0.0.0.0")
dev2_host := "192.168.4.2"
port := env_var_or_default("PORT", "8777")
web_unit := "hermes-notify-web.service"
ARCHIFY := env("ARCHIFY", env("HOME") + "/.agents/skills/archify")

# Show available commands.
default:
    @just --list

alias install := sync

# Run tests and smoke-check CLI entrypoints.
check: test
    uv run --locked hermes-notify --help >/dev/null
    uv run --locked hermes-notify-web --help >/dev/null

# Run behavior tests.
test *args:
    uv run python -m unittest discover -s tests -v {{args}}

# Execute one tick cycle once.
run *args:
    uv run hermes-notify tick {{args}}

# Install or refresh CLIs and restart active services only.
sync:
    utils/sync.sh

# Verify prerequisites, state, Discord routes, web token, docs, and systemd units.
doctor *args:
    @utils/doctor.sh {{dev2_host}} {{port}}

# Configure systemd user units for notifier and web dashboard without starting them.
setup *args:
    utils/setup-all.sh {{port}}

# Ensure the 0o600 web write-auth token file exists without printing the secret.
init-token:
    uv run --locked hermes-notify-web --init-token

# Serve the web dashboard in the foreground on 0.0.0.0.
serve:
    exec uv run --locked hermes-notify-web --host {{host}} --port {{port}}

# Serve the web dashboard in the foreground on 192.168.4.2 (used by systemd).
serve-dev2:
    exec uv run --locked hermes-notify-web --host {{dev2_host}} --port {{port}}

# Run the background notifier loop in the foreground.
serve-notifier *args:
    PYTHONPATH=src python3 -m hermes_notify.service serve {{args}}

# Start the background notifier service.
up:
    PYTHONPATH=src python3 -m hermes_notify.service up

# Stop the background notifier service.
down:
    PYTHONPATH=src python3 -m hermes_notify.service down

# Restart the background notifier service.
restart:
    PYTHONPATH=src python3 -m hermes_notify.service restart

# Start the web dashboard service now and enable it at boot.
web-up:
    systemctl --user enable --now {{web_unit}}

# Stop the web dashboard service and disable it at boot.
web-down:
    systemctl --user disable --now {{web_unit}}

# Restart the web dashboard service.
web-restart:
    systemctl --user restart {{web_unit}}

# Follow the web dashboard service logs.
web-logs:
    journalctl --user -u {{web_unit}} -n 100 -f

# Show notifier and web dashboard status without changing state.
status *args:
    @utils/status.sh {{dev2_host}} {{port}} {{web_unit}}

# Follow the notifier service logs.
logs:
    PYTHONPATH=src python3 -m hermes_notify.service logs

# Enable or disable boot autostart for the notifier service.
autostart mode:
    PYTHONPATH=src python3 -m hermes_notify.service autostart {{quote(mode)}}

# Rebuild docs/architecture.html from docs/architecture.archify.md.
docs:
    ARCHIFY="{{ARCHIFY}}" utils/build-docs.sh

# List CI passes from the outbox for a KST date (default today) and the /run command that started each run.
passed *date:
    utils/ci-passed.sh {{date}}
