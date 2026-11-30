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
passed *date:
    utils/ci-passed.sh {{date}}
