"""HTTP server for the `hermes-notify` status and control dashboard."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sys
import threading
from typing import Any, Callable
import urllib.parse

from .ci_watch import tick_ci_watch
from .db import (
    default_state_dir,
    load_config,
    set_route,
    unset_route,
    update_settings,
    utc_now,
)
from .outbox import (
    check_routes,
    dismiss_all_pending,
    dismiss_notification,
    enqueue_notification,
    flush_outbox,
    resolve_notification,
)
from .render import KIND_BADGES
from .web_auth import (
    AUTH_COOKIE_NAME,
    ensure_web_token,
    is_request_authorized,
    load_web_token,
    resolve_web_token_path,
    sign_auth_cookie,
    verify_token,
)
from .web_openapi import build_openapi_spec
from .web_snapshot import (
    control_systemd_unit,
    inspect_systemd_units,
    load_journal_logs,
    load_notifications,
    load_status_snapshot,
    read_gateway_state,
)

_MAX_POST_BYTES = 65536
_SERVICE_ACTION_RE = re.compile(r"^/api/services/([^/]+)/action$")

# Archify explainers start in 'auto' (system) theme. Serve them in light theme by default.
ARCHIFY_THEME_DEFAULT = "let theme = 'auto';"
ARCHIFY_THEME_LIGHT = "let theme = 'light';"


def light_by_default(page: str) -> str:
    """Force an Archify explainer page to initialize in light theme."""
    return page.replace(ARCHIFY_THEME_DEFAULT, ARCHIFY_THEME_LIGHT, 1)


def _default_architecture_path() -> Path:
    cwd_candidate = Path("docs/architecture.html")
    if cwd_candidate.is_file():
        return cwd_candidate.resolve()
    repo_candidate = Path(__file__).resolve().parents[2] / "docs" / "architecture.html"
    if repo_candidate.is_file():
        return repo_candidate
    return cwd_candidate.resolve()


def _load_asset(name: str) -> str:
    return resources.files("hermes_notify.web_assets").joinpath(name).read_text(encoding="utf-8")


def _parse_int_param(query: dict[str, str], name: str, default: int, *, minimum: int = 1, maximum: int = 500) -> int:
    raw = query.get(name)
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"invalid integer for {name!r}: {raw!r}") from exc
    return max(minimum, min(val, maximum))


def _parse_optional_int(query: dict[str, str], name: str) -> int | None:
    raw = query.get(name)
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"invalid integer for {name!r}: {raw!r}") from exc


def create_server(
    host: str = "0.0.0.0",
    port: int = 8777,
    *,
    state_dir: Path | None = None,
    token_path: Path | None = None,
    architecture_path: Path | None = None,
    service_inspector: Callable[..., list[dict[str, Any]]] | None = None,
    service_controller: Callable[[str, str], dict[str, Any]] | None = None,
    gateway_reader: Callable[[], dict[str, Any] | None] | None = None,
    log_reader: Callable[[str, int], dict[str, Any]] | None = None,
    route_checker: Callable[[dict], dict] | None = None,
    tick_runner: Callable[[Path, dict], dict] | None = None,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer for the hermes-notify dashboard."""
    resolved_state = (state_dir or default_state_dir()).expanduser().resolve()
    resolved_token = (token_path or resolve_web_token_path()).expanduser().resolve()
    resolved_arch = (architecture_path or _default_architecture_path()).expanduser().resolve()
    svc_inspect = service_inspector or (lambda: inspect_systemd_units())
    svc_control = service_controller or control_systemd_unit
    gw_read = gateway_reader or read_gateway_state
    journal_read = log_reader or load_journal_logs
    route_chk = route_checker or check_routes
    run_tick = tick_runner or tick_ci_watch

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _split(self) -> tuple[str, dict[str, str]]:
            parsed = urllib.parse.urlsplit(self.path)
            pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            return parsed.path, dict(pairs)

        def _send_bytes(
            self,
            data: bytes,
            content_type: str,
            status: int = HTTPStatus.OK,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for key, val in extra_headers.items():
                    self.send_header(key, val)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _send_json(
            self,
            payload: Any,
            status: int = HTTPStatus.OK,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(body, "application/json; charset=utf-8", status=status, extra_headers=extra_headers)

        def _send_html(self, html: str, status: int = HTTPStatus.OK) -> None:
            self._send_bytes(html.encode("utf-8"), "text/html; charset=utf-8", status=status)

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None or raw_len == "":
                return {}
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValueError("invalid Content-Length header") from exc
            if length < 0 or length > _MAX_POST_BYTES:
                raise ValueError(f"request body exceeds limit ({_MAX_POST_BYTES} bytes)")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("request body must be valid JSON") from exc
            if not isinstance(parsed, dict):
                raise ValueError("request body must be a JSON object")
            return parsed

        def _is_authenticated(self) -> bool:
            return is_request_authorized(self.headers, load_web_token(resolved_token))

        def _require_auth(self) -> bool:
            if load_web_token(resolved_token) is None:
                self._send_json(
                    {"error": "write token not configured"},
                    status=HTTPStatus.SERVICE_UNAVAILABLE,
                )
                return False
            if not self._is_authenticated():
                self._send_json(
                    {"error": "authentication required"},
                    status=HTTPStatus.UNAUTHORIZED,
                )
                return False
            return True

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_GET(self) -> None:  # noqa: N802
            path, query = self._split()

            if path == "/healthz":
                self._send_json({"ok": True})
                return

            if path in ("/", "/index.html"):
                self._send_html(_load_asset("index.html"))
                return

            if path in ("/api-docs", "/api-docs.html"):
                self._send_html(_load_asset("api-docs.html"))
                return

            if path == "/openapi.json":
                host_hdr = self.headers.get("Host", "").strip()
                proto_hdr = (self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip() or "http"
                server_url = f"{proto_hdr}://{host_hdr}" if host_hdr else "/"
                self._send_json(build_openapi_spec(server_url=server_url))
                return

            if path == "/architecture":
                if not resolved_arch.is_file():
                    self._send_json({"error": "architecture.html not built"}, status=HTTPStatus.NOT_FOUND)
                    return
                self._send_html(light_by_default(resolved_arch.read_text(encoding="utf-8")))
                return

            if path == "/api/auth/status":
                expected = load_web_token(resolved_token)
                self._send_json(
                    {
                        "configured": expected is not None,
                        "authenticated": is_request_authorized(self.headers, expected),
                        "token_path": str(resolved_token),
                    }
                )
                return

            if path == "/api/status":
                force_refresh = query.get("refresh") == "1"
                inspector_fn = (
                    (lambda: inspect_systemd_units(force_refresh=force_refresh))
                    if service_inspector is None
                    else svc_inspect
                )
                try:
                    snap = load_status_snapshot(
                        resolved_state,
                        force_refresh=force_refresh,
                        service_inspector=inspector_fn,
                        gateway_reader=gw_read,
                    )
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self._send_json(snap)
                return

            if path == "/api/notifications":
                try:
                    limit = _parse_int_param(query, "limit", 50, minimum=1, maximum=200)
                    offset = _parse_int_param(query, "offset", 0, minimum=0, maximum=100000)
                    pr = _parse_optional_int(query, "pr")
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                data = load_notifications(
                    resolved_state,
                    state=query.get("state") or None,
                    kind=query.get("kind") or None,
                    target=query.get("target") or None,
                    pr=pr,
                    q=query.get("q") or None,
                    limit=limit,
                    offset=offset,
                )
                self._send_json(data)
                return

            if path == "/api/routes":
                try:
                    cfg = load_config(resolved_state)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self._send_json(
                    {
                        "default_target": cfg.get("default_target"),
                        "routes": cfg.get("routes", {}),
                        "known_kinds": sorted(set(KIND_BADGES) | set((cfg.get("routes") or {}).keys())),
                    }
                )
                return

            if path == "/api/services":
                units = (
                    inspect_systemd_units(force_refresh=(query.get("refresh") == "1"))
                    if service_inspector is None
                    else svc_inspect()
                )
                self._send_json({"services": units, "gateway": gw_read()})
                return

            if path == "/api/logs":
                unit = query.get("unit") or "hermes-notify.service"
                try:
                    lines = _parse_int_param(query, "lines", 80, minimum=1, maximum=200)
                    data = journal_read(unit, lines)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                except RuntimeError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self._send_json(data)
                return

            self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            path, _query = self._split()

            if path == "/api/auth/login":
                try:
                    body = self._read_json_body()
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                expected = load_web_token(resolved_token)
                if expected is None:
                    self._send_json({"error": "write token not configured"}, status=HTTPStatus.SERVICE_UNAVAILABLE)
                    return
                token_raw = body.get("token")
                candidate = str(token_raw) if isinstance(token_raw, str) else None
                if not verify_token(candidate, expected):
                    self._send_json({"error": "invalid token"}, status=HTTPStatus.UNAUTHORIZED)
                    return
                sig = sign_auth_cookie(expected)
                cookie = f"{AUTH_COOKIE_NAME}={sig}; HttpOnly; SameSite=Strict; Path=/; Max-Age=2592000"
                self._send_json({"ok": True, "authenticated": True}, extra_headers={"Set-Cookie": cookie})
                return

            if path == "/api/auth/logout":
                cookie = f"{AUTH_COOKIE_NAME}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
                self._send_json({"ok": True, "authenticated": False}, extra_headers={"Set-Cookie": cookie})
                return

            if path == "/api/settings":
                if not self._require_auth():
                    return
                try:
                    body = self._read_json_body()
                    default_target = body.get("default_target")
                    if default_target is not None and not isinstance(default_target, str):
                        raise ValueError("default_target must be a string")
                    kwargs: dict[str, Any] = {"default_target": default_target}
                    for flag in ("delivery_enabled", "drop_when_paused", "enable_ci_watch", "enable_work_tracker"):
                        if flag in body:
                            if not isinstance(body[flag], bool):
                                raise ValueError(f"{flag} must be a boolean")
                            kwargs[flag] = body[flag]
                    cfg = update_settings(resolved_state, **kwargs)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "config": cfg})
                return

            if path == "/api/outbox/flush":
                if not self._require_auth():
                    return
                try:
                    body = self._read_json_body()
                    target = body.get("target")
                    if target is not None and not isinstance(target, str):
                        raise ValueError("target must be a string")
                    force = bool(body.get("force", False))
                    cfg = load_config(resolved_state)
                    res = flush_outbox(
                        resolved_state,
                        cfg,
                        target_override=(target.strip() or None) if isinstance(target, str) else None,
                        force=force,
                    )
                except (ValueError, RuntimeError) as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "flush": res})
                return

            if path == "/api/outbox/tick":
                if not self._require_auth():
                    return
                try:
                    cfg = load_config(resolved_state)
                    res = run_tick(resolved_state, cfg)
                except (ValueError, RuntimeError) as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self._send_json(res)
                return

            if path == "/api/outbox/test":
                if not self._require_auth():
                    return
                try:
                    body = self._read_json_body()
                    kind = str(body.get("kind") or "generic")
                    title = str(body.get("title") or "hermes-notify 테스트 알림")
                    summary = str(body.get("summary") or "대시보드에서 생성한 테스트 알림입니다.")
                    target = str(body.get("target") or "")
                    do_flush = bool(body.get("flush", True))
                    force = bool(body.get("force", False))
                    cfg = load_config(resolved_state)
                    dedupe_key = f"dashboard-test:{utc_now()}:{secrets.token_hex(4)}"
                    enqueued = enqueue_notification(
                        resolved_state,
                        cfg,
                        dedupe_key=dedupe_key,
                        kind=kind,
                        title=title,
                        summary=summary,
                        target=target,
                    )
                    flush_res = (
                        flush_outbox(
                            resolved_state,
                            cfg,
                            target_override=target.strip() or None,
                            force=force,
                        )
                        if do_flush
                        else None
                    )
                except (ValueError, RuntimeError) as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "enqueued": enqueued, "flush": flush_res})
                return

            if path == "/api/outbox/resolve":
                if not self._require_auth():
                    return
                try:
                    body = self._read_json_body()
                    cfg = load_config(resolved_state)
                    notif = resolve_notification(
                        resolved_state,
                        cfg,
                        dedupe_key=str(body.get("dedupe_key") or ""),
                        outcome=str(body.get("outcome") or ""),
                        reason=str(body.get("reason") or ""),
                        reroute=bool(body.get("reroute", False)),
                    )
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "notification": notif})
                return

            if path == "/api/outbox/dismiss":
                if not self._require_auth():
                    return
                try:
                    body = self._read_json_body()
                    load_config(resolved_state)
                    reason = str(body.get("reason") or "")
                    if body.get("all_pending"):
                        count = dismiss_all_pending(resolved_state, reason=reason)
                        self._send_json({"ok": True, "dismissed_count": count})
                    else:
                        notif = dismiss_notification(
                            resolved_state,
                            dedupe_key=str(body.get("dedupe_key") or ""),
                            reason=reason,
                        )
                        self._send_json({"ok": True, "notification": notif})
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                return

            if path == "/api/routes/set":
                if not self._require_auth():
                    return
                try:
                    body = self._read_json_body()
                    cfg = set_route(resolved_state, str(body.get("kind") or ""), str(body.get("target") or ""))
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "default_target": cfg.get("default_target"), "routes": cfg.get("routes", {})})
                return

            if path == "/api/routes/unset":
                if not self._require_auth():
                    return
                try:
                    body = self._read_json_body()
                    cfg, removed = unset_route(resolved_state, str(body.get("kind") or ""))
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                self._send_json(
                    {
                        "ok": True,
                        "removed": removed,
                        "default_target": cfg.get("default_target"),
                        "routes": cfg.get("routes", {}),
                    }
                )
                return

            if path == "/api/routes/check":
                if not self._require_auth():
                    return
                try:
                    cfg = load_config(resolved_state)
                    res = route_chk(cfg)
                except RuntimeError as exc:
                    self._send_json(
                        {"ok": False, "error": str(exc), "available": [], "checked": [], "missing": []}
                    )
                    return
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                self._send_json(res)
                return

            svc_match = _SERVICE_ACTION_RE.match(path)
            if svc_match:
                if not self._require_auth():
                    return
                unit = urllib.parse.unquote(svc_match.group(1))
                try:
                    body = self._read_json_body()
                    action = str(body.get("action") or "")
                    updated = svc_control(unit, action)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                except RuntimeError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self._send_json({"ok": True, "service": updated})
                return

            self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

    class ReusableServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return ReusableServer((host, port), Handler)


def _install_signal_handlers(server: ThreadingHTTPServer) -> None:
    """Install idempotent SIGINT/SIGTERM handlers that never fail on duplicate signals."""
    shutting_down = threading.Event()

    def _on_signal(signum: int, _frame: Any) -> None:
        if shutting_down.is_set():
            return
        shutting_down.set()
        try:
            os.write(2, f"hermes-notify-web: received signal {signum}, shutting down\n".encode("utf-8"))
        except OSError:
            pass
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser for `hermes-notify-web`."""
    parser = argparse.ArgumentParser(
        prog="hermes-notify-web",
        description="Status and control web dashboard for hermes-notify.",
    )
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8777, help="Bind port (default: 8777)")
    parser.add_argument("--state-dir", type=Path, default=None, help="Override state directory")
    parser.add_argument("--token-file", type=Path, default=None, help="Override write-auth token file path")
    parser.add_argument("--architecture-path", type=Path, default=None, help="Override docs/architecture.html path")
    parser.add_argument("--init-token", action="store_true", help="Ensure write token file exists and exit")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `hermes-notify-web`."""
    args = build_parser().parse_args(argv)
    token_path = (args.token_file or resolve_web_token_path()).expanduser().resolve()
    _, created = ensure_web_token(token_path)
    if args.init_token:
        status_label = "created" if created else "exists"
        print(f"hermes-notify-web: write token {status_label} at {token_path}")
        return 0

    try:
        server = create_server(
            host=args.host,
            port=args.port,
            state_dir=args.state_dir,
            token_path=token_path,
            architecture_path=args.architecture_path,
        )
    except OSError as exc:
        print(f"hermes-notify-web: failed to bind {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 1

    _install_signal_handlers(server)
    print(f"hermes-notify-web listening on http://{args.host}:{args.port}/", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
