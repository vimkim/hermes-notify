<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/hero-light.svg">
    <img src="./assets/readme/hero-light.svg" width="100%" alt="hermes-notify: 공유 Discord outbox, CI watch 알림 데몬, 웹 대시보드">
  </picture>
</p>

<p align="center"><a href="./README.md">English</a> · <strong>한국어</strong></p>

`hermes-notify`는 Python 3.11+ 표준 라이브러리만으로 만든 공유 Discord outbox, `kind`별 채널 라우터, 독립형 [`cubrid-ci-watch`](https://github.com/vimkim/cubrid-ci-watch) 알림 데몬입니다. SQLite WAL에서 `dedupe_key`로 중복 발송을 막고 [`hermes`](https://github.com/NousResearch/hermes-agent)로 Discord 채널에 메시지를 보내며, 포트 `8777`에서 읽기 중심 웹 대시보드를 띄웁니다.

## 동작 방식

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/how-it-works-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/how-it-works-light.svg">
    <img src="./assets/readme/how-it-works-light.svg" width="100%" alt="CLI 호출자, cubrid-ci-watch, SQLite WAL outbox, config.json 라우팅, Discord 발송, 웹 대시보드를 연결하는 hermes-notify 구조도">
  </picture>
</p>

CLI 호출자는 알림을 직접 적재하고, `tick` 루프는 15초마다 `cubrid-ci-watch events --after <cursor>`를 읽어 새 알림을 쌓으면서 [`work-tracker`](https://github.com/vimkim/work-tracker)에 PR 메모를 남깁니다. 모든 행은 `UNIQUE(dedupe_key)`와 `fcntl.flock` 잠금(`flush.lock`, `tick.lock`, `serve.lock`)으로 보호되는 `notify.sqlite3`에 저장하며, PR 링크와 실행 URL, `ACT-<N>` 코드는 유지한 채 본문만 1,900자 이내로 줄입니다. 중단된 `claimed` 행이나 타임아웃, 비정상 종료, 잘못된 JSON 응답은 자동 재시도하지 않고 `unknown`으로 보류합니다. 웹 대시보드는 SQLite를 `mode=ro`로 읽고 `POST` 변경 요청은 `0600` 권한의 `web-token`으로 검증하며, `/architecture`(`docs/architecture.archify.md`에서 빌드한 `docs/architecture.html`)와 `/api-docs`(`/openapi.json`)를 함께 제공합니다.

## 빠른 시작

**Python 3.11+**, Discord 전송이 설정된 **`hermes`** CLI가 필요합니다. [`cubrid-ci-watch`](https://github.com/vimkim/cubrid-ci-watch)와 [`work-tracker`](https://github.com/vimkim/work-tracker)는 선택 사항입니다.

```sh
just sync        # install CLIs from uv.lock and restart active units only (or run `just --choose`)
hermes-notify init --default-target discord:#general
hermes-notify enqueue --dedupe-key "ci-passed:1001" --kind ci_passed --title "PR #1001 CI passed" --pr 1001 --flush
```

환경, 라우팅, 토큰, 문서, `systemd` 유닛 상태는 `just doctor`로 점검합니다.

## 사용법과 설정

`$XDG_STATE_HOME/hermes-notify`(기본값 `~/.local/state/hermes-notify`) 대신 다른 경로를 쓰려면 하위 명령 앞에 `--state-dir PATH`를 붙입니다.

### 초기화, 라우팅, 상태 확인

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

### 적재, 발송, 수동 정리, 폴링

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

### Outbox 안전 규칙

| 장치 | 동작 |
| --- | --- |
| 멱등 저장 | `notify.sqlite3`(`notifications`, `meta` 테이블)가 WAL 모드에서 `UNIQUE(dedupe_key)`를 강제합니다. |
| 카드 길이 제한 | `render_card`가 요약을 먼저 줄여 전체 길이를 1,900자 이하로 유지하므로 링크와 `ACT-<N>` 코드가 잘리지 않습니다. |
| 같은 tick 플래키 필터 | 같은 `tick`에서 동일 요청의 `complete`, `deadline`, `head_changed`, `superseded` 이벤트가 함께 오면 `ci_early_failure`를 건너뜁니다. |
| 커서 초기화 | `meta`에 `ci_watch_cursor`가 없으면 첫 `tick`이 최신 이벤트 ID로 건너뛰어 과거 알림 폭주를 막습니다. 처음부터 재생하려면 `init --ci-watch-cursor 0`을 넘깁니다. |
| 중지 시 동작 | `delivery_enabled`가 `false`이면 새 알림은 기본적으로 `pending`에 쌓이며, `drop_when_paused`를 켜면 큐에 넣지 않고 버립니다. |
| Fail-closed `unknown` | 중단된 `claimed`, 타임아웃, 비정상 종료, 잘못된 JSON 응답은 `resolve`로 정리하기 전까지 `unknown` 상태로 남습니다. |

### 백그라운드 데몬과 웹 대시보드 (Linux / systemd)

알림 데몬은 `hermes-notify.service`, 웹 대시보드(`http://192.168.4.2:8777/`)는 `hermes-notify-web.service`로 실행합니다. 부팅 자동 시작을 쓰려면 `loginctl enable-linger $USER`를 켭니다. 조회 경로(`/`, `GET /api/*`)는 인증 없이 열리고, 변경 경로(`POST /api/*`)는 `~/.config/hermes-notify/web-token`(`0600`)을 Bearer 헤더나 서명된 `HttpOnly` 쿠키로 확인합니다.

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

### 환경 변수

| 변수 | 역할 |
| --- | --- |
| `XDG_STATE_HOME` | `hermes-notify/notify.sqlite3`와 `config.json`의 기본 상위 디렉터리. |
| `XDG_CONFIG_HOME` | `systemd/user/hermes-notify.service`와 `hermes-notify/web-token`의 기본 상위 디렉터리. |
| `HERMES_NOTIFY_HERMES` | `hermes` 실행 파일 경로 또는 이름 재정의. |
| `HERMES_NOTIFY_CI_WATCH` | `cubrid-ci-watch` 실행 파일 경로 또는 이름 재정의. |
| `HERMES_NOTIFY_WORK_TRACKER` | `work-tracker` 실행 파일 경로 또는 이름 재정의. |
| `HERMES_NOTIFY_TARGET` | `routes[kind]`와 `default_target`이 모두 없을 때 쓸 기본 Discord 대상. |
| `HERMES_NOTIFY_SERVICE_NAME` | `systemd` 사용자 유닛 파일명 재정의(기본값: `hermes-notify.service`). |
| `HERMES_NOTIFY_WEB_TOKEN_FILE` | `0600` 웹 대시보드 쓰기 인증 토큰 파일 경로 재정의. |

## 개발과 라이선스

테스트, CLI 스모크 검사, 구조 문서 빌드는 `just`로 실행합니다.

```sh
just test    # python unittest discovery across tests/
just check   # run tests plus --help smoke checks for both CLIs
just docs    # rebuild docs/architecture.html from docs/architecture.archify.md
```

README 다이어그램 원본은 `assets/readme/source/how-it-works.json`에 있습니다. 원본이나 핵심 흐름을 바꾼 뒤에는 Archify `finalize architecture`(`--repo-root . --quality showcase`)와 `export-svg.mjs`로 `assets/readme/how-it-works-{light,dark}.svg`를 다시 생성합니다.

이 저장소에는 현재 `LICENSE` 파일이 없습니다.
