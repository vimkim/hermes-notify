<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/hero-light.svg">
    <img src="./assets/readme/hero-light.svg" width="100%" alt="hermes-notify: shared Discord outbox, CI watch notifier, and web dashboard">
  </picture>
</p>

<p align="center"><strong>English</strong> · <a href="./README.ko.md">한국어</a></p>

`hermes-notify` is a shared Discord outbox, kind-based channel router, and standalone [`cubrid-ci-watch`](https://github.com/vimkim/cubrid-ci-watch) notifier written with Python 3.11+ standard library modules only. It deduplicates messages by `dedupe_key` in SQLite WAL, routes notification kinds through [`hermes`](https://github.com/NousResearch/hermes-agent), and serves a read-mostly web dashboard on port `8777`.

## How it works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/how-it-works-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/how-it-works-light.svg">
    <img src="./assets/readme/how-it-works-light.svg" width="100%" alt="hermes-notify architecture connecting CLI callers, cubrid-ci-watch, SQLite WAL outbox, config.json routes, Discord delivery, and web dashboard">
  </picture>
</p>

CLI callers enqueue notifications directly, and the `tick` loop polls `cubrid-ci-watch events --after <cursor>` every 15 seconds while recording best-effort PR notes in [`work-tracker`](https://github.com/vimkim/work-tracker). Every row lives in `notify.sqlite3` under `UNIQUE(dedupe_key)` and `fcntl.flock` locks (`flush.lock`, `tick.lock`, `serve.lock`), and cards are trimmed to 1,900 characters without dropping PR links, run URLs, or `ACT-<N>` action codes. Uncertain deliveries (interrupted claims, timeouts, non-zero exits, or malformed JSON) move to `unknown` rather than auto-retrying; the web dashboard reads SQLite with `mode=ro`, guards `POST` mutations with a `0600` `web-token`, and serves the interactive explainer at `/architecture` (built from `docs/architecture.archify.md` to `docs/architecture.html`, plus Scalar OpenAPI docs at `/api-docs` and `/openapi.json`).

## Quickstart

Requires **Python 3.11+**, the **`hermes`** CLI configured for Discord, and optionally [`cubrid-ci-watch`](https://github.com/vimkim/cubrid-ci-watch) and [`work-tracker`](https://github.com/vimkim/work-tracker).

```sh
just sync        # install CLIs from uv.lock and restart active units only (or run `just --choose`)
hermes-notify init --default-target discord:#general
hermes-notify enqueue --dedupe-key "ci-passed:1001" --kind ci_passed --title "PR #1001 CI passed" --pr 1001 --flush
```

Check your environment, routes, token, docs, and units with `just doctor`.

## Usage and configuration

Pass `--state-dir PATH` before any subcommand to override `$XDG_STATE_HOME/hermes-notify` (default `~/.local/state/hermes-notify`).

### Initialize, route, and inspect

```sh
hermes-notify init --default-target discord:#general --route ci_passed=discord:#ci-pass --json
hermes-notify init --disable-ci-watch --disable-work-tracker --json   # outbox-only mode
hermes-notify init --disable-delivery --json                         # pause flush, keep pending rows
hermes-notify init --disable-delivery --drop-when-paused --json      # pause flush and discard new enqueues
hermes-notify init --enable-delivery --queue-when-paused --json      # resume flush and queue while paused
hermes-notify status --json

hermes-notify route list
hermes-notify route set ci_failed discord:#ci-fail
hermes-notify route set ci_early_failure discord:#ci-fail
hermes-notify route unset ci_failed
hermes-notify route check --json
```

### Enqueue, flush, resolve, and poll

```sh
hermes-notify enqueue --dedupe-key "review:1001" --kind ask_merge_pr \
  --title "Ready to merge PR #1001" --pr 1001 --action-code ACT-1 \
  --run-url "https://github.com/CUBRID/cubrid/actions/runs/10000000001" --flush --json

hermes-notify flush --json
hermes-notify flush --target discord:#sandbox --json
hermes-notify flush --force --json   # send even when delivery_enabled is false

hermes-notify resolve --dedupe-key "ci-failed:1001" --outcome sent --reason "verified in channel"
hermes-notify resolve --dedupe-key "ci-failed:1001" --outcome pending --reroute --reason "retry after route fix"
hermes-notify dismiss --dedupe-key "ci-failed:1001" --reason "superseded"
hermes-notify dismiss --all-pending --reason "clear paused queue"

hermes-notify tick --json          # poll cubrid-ci-watch once and flush outbox
hermes-notify serve --interval 15  # run continuous tick loop in foreground
```

### Outbox safety rules

| Guard | Behavior |
| --- | --- |
| Idempotent storage | `notify.sqlite3` (`notifications` and `meta` tables) enforces `UNIQUE(dedupe_key)` in WAL mode. |
| Card size bound | `render_card` caps output at 1,900 characters, trimming summaries first so links and `ACT-<N>` codes remain intact. |
| Same-tick flake filter | Suppresses `ci_early_failure` when a `complete`, `deadline`, `head_changed`, or `superseded` event arrives for the same watch request in the same `tick`. |
| Cursor bootstrap | When `ci_watch_cursor` is unset in `meta`, the first `tick` jumps to the latest event ID without flooding history. Pass `--ci-watch-cursor 0` to `init` to replay from the start. |
| Pause policy | When `delivery_enabled` is `false`, new enqueues stay `pending` by default; enabling `drop_when_paused` drops new enqueues instead of queueing them. |
| Fail-closed `unknown` | Interrupted `claimed` rows, timeouts, non-zero exits, and invalid JSON transition to `unknown` until cleared via `resolve`. |

### Background daemon and web dashboard (Linux / systemd)

The notifier runs as `hermes-notify.service` and the web dashboard (`http://192.168.4.2:8777/`) runs as `hermes-notify-web.service`. Run `loginctl enable-linger $USER` if you want boot autostart. Read routes (`/` and `GET /api/*`) require no login; write routes (`POST /api/*`) require the `0600` token at `~/.config/hermes-notify/web-token` (Bearer header or signed `HttpOnly` cookie).

```sh
just setup              # write notifier + web systemd user units and create web-token
just init-token         # create or verify ~/.config/hermes-notify/web-token without printing it
just up                 # start hermes-notify.service
just down               # stop hermes-notify.service
just restart            # restart hermes-notify.service
just web-up             # start and enable hermes-notify-web.service on 192.168.4.2:8777
just web-down           # stop and disable hermes-notify-web.service
just web-restart        # restart hermes-notify-web.service
just web-logs           # follow hermes-notify-web.service journal logs
just serve              # run web dashboard in foreground on 0.0.0.0:8777
just serve-dev2         # run web dashboard in foreground on 192.168.4.2:8777
just serve-notifier     # run notifier tick loop in foreground
just status             # show notifier, outbox, and web service status
just logs               # follow hermes-notify.service journal logs
just autostart enable   # enable boot autostart for hermes-notify.service (or disable)
just passed             # list CI passes from outbox for a KST date
```

### Environment variables

| Variable | Purpose |
| --- | --- |
| `XDG_STATE_HOME` | Base directory for `hermes-notify/notify.sqlite3` and `config.json`. |
| `XDG_CONFIG_HOME` | Base directory for `systemd/user/hermes-notify.service` and `hermes-notify/web-token`. |
| `HERMES_NOTIFY_HERMES` | Override path or binary name for `hermes`. |
| `HERMES_NOTIFY_CI_WATCH` | Override path or binary name for `cubrid-ci-watch`. |
| `HERMES_NOTIFY_WORK_TRACKER` | Override path or binary name for `work-tracker`. |
| `HERMES_NOTIFY_TARGET` | Fallback Discord target when neither `routes[kind]` nor `default_target` is set. |
| `HERMES_NOTIFY_SERVICE_NAME` | Override systemd user unit filename (default: `hermes-notify.service`). |
| `HERMES_NOTIFY_WEB_TOKEN_FILE` | Override path to the `0600` dashboard write-auth token file. |

## Development and license

Run the test suite, CLI smoke checks, and architecture explainer build with `just`:

```sh
just test    # python unittest discovery across tests/
just check   # run tests plus --help smoke checks for both CLIs
just docs    # rebuild docs/architecture.html from docs/architecture.archify.md
```

The README diagram source lives at `assets/readme/source/how-it-works.json`. Regenerate `assets/readme/how-it-works-{light,dark}.svg` with Archify `finalize architecture` (`--repo-root . --quality showcase`) and `export-svg.mjs` after changing the source or core flows.

No `LICENSE` file is currently present in this repository.
