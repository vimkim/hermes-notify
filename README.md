<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/readme/hero-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/readme/hero-light.svg">
  <img alt="hermes-notify architecture: CLI callers and cubrid-ci-watch events feed a shared SQLite outbox with dedupe_key idempotency and kind-based Discord routing via hermes send, while holding unknown outcomes for manual resolution" src="assets/readme/hero-light.svg" width="100%">
</picture>

# hermes-notify

Shared Discord outbox, kind-based channel router, and standalone [`cubrid-ci-watch`](https://github.com/vimkim/cubrid-ci-watch) event notifier. Deduplicates notifications by `dedupe_key` in SQLite WAL, routes message kinds to Discord channels via [`hermes`](https://github.com/NousResearch/hermes-agent), and refuses to auto-retry uncertain deliveries.

[Why](#why-this-exists) · [Requirements](#requirements) · [Installation](#installation) · [Quick Start](#quick-start) · [Commands](#commands) · [Poller Service](#background-notifier-service-linux--systemd) · [Outbox Safety](#state-idempotency--unknown-handling) · [Environment](#environment-variables) · [Testing](#testing)

</div>

---

## Why This Exists

Separating **notification persistence and routing** from CI watchers and workflow scripts stops duplicate Discord alerts across retries, background daemons, and agent restarts.

| Component | Responsibility |
| --- | --- |
| **Shared SQLite outbox** | Stores queued cards in `notify.sqlite3` (`notifications` and `meta` tables) with `UNIQUE(dedupe_key)` and `fcntl.flock` locks (`flush.lock`, `tick.lock`, `serve.lock`). |
| **Kind-based channel router** | Maps notification `kind` slugs in `config.json` (`routes`) to Discord targets with a `default_target` fallback, and verifies targets against `hermes send --list discord`. |
| **Fail-closed `unknown` handling** | Marks interrupted `claimed` rows, non-zero exits, timeouts, or malformed JSON responses as `unknown` instead of retrying blindly; operators resolve them explicitly via `resolve`. |
| **Standalone CI watch consumer** | Polls `cubrid-ci-watch events --after <cursor>`, emits `ci_early_failure` / `ci_passed` / `ci_failed` / `ci_deadline` cards (with Actions Run URLs), and logs best-effort PR notes to [`work-tracker`](https://github.com/vimkim/work-tracker). |

## Requirements

- **Python 3.11+** (standard library only; zero runtime PyPI dependencies)
- **`hermes`** CLI ([`NousResearch/hermes-agent`](https://github.com/NousResearch/hermes-agent)) configured with Discord access
- Optional: [`cubrid-ci-watch`](https://github.com/vimkim/cubrid-ci-watch) and [`work-tracker`](https://github.com/vimkim/work-tracker) (enabled by default in `tick` / `just doctor`, configurable via `init`)

## Installation

Install or refresh the global `hermes-notify` CLI with `just` and `uv`:

```sh
just sync     # or `just install` — installs via `uv tool install --reinstall .`
just doctor   # verify Python, CLIs, initialized state, Discord routes, and systemd unit
just status   # show systemd unit state and hermes-notify status summary
```

## Quick Start

```sh
# 1. Initialize state directory and routing table
hermes-notify init --default-target discord:#general
hermes-notify route set ci_passed discord:#ci-pass
hermes-notify route set ci_failed discord:#ci-fail
hermes-notify route set ci_early_failure discord:#ci-fail
hermes-notify route check

# 2. Enqueue and flush a deduplicated notification
hermes-notify enqueue \
  --dedupe-key "ci-passed:1001" \
  --kind ci_passed \
  --title "PR #1001 CI passed" \
  --pr 1001 \
  --run-url "https://github.com/CUBRID/cubrid/actions/runs/10000000001" \
  --flush

# 3. Poll cubrid-ci-watch once and flush any queued alerts
hermes-notify tick --json
```

## Commands

Pass `--state-dir PATH` before any subcommand to override `$XDG_STATE_HOME/hermes-notify`.

### Initialize & Inspect

```sh
hermes-notify init --default-target discord:#general --route ci_passed=discord:#ci-pass --json
hermes-notify init --disable-ci-watch --disable-work-tracker --json   # outbox-only mode
hermes-notify init --disable-delivery --json                         # pause Discord flush while keeping pending rows
hermes-notify init --enable-delivery --json                          # resume Discord flush
hermes-notify status --json
```

### Manage & Validate Routes

```sh
hermes-notify route list
hermes-notify route set ci_failed discord:#ci-fail
hermes-notify route unset ci_failed
hermes-notify route check --json
```

### Enqueue, Flush & Resolve

```sh
# Enqueue a compact card (truncated <= 1900 chars while preserving links and action code)
hermes-notify enqueue --dedupe-key "review:1001" --kind ask_merge_pr \
  --title "Ready to merge PR #1001" --pr 1001 --action-code ACT-1 --flush --json

# Flush pending outbox entries (override destination temporarily with --target)
hermes-notify flush --json
hermes-notify flush --target discord:#sandbox --json
hermes-notify flush --force --json   # send even when delivery_enabled is false

# Manually resolve or dismiss an outbox row
hermes-notify resolve --dedupe-key "ci-failed:1001" --outcome sent --reason "verified in channel"
hermes-notify resolve --dedupe-key "ci-failed:1001" --outcome pending --reroute --reason "retry after route fix"
hermes-notify dismiss --dedupe-key "ci-failed:1001" --reason "superseded"
hermes-notify dismiss --all-pending --reason "clear paused queue"
```

### Poll & Serve

```sh
hermes-notify tick --json         # poll cubrid-ci-watch events once and flush outbox
hermes-notify serve --interval 15 # run continuous tick loop in the foreground
```

## Background Notifier & Web Dashboard (Linux / systemd)

Run the poll/flush loop as `hermes-notify.service` and the status/control dashboard (`http://192.168.4.2:8777/`) as `hermes-notify-web.service`. Enable user linger (`loginctl enable-linger $USER`) if using boot autostart.

Read endpoints (`/` and `GET /api/*`) require no login. Write endpoints (`POST /api/*`) require the `0600` token stored at `~/.config/hermes-notify/web-token` (override with `HERMES_NOTIFY_WEB_TOKEN_FILE`). The dashboard also exposes `/architecture` and Scalar OpenAPI docs at `/api-docs` (`/openapi.json`).

```sh
just sync               # install .venv and CLIs from uv.lock and restart active services only
just setup              # write and verify notifier + web systemd user units and init web-token
just doctor             # verify CLIs, config, Discord routes, web-token, docs, and units
just init-token         # create or verify ~/.config/hermes-notify/web-token without printing it
just up                 # start hermes-notify.service
just down               # stop hermes-notify.service
just restart            # restart hermes-notify.service
just web-up             # start and enable hermes-notify-web.service on 192.168.4.2:8777
just web-down           # stop and disable hermes-notify-web.service
just web-restart        # restart hermes-notify-web.service
just web-logs           # follow hermes-notify-web.service journal logs
just serve              # run web dashboard in the foreground on 0.0.0.0:8777
just serve-dev2         # run web dashboard in the foreground on 192.168.4.2:8777
just serve-notifier     # run the notifier tick loop in the foreground
just status             # inspect notifier, outbox, and web service status
just logs               # follow hermes-notify.service journal logs
just autostart enable   # enable boot autostart for hermes-notify.service
just autostart disable  # disable boot autostart without stopping now
just docs               # rebuild docs/architecture.html from docs/architecture.archify.md
```

## State, Idempotency & Unknown Handling

- **State files**: Stored under `$XDG_STATE_HOME/hermes-notify` (default `~/.local/state/hermes-notify`) in `notify.sqlite3` and `config.json`.
- **Card size guard**: Cards are bounded to `1,900` characters. Long summaries are truncated first so PR links, Actions Run URLs, questions, and `ACT-<N>` action codes remain intact.
- **Same-tick flake suppression**: In a single `tick`, `ci_early_failure` events are suppressed if a terminal `complete` / `deadline` or `head_changed` / `superseded` event arrives for the same watch request.
- **Cursor bootstrap**: When `ci_watch_cursor` is unset in SQLite `meta`, the first `tick` advances the cursor to the latest event ID without flooding historical alerts. Pass `--ci-watch-cursor 0` to `init` to replay from the beginning.
- **Fail-closed `unknown` deliveries**: If `hermes send` fails, times out, returns invalid JSON, or crashes mid-`claimed`, the row transitions to `unknown` and is skipped by future `flush` runs until reconciled with `hermes-notify resolve`.

## Environment Variables

| Variable | Purpose |
| --- | --- |
| `XDG_STATE_HOME` | Base directory for `hermes-notify/notify.sqlite3` and `config.json`. |
| `XDG_CONFIG_HOME` | Base directory for `systemd/user/hermes-notify.service`. |
| `HERMES_NOTIFY_HERMES` | Override path or binary name for `hermes`. |
| `HERMES_NOTIFY_CI_WATCH` | Override path or binary name for `cubrid-ci-watch`. |
| `HERMES_NOTIFY_WORK_TRACKER` | Override path or binary name for `work-tracker`. |
| `HERMES_NOTIFY_TARGET` | Fallback Discord target when neither `routes[kind]` nor `default_target` is set. |
| `HERMES_NOTIFY_SERVICE_NAME` | Override systemd user unit filename (default: `hermes-notify.service`). |
| `HERMES_NOTIFY_WEB_TOKEN_FILE` | Override path to the `0600` dashboard write-auth token file. |

## Testing

```sh
just test
just check
```
