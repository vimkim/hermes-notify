# hermes-notify 아키텍처와 웹 대시보드는 어떻게 동작하나 {#hermes-notify-web}

`http://192.168.4.2:8777/`(Tailscale `https://dev2.baboon-rudd.ts.net:8777/`)는 공유 Discord Outbox(`notify.sqlite3`) 현황과 `kind`별 채널 라우팅, 상류 프로듀서 서비스 상태를 조회하고 제어하는 웹 화면이다.

- 조회 요청(`GET`)은 SQLite WAL(`notify.sqlite3`)을 `mode=ro`로 열어 백그라운드 발송 데몬(`hermes-notify.service`)과 잠금을 다투지 않는다.[](source:snapshot)
- 쓰기·제어 요청(`POST`)은 개인 토큰(`web-token`, `0600`) 인증을 거친 뒤 설정 변경, Outbox 조작(`flush`, `tick`, `resolve`, `dismiss`, 테스트 발송), 라우팅 편집, 허용된 `systemd` 유닛 제어를 수행한다.[](source:server)
- `config.json`의 `delivery_enabled`가 `false`이면 `hermes-notify`가 큐에서 행을 꺼내지 않고 `pending` 상태로 보관한다.[](source:outbox)

@answer scope="dev2 · 192.168.4.2:8777 · Tailscale :8777 · SQLite WAL Outbox · systemd --user"
@meta locale=ko
@source server title="src/hermes_notify/web_server.py" url=https://github.com/vimkim/hermes-notify/blob/main/src/hermes_notify/web_server.py
@source snapshot title="src/hermes_notify/web_snapshot.py" url=https://github.com/vimkim/hermes-notify/blob/main/src/hermes_notify/web_snapshot.py
@source auth title="src/hermes_notify/web_auth.py" url=https://github.com/vimkim/hermes-notify/blob/main/src/hermes_notify/web_auth.py
@source outbox title="src/hermes_notify/outbox.py" url=https://github.com/vimkim/hermes-notify/blob/main/src/hermes_notify/outbox.py
@source ciwatch title="src/hermes_notify/ci_watch.py" url=https://github.com/vimkim/hermes-notify/blob/main/src/hermes_notify/ci_watch.py
@source unit title="assets/systemd/hermes-notify-web.service.in" url=https://github.com/vimkim/hermes-notify/blob/main/assets/systemd/hermes-notify-web.service.in

## 구성 요소는 어떻게 연결되나? {#components}

@architecture id=notify-map title="hermes-notify Outbox 및 웹 대시보드 구성"
| producers | 상류 프로듀서 · CLI | external |
| ciwatch | cubrid-ci-watch | external |
| daemon | hermes-notify :15s | backend |
| db | notify.sqlite3 (WAL) | database |
| cfg | config.json | database |
| gateway | hermes-gateway | external |
| web | hermes-notify-web :8777 | backend |
| token | web-token (0600) | security |
| browser | 브라우저 · API 클라이언트 | frontend |
| producers > db | enqueue (dedupe_key) | |
| ciwatch > daemon | 15초마다 이벤트 폴링 | |
| daemon > db | claimed · sent · unknown | |
| daemon > cfg | delivery_enabled · routes | dashed |
| daemon > gateway | hermes send --to discord | emphasis |
| browser > web | GET / · /api/* | |
| browser > web | POST 제어 API | security |
| web > token | Bearer · 쿠키 검증 | security |
| web > db | mode=ro 조회 · resolve/dismiss | |
| web > cfg | 설정 · 라우트 갱신 | |

@steps id=notify-steps
| s1 | 상류 프로듀서 · CLI | `cubrid-pr-flow`, `herdr-commander-auto`, `cubrid-review-flow`, `workflow-watchdog`가 `dedupe_key`와 `kind`를 지정해 `enqueue`한다. | notify-map | producers |
| s2 | hermes-notify :15s | `ci_watch.py`가 `cubrid-ci-watch events`를 소비해 알림을 적재하고 `work-tracker`에 CI 결과를 메모한다. | notify-map | daemon |
| s3 | notify.sqlite3 (WAL) | `UNIQUE(dedupe_key)`로 중복 적재를 막고, 실패·타임아웃·중단 건은 자동 재시도 없이 `unknown`으로 보류한다. | notify-map | db |
| s4 | hermes-gateway | Discord 봇 연결을 유지하며 `hermes send` 호출을 실제 채널로 전달한다. | notify-map | gateway |
| s5 | hermes-notify-web :8777 | 표준 라이브러리 `ThreadingHTTPServer`로 UI와 OpenAPI 3.1 JSON을 제공한다. | notify-map | web |
| s6 | web-token (0600) | `~/.config/hermes-notify/web-token`으로 `Bearer` 헤더와 `HttpOnly` 서명 쿠키를 검증한다. | notify-map | token |

## 웹 제어와 일시 중지는 어떻게 동작하나? {#control-flow}

@sequence id=control-seq title="웹 제어 인증과 Outbox 일시 중지 흐름"
| actor browser | 브라우저 | frontend |
| actor web | hermes-notify-web :8777 | backend |
| actor cfg | config.json | database |
| actor db | notify.sqlite3 (WAL) | database |
| actor daemon | hermes-notify (15s) | backend |
| browser | web | POST /api/auth/login (web-token) |
| web | browser | 200 + HttpOnly 쿠키 | return |
| browser | web | POST /api/settings (delivery_enabled=false) |
| web | cfg | atomic_write config.json |
| web | browser | 200 OK | return |
| daemon | cfg | config.json 읽기 |
| daemon | db | delivery_enabled=false -> flush 건너뜀 (pending 유지) | emphasis |

| 경로 | 메서드 | 설명 |
| --- | --- | --- |
| `/` | `GET` | **개요 · Outbox**, **라우팅 · 설정**, **서비스 · 프로듀서**, **로그** 4탭 화면 |
| `/healthz` | `GET` | `{"ok": true}` 반환 |
| `/api/status` | `GET` | 설정, Outbox 카운트, 게이트웨이, 허용 목록 유닛 상태 스냅샷 |
| `/api/notifications` | `GET` | 상태·kind·대상·PR·키워드 필터 기반 Outbox 이력 조회 |
| `/api/routes` | `GET` | `default_target`, `routes`, 알려진 `kind` 목록 조회 |
| `/api/services` · `/api/logs` | `GET` | 허용된 `systemd` 유닛 상태 및 `journalctl` 로그 조회 |
| `/api/auth/status` · `login` · `logout` | `GET` · `POST` | 쓰기 인증 상태 조회 및 쿠키 발급·해제 |
| `/api/settings` | `POST` | `delivery_enabled`, `enable_ci_watch`, `enable_work_tracker`, `default_target` 변경 |
| `/api/outbox/flush` · `tick` · `test` · `resolve` · `dismiss` | `POST` | 토큰 인증 후 Outbox 즉시 처리, 테스트 적재, `unknown`/`pending` 정리 |
| `/api/routes/set` · `unset` · `check` | `POST` | `kind` 라우팅 추가·삭제 및 `hermes send --list discord` 검증 |
| `/api/services/{unit}/action` | `POST` | 허용된 유닛 `start`, `stop`, `restart`, 타이머 `trigger` 실행 (`hermes-notify-web.service` `stop` 거부) |
| `/openapi.json` · `/api-docs` · `/architecture` | `GET` | OpenAPI 3.1.0 명세, Scalar UI, 구조 설명 |

## 어떻게 운영하나? {#operate}

| 명령 | 하는 일 |
| --- | --- |
| `just setup` | `hermes-notify.service`, `hermes-notify-web.service`를 등록하고 `~/.config/hermes-notify/web-token`(`0600`)을 생성한다 |
| `just init-token` | 쓰기 인증 토큰 파일만 생성·확인한다 |
| `just doctor` | CLI, 상태 디렉터리, 라우트(발송 활성 시), 토큰, `docs/architecture.html`, 유닛을 점검한다 |
| `just up` / `just down` | Outbox 폴러(`hermes-notify.service`) 시작·중지 |
| `just web-up` / `just web-down` | 웹 대시보드(`hermes-notify-web.service`) 시작·부팅 자동 실행 등록 또는 중지 |
| `just sync` | 잠금 파일 기준으로 패키지를 설치하고 실행 중인 유닛만 재시작한다 |
| `just docs` | `docs/architecture.html`을 다시 생성한다 |

## 화면은 어떤 규칙으로 만들었나? {#design}

| 대상 | 규칙 |
| --- | --- |
| 테마 | 기본은 라이트 모드이며 다크 모드 버튼 선택만 `localStorage`에 저장한다 |
| 구성 | 카드 격자 대신 1px 경계선 요약 줄과 표로 구성한다 |
| 문구 | 이모지와 장식 문구를 쓰지 않고 상태와 수치만 적는다 |
| 색 | 바탕 `#fbfbf9`, 강조색 `#0f766e` 하나만 쓰고 상태 표시에만 의미 색을 쓴다 |
