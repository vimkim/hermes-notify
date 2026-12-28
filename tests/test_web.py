"""Unit and HTTP contract tests for hermes-notify-web dashboard."""

from __future__ import annotations

import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

PKG_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PKG_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))

from hermes_notify.db import init_state  # noqa: E402
from hermes_notify.outbox import enqueue_notification  # noqa: E402
from hermes_notify.web_auth import AUTH_COOKIE_NAME, ensure_web_token  # noqa: E402
from hermes_notify.web_server import ARCHIFY_THEME_DEFAULT, create_server  # noqa: E402


def _fake_services() -> list[dict]:
    return [
        {
            "unit": "hermes-notify.service",
            "group": "core",
            "label": "hermes-notify",
            "description": "Outbox poller",
            "kind": "service",
            "self_protected": False,
            "load_state": "loaded",
            "active_state": "active",
            "sub_state": "running",
            "unit_file_state": "enabled",
            "main_pid": 1234,
            "active_since": "",
            "next_elapse": "",
            "last_trigger": "",
        },
        {
            "unit": "hermes-gateway.service",
            "group": "core",
            "label": "hermes-gateway",
            "description": "Discord gateway",
            "kind": "service",
            "self_protected": False,
            "load_state": "loaded",
            "active_state": "inactive",
            "sub_state": "dead",
            "unit_file_state": "enabled",
            "main_pid": None,
            "active_since": "",
            "next_elapse": "",
            "last_trigger": "",
        },
        {
            "unit": "hermes-notify-web.service",
            "group": "core",
            "label": "hermes-notify-web",
            "description": "Web dashboard",
            "kind": "service",
            "self_protected": True,
            "load_state": "loaded",
            "active_state": "active",
            "sub_state": "running",
            "unit_file_state": "enabled",
            "main_pid": 2345,
            "active_since": "",
            "next_elapse": "",
            "last_trigger": "",
        },
    ]


class HermesNotifyWebTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="hermes-notify-web-test-")
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.token_path = self.root / "config" / "web-token"
        self.token, _ = ensure_web_token(self.token_path)

        cfg = init_state(
            self.state_dir,
            default_target="discord:#general",
            routes={"ci_failed": "discord:#ci-fail"},
            delivery_enabled=False,
            ci_watch_cursor=42,
        )
        enqueue_notification(
            self.state_dir,
            cfg,
            dedupe_key="ci-failed:101",
            kind="ci_failed",
            title="PR #101 CI 실패",
            summary="sql suite failed",
            pr_number=101,
            ticket="CBRD-10001",
        )

        self.control_calls: list[tuple[str, str]] = []

        def fake_control(unit: str, action: str) -> dict:
            if unit == "hermes-notify-web.service" and action == "stop":
                raise ValueError("cannot stop dashboard service from itself")
            if unit not in ("hermes-notify.service", "hermes-gateway.service", "hermes-notify-web.service"):
                raise ValueError(f"unit is not in allowlist: {unit}")
            self.control_calls.append((unit, action))
            return {"unit": unit, "active_state": "active" if action != "stop" else "inactive"}

        def fake_logs(unit: str, lines: int) -> dict:
            if unit not in ("hermes-notify.service", "hermes-gateway.service", "hermes-notify-web.service"):
                raise ValueError(f"unit is not in allowlist: {unit}")
            return {"unit": unit, "lines": lines, "text": f"log line for {unit}", "unavailable": False}

        def fake_route_check(current_cfg: dict) -> dict:
            return {
                "ok": True,
                "available": [{"label": "#general", "id": "1", "channel_name": "general", "type": "channel"}],
                "checked": [{"route": "default_target", "target": current_cfg["default_target"], "ok": True}],
                "missing": [],
            }

        def fake_tick(sdir: Path, current_cfg: dict) -> dict:
            return {"ok": True, "processed_events": 0, "cursor": 42, "flush": {"paused": True, "sent_count": 0}}

        self.server = create_server(
            host="127.0.0.1",
            port=0,
            state_dir=self.state_dir,
            token_path=self.token_path,
            architecture_path=PKG_ROOT / "docs" / "architecture.html",
            service_inspector=_fake_services,
            service_controller=fake_control,
            gateway_reader=lambda: {"gateway_state": "stopped", "code_version": "0.23.3", "discord": {"state": "disconnected"}},
            log_reader=fake_logs,
            route_checker=fake_route_check,
            tick_runner=fake_tick,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            req_headers = dict(headers or {})
            payload = None
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                req_headers["Content-Type"] = "application/json"
                req_headers["Content-Length"] = str(len(payload))
            conn.request(method, path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, raw
        finally:
            conn.close()

    def test_01_read_endpoints_and_docs_contracts(self) -> None:
        status, _, raw = self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), {"ok": True})

        status, _, raw = self.request("GET", "/")
        self.assertEqual(status, 200)
        html = raw.decode("utf-8")
        self.assertIn("hermes-notify", html)
        self.assertIn("/architecture", html)
        self.assertIn("/api-docs", html)

        status, _, raw = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        snap = json.loads(raw)
        self.assertEqual(snap["overall"], "paused")
        self.assertFalse(snap["config"]["delivery_enabled"])
        self.assertEqual(snap["counts"]["pending"], 1)
        self.assertEqual(snap["ci_watch_cursor"], 42)

        status, _, raw = self.request("GET", "/api/notifications?state=pending&pr=101")
        self.assertEqual(status, 200)
        notifs = json.loads(raw)
        self.assertEqual(notifs["total"], 1)
        self.assertEqual(notifs["items"][0]["dedupe_key"], "ci-failed:101")

        status, _, raw = self.request("GET", "/api/routes")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["routes"]["ci_failed"], "discord:#ci-fail")

        status, _, raw = self.request("GET", "/api/services")
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(raw)["services"]), 3)

        status, _, raw = self.request("GET", "/api/logs?unit=hermes-notify.service&lines=20")
        self.assertEqual(status, 200)
        self.assertIn("hermes-notify.service", json.loads(raw)["text"])

        status, _, _ = self.request("GET", "/api/logs?unit=ssh.service")
        self.assertEqual(status, 400)

        # Archify light theme contract
        arch_src = (PKG_ROOT / "docs" / "architecture.html").read_text(encoding="utf-8")
        self.assertIn(ARCHIFY_THEME_DEFAULT, arch_src)
        status, _, raw = self.request("GET", "/architecture")
        self.assertEqual(status, 200)
        served_arch = raw.decode("utf-8")
        self.assertIn("let theme = 'light';", served_arch)
        self.assertNotIn(ARCHIFY_THEME_DEFAULT, served_arch)

        # OpenAPI & Scalar docs contract
        status, _, raw = self.request("GET", "/api-docs")
        self.assertEqual(status, 200)
        self.assertIn("@scalar/api-reference", raw.decode("utf-8"))

        status, _, raw = self.request("GET", "/openapi.json", headers={"Host": "192.168.4.2:8777"})
        self.assertEqual(status, 200)
        spec = json.loads(raw)
        self.assertEqual(spec["openapi"], "3.1.0")
        self.assertEqual(spec["servers"][0]["url"], "http://192.168.4.2:8777")
        expected_paths = {
            "/healthz",
            "/api/status",
            "/api/notifications",
            "/api/routes",
            "/api/services",
            "/api/logs",
            "/api/auth/status",
            "/api/auth/login",
            "/api/auth/logout",
            "/api/settings",
            "/api/outbox/flush",
            "/api/outbox/tick",
            "/api/outbox/test",
            "/api/outbox/resolve",
            "/api/outbox/dismiss",
            "/api/routes/set",
            "/api/routes/unset",
            "/api/routes/check",
            "/api/services/{unit}/action",
        }
        self.assertTrue(expected_paths.issubset(set(spec["paths"].keys())))

    def test_02_auth_flow_and_write_endpoints(self) -> None:
        # Unauthenticated writes must fail with 401
        for path, body in (
            ("/api/settings", {"delivery_enabled": True}),
            ("/api/outbox/flush", {}),
            ("/api/outbox/tick", {}),
            ("/api/outbox/test", {"title": "t"}),
            ("/api/outbox/dismiss", {"all_pending": True, "reason": "test"}),
            ("/api/routes/set", {"kind": "generic", "target": "discord:#ops"}),
            ("/api/routes/unset", {"kind": "generic"}),
            ("/api/routes/check", {}),
            ("/api/services/hermes-notify.service/action", {"action": "restart"}),
        ):
            status, _, _ = self.request("POST", path, body=body)
            self.assertEqual(status, 401, f"expected 401 for {path}")

        # Wrong token rejected
        status, _, _ = self.request("POST", "/api/auth/login", body={"token": "wrong"})
        self.assertEqual(status, 401)

        # Valid login returns HttpOnly cookie
        status, hdrs, raw = self.request("POST", "/api/auth/login", body={"token": self.token})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["authenticated"])
        set_cookie = hdrs.get("set-cookie", "")
        self.assertIn(f"{AUTH_COOKIE_NAME}=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        cookie_pair = set_cookie.split(";", 1)[0]

        status, _, raw = self.request("GET", "/api/auth/status", headers={"Cookie": cookie_pair})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["authenticated"])

        # Settings update with cookie
        status, _, raw = self.request(
            "POST",
            "/api/settings",
            body={"default_target": "discord:#ops", "delivery_enabled": True},
            headers={"Cookie": cookie_pair},
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["config"]["delivery_enabled"])
        self.assertEqual(json.loads(raw)["config"]["default_target"], "discord:#ops")

        # Routes set/unset/check with Bearer auth
        bearer = {"Authorization": f"Bearer {self.token}"}
        status, _, raw = self.request(
            "POST",
            "/api/routes/set",
            body={"kind": "daily_digest", "target": "discord:#general"},
            headers=bearer,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["routes"]["daily_digest"], "discord:#general")

        status, _, raw = self.request("POST", "/api/routes/check", body={}, headers=bearer)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["ok"])

        status, _, raw = self.request(
            "POST",
            "/api/routes/unset",
            body={"kind": "daily_digest"},
            headers=bearer,
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["removed"])

        # Pause again and enqueue test notification without flushing
        self.request("POST", "/api/settings", body={"delivery_enabled": False}, headers=bearer)
        status, _, raw = self.request(
            "POST",
            "/api/outbox/test",
            body={"kind": "generic", "title": "Smoke test", "flush": True},
            headers=bearer,
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["flush"]["paused"])

        # Tick and dismiss all pending
        status, _, raw = self.request("POST", "/api/outbox/tick", body={}, headers=bearer)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["ok"])

        status, _, raw = self.request(
            "POST",
            "/api/outbox/dismiss",
            body={"all_pending": True, "reason": "cleanup"},
            headers=bearer,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["dismissed_count"], 2)

        # Enable drop_when_paused while delivery is disabled and verify no new pending rows accumulate
        status, _, raw = self.request(
            "POST",
            "/api/settings",
            body={"delivery_enabled": False, "drop_when_paused": True},
            headers=bearer,
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["config"]["drop_when_paused"])

        status, _, raw = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        snap_drop = json.loads(raw)
        self.assertTrue(snap_drop["config"]["drop_when_paused"])
        self.assertIn("pending으로 쌓지 않고 버립니다", " ".join(snap_drop["issues"]))
        pending_before = snap_drop["counts"]["pending"]

        status, _, raw = self.request(
            "POST",
            "/api/outbox/test",
            body={"kind": "generic", "title": "Drop test", "flush": True},
            headers=bearer,
        )
        self.assertEqual(status, 200)
        test_res = json.loads(raw)
        self.assertTrue(test_res["enqueued"]["dropped"])
        self.assertFalse(test_res["enqueued"]["created"])

        _, _, raw = self.request("GET", "/api/status")
        self.assertEqual(json.loads(raw)["counts"]["pending"], pending_before)

        # Service controls: allowed & self-stop refusal
        status, _, _ = self.request(
            "POST",
            "/api/services/hermes-notify.service/action",
            body={"action": "restart"},
            headers=bearer,
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.control_calls[-1], ("hermes-notify.service", "restart"))

        status, _, _ = self.request(
            "POST",
            "/api/services/hermes-notify-web.service/action",
            body={"action": "stop"},
            headers=bearer,
        )
        self.assertEqual(status, 400)

        # Logout clears authentication
        status, hdrs, _ = self.request("POST", "/api/auth/logout", body={})
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", hdrs.get("set-cookie", ""))
