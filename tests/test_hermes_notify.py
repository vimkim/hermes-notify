"""Isolated unit and behavior tests for hermes-notify."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

PKG_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PKG_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))

from hermes_notify.render import render_card  # noqa: E402
from hermes_notify.service import ensure_owned, render_unit, resolve_runtime  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40


def make_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


class HermesNotifyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="hermes-notify-test-")
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.bin_dir = self.root / "fakes"
        self.bin_dir.mkdir()

        self.hermes_log = self.root / "hermes-calls.jsonl"
        self.hermes_mode_file = self.root / "hermes-mode.txt"
        self.hermes_list_file = self.root / "hermes-list.txt"
        self.ci_watch_log = self.root / "ci-watch-calls.jsonl"
        self.ci_watch_events_file = self.root / "ci-watch-events.jsonl"
        self.ci_watch_requests_file = self.root / "ci-watch-requests.json"
        self.tracker_items_file = self.root / "tracker-items.json"
        self.tracker_log = self.root / "tracker-calls.jsonl"

        self.hermes_mode_file.write_text("ok", encoding="utf-8")
        self.hermes_list_file.write_text(
            "discord:\n"
            "  discord:general  [1000000000000000001]\n"
            "  discord:ci-pass  [1000000000000000002]\n"
            "  discord:ci-fail  [1000000000000000003]\n"
            "  discord:example-hermes-server / #general / topic 123  [123:123]\n",
            encoding="utf-8",
        )
        self.ci_watch_requests_file.write_text("{}", encoding="utf-8")
        self.tracker_items_file.write_text("[]", encoding="utf-8")

        self.fake_hermes = make_executable(
            self.bin_dir / "fake-hermes",
            f"""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
if args[:2] == ["send", "--list"]:
    print(pathlib.Path({str(self.hermes_list_file)!r}).read_text(encoding="utf-8"))
    sys.exit(0)
msg_file = None
target = None
for i, a in enumerate(args):
    if a == "--file" and i + 1 < len(args):
        msg_file = args[i + 1]
    if a == "--to" and i + 1 < len(args):
        target = args[i + 1]
body = pathlib.Path(msg_file).read_text(encoding="utf-8") if msg_file else ""
with open({str(self.hermes_log)!r}, "a", encoding="utf-8") as log:
    log.write(json.dumps({{"args": args, "target": target, "body": body}}, ensure_ascii=False) + "\\n")
mode = pathlib.Path({str(self.hermes_mode_file)!r}).read_text().strip()
if mode == "ok":
    print(json.dumps({{"success": True, "target": target}}))
    sys.exit(0)
if mode == "bad_json":
    print("NOT_JSON")
    sys.exit(0)
print("backend failure", file=sys.stderr)
sys.exit(1)
""",
        )

        self.fake_ci_watch = make_executable(
            self.bin_dir / "fake-ci-watch",
            f"""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
with open({str(self.ci_watch_log)!r}, "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
if args and args[0] == "events":
    after = 0
    if "--after" in args:
        after = int(args[args.index("--after") + 1])
    ev_file = pathlib.Path({str(self.ci_watch_events_file)!r})
    if ev_file.exists():
        for line in ev_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            ev = json.loads(line)
            if ev["id"] > after:
                print(json.dumps(ev, ensure_ascii=False))
    sys.exit(0)
if args and args[0] == "show" and len(args) >= 2:
    req_file = pathlib.Path({str(self.ci_watch_requests_file)!r})
    reqs = json.loads(req_file.read_text(encoding="utf-8")) if req_file.exists() else {{}}
    row = reqs.get(str(args[1]))
    if row is not None:
        print(json.dumps({{"schema_version": 1, "request": row, "events": []}}, ensure_ascii=False))
        sys.exit(0)
print(json.dumps({{"ok": True}}))
sys.exit(0)
""",
        )

        self.fake_tracker = make_executable(
            self.bin_dir / "work-tracker",
            f"""#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with open({str(self.tracker_log)!r}, "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "search":
    print(pathlib.Path({str(self.tracker_items_file)!r}).read_text(encoding="utf-8"))
elif args[0] == "show":
    print(json.dumps({{"description": ""}}))
elif args[0] == "history":
    print(json.dumps([{{"note": "Pending review for PR #1001"}}] if args[1] == "12" else []))
elif args[0] == "note":
    sys.exit(1 if args[1] == os.getenv("FAKE_TRACKER_NOTE_FAILURE") else 0)
else:
    sys.exit(1)
""",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_cli(
        self,
        *args: str,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PATH"] = f"{self.bin_dir}{os.pathsep}{env.get('PATH', os.defpath)}"
        env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else str(SRC_DIR)
        env["HERMES_NOTIFY_HERMES"] = str(self.fake_hermes)
        env["HERMES_NOTIFY_CI_WATCH"] = str(self.fake_ci_watch)
        env["HERMES_NOTIFY_WORK_TRACKER"] = str(self.fake_tracker)
        env.pop("HERMES_NOTIFY_TARGET", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-m", "hermes_notify", "--state-dir", str(self.state_dir), *args],
            capture_output=True,
            text=True,
            env=env,
        )

    def read_jsonl(self, path: Path) -> list[dict]:
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _append_watch_event(self, ev_id: int, req_id: int, kind: str, payload: dict) -> None:
        with open(self.ci_watch_events_file, "a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "schema_version": 1,
                        "id": ev_id,
                        "request_id": req_id,
                        "key": f"{kind}:{ev_id}",
                        "kind": kind,
                        "occurred_at": "2026-11-25T09:00:00Z",
                        "payload": payload,
                    }
                )
                + "\n"
            )

    def _set_watch_request(self, req_id: int, data: dict) -> None:
        reqs = json.loads(self.ci_watch_requests_file.read_text(encoding="utf-8"))
        reqs[str(req_id)] = data
        self.ci_watch_requests_file.write_text(json.dumps(reqs), encoding="utf-8")

    def test_01_init_idempotent_routes_and_cursor(self) -> None:
        r1 = self.run_cli(
            "init",
            "--default-target", "discord:#general",
            "--route", "ci_passed=discord:#ci-pass",
            "--route", "ci_failed=discord:#ci-fail",
            "--ci-watch-cursor", "42",
            "--json",
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        cfg1 = json.loads(r1.stdout)["config"]
        self.assertEqual(cfg1["default_target"], "discord:#general")
        self.assertEqual(cfg1["routes"], {"ci_passed": "discord:#ci-pass", "ci_failed": "discord:#ci-fail"})

        r2 = self.run_cli("init", "--repo", "CUBRID/cubrid", "--json")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        cfg2 = json.loads(r2.stdout)["config"]
        self.assertEqual(cfg2["routes"], {"ci_passed": "discord:#ci-pass", "ci_failed": "discord:#ci-fail"})

        status = json.loads(self.run_cli("status", "--json").stdout)
        self.assertEqual(status["ci_watch_cursor"], 42)

    def test_02_route_set_unset_and_check(self) -> None:
        self.run_cli("init", "--default-target", "discord:#general")
        r_set = self.run_cli("route", "set", "ci_passed", "discord:#ci-pass", "--json")
        self.assertEqual(r_set.returncode, 0, r_set.stderr)
        self.assertEqual(json.loads(r_set.stdout)["routes"], {"ci_passed": "discord:#ci-pass"})

        r_chk_ok = self.run_cli("route", "check", "--json")
        self.assertEqual(r_chk_ok.returncode, 0, r_chk_ok.stderr)
        self.assertTrue(json.loads(r_chk_ok.stdout)["ok"])

        self.run_cli("route", "set", "ci_failed", "discord:#missing-chan", "--json")
        r_chk_missing = self.run_cli("route", "check", "--json")
        self.assertEqual(r_chk_missing.returncode, 1)
        chk_data = json.loads(r_chk_missing.stdout)
        self.assertFalse(chk_data["ok"])
        self.assertEqual([m["route"] for m in chk_data["missing"]], ["ci_failed"])

        r_unset = self.run_cli("route", "unset", "ci_failed", "--json")
        self.assertEqual(r_unset.returncode, 0, r_unset.stderr)
        self.assertTrue(json.loads(r_unset.stdout)["removed"])

    def test_03_enqueue_routing_dedupe_and_long_summary_truncation(self) -> None:
        self.run_cli(
            "init",
            "--default-target", "discord:#general",
            "--route", "ci_passed=discord:#ci-pass",
            "--route", "ask_open_pr=discord:#general",
        )
        r1 = self.run_cli(
            "enqueue",
            "--dedupe-key", "k-pass",
            "--kind", "ci_passed",
            "--title", "PR #1001 CI 통과",
            "--pr", "1001",
            "--head", SHA_A,
            "--run-url", "https://github.com/CUBRID/cubrid/actions/runs/1",
            "--flush",
            "--json",
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertTrue(json.loads(r1.stdout)["created"])

        # Duplicate dedupe-key does not re-send
        r_dup = self.run_cli(
            "enqueue",
            "--dedupe-key", "k-pass",
            "--kind", "ci_passed",
            "--title", "PR #1001 CI 통과",
            "--flush",
            "--json",
        )
        self.assertFalse(json.loads(r_dup.stdout)["created"])

        # Open-ended non-PR kind routes to default_target and preserves ACT code/links under truncation
        r_long = self.run_cli(
            "enqueue",
            "--dedupe-key", "k-long",
            "--kind", "daily.briefing",
            "--title", "긴 요약 테스트",
            "--summary", "가" * 3500,
            "--pr", "1001",
            "--head", SHA_A,
            "--action-code", "ACT-7",
            "--report-url", "https://reports.example.test/report.md",
            "--question", "진행할까요?",
            "--flush",
            "--json",
        )
        self.assertEqual(r_long.returncode, 0, r_long.stderr)
        calls = self.read_jsonl(self.hermes_log)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["target"], "discord:#ci-pass")
        self.assertIn("[CI 통과]", calls[0]["body"])
        self.assertEqual(calls[1]["target"], "discord:#general")
        self.assertLessEqual(len(calls[1]["body"]), 1900)
        self.assertIn("`ACT-7`", calls[1]["body"])
        self.assertIn("https://reports.example.test/report.md", calls[1]["body"])

    def test_03b_code_review_fail_and_pr_opened_badges_and_routing(self) -> None:
        self.hermes_list_file.write_text(
            "discord:\n"
            "  discord:general  [1000000000000000001]\n"
            "  discord:code-review-fail  [1000000000000000004]\n",
            encoding="utf-8",
        )
        self.run_cli(
            "init",
            "--default-target", "discord:#general",
            "--route", "code_review_fail=discord:#code-review-fail",
        )
        r_fail = self.run_cli(
            "enqueue",
            "--dedupe-key", "cr-fail-1",
            "--kind", "code_review_fail",
            "--title", "PR #8504 자체 코드 리뷰 중단",
            "--summary", "Blocking 결함 미해결",
            "--pr", "8504",
            "--head", SHA_A,
            "--report-url", "https://github.com/vimkim/my-cubrid-docs/blob/main/cbrd-1/r.md",
            "--flush",
            "--json",
        )
        self.assertEqual(r_fail.returncode, 0, r_fail.stderr)
        r_minor = self.run_cli(
            "enqueue",
            "--dedupe-key", "cr-minor-1",
            "--kind", "review_passed_with_minors",
            "--title", "PR #8504 사소 이슈 정리",
            "--pr", "8504",
            "--head", SHA_A,
            "--flush",
            "--json",
        )
        self.assertEqual(r_minor.returncode, 0, r_minor.stderr)
        r_open = self.run_cli(
            "enqueue",
            "--dedupe-key", "pr-open-1",
            "--kind", "pr_opened",
            "--title", "PR #8504 자동 Open 완료",
            "--pr", "8504",
            "--head", SHA_A,
            "--flush",
            "--json",
        )
        self.assertEqual(r_open.returncode, 0, r_open.stderr)
        r_tc_warn = self.run_cli(
            "enqueue",
            "--dedupe-key", "tc-warn-1",
            "--kind", "tc_review_warning",
            "--title", "PR #8504 TC PR 리뷰어 사전 확인 필요",
            "--summary", "TC PR에 리뷰어를 지정하세요.",
            "--pr", "8504",
            "--head", SHA_A,
            "--flush",
            "--json",
        )
        self.assertEqual(r_tc_warn.returncode, 0, r_tc_warn.stderr)
        r_decision = self.run_cli(
            "enqueue",
            "--dedupe-key", "cr-dec-1",
            "--kind", "review_needs_decision",
            "--title", "PR #8504 설계·스펙 결정 필요",
            "--summary", "트레이드오프 합의가 필요합니다.",
            "--pr", "8504",
            "--head", SHA_A,
            "--flush",
            "--json",
        )
        self.assertEqual(r_decision.returncode, 0, r_decision.stderr)
        r_pp_warn = self.run_cli(
            "enqueue",
            "--dedupe-key", "cr-pp-1",
            "--kind", "review_pingpong_warning",
            "--title", "PR #8504 코드 리뷰 4회차 반복 중",
            "--summary", "설계 논의가 필요한지 확인하세요.",
            "--pr", "8504",
            "--head", SHA_A,
            "--flush",
            "--json",
        )
        self.assertEqual(r_pp_warn.returncode, 0, r_pp_warn.stderr)

        calls = self.read_jsonl(self.hermes_log)
        self.assertEqual(len(calls), 6)
        self.assertEqual(calls[0]["target"], "discord:#code-review-fail")
        self.assertIn("[코드 리뷰 중단]", calls[0]["body"])
        self.assertEqual(calls[1]["target"], "discord:#general")
        self.assertIn("[코드 리뷰 통과 · 사소 이슈 정리]", calls[1]["body"])
        self.assertEqual(calls[2]["target"], "discord:#general")
        self.assertIn("[PR 자동 Open]", calls[2]["body"])
        self.assertEqual(calls[3]["target"], "discord:#general")
        self.assertIn("[TC 리뷰 사전 안내]", calls[3]["body"])
        self.assertEqual(calls[4]["target"], "discord:#general")
        self.assertIn("[설계·스펙 결정 필요]", calls[4]["body"])
        self.assertEqual(calls[5]["target"], "discord:#general")
        self.assertIn("[코드 리뷰 반복 경고]", calls[5]["body"])

    def test_04_unknown_delivery_and_resolve_with_reroute(self) -> None:
        self.run_cli("init", "--default-target", "discord:#general")
        self.hermes_mode_file.write_text("fail", encoding="utf-8")
        r1 = self.run_cli(
            "enqueue",
            "--dedupe-key", "k-unk",
            "--kind", "ci_failed",
            "--title", "PR #1001 CI 실패",
            "--flush",
            "--json",
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        status1 = json.loads(self.run_cli("status", "--json").stdout)
        self.assertEqual(status1["notification_counts"].get("unknown"), 1)
        self.assertEqual(status1["unknown_notifications"][0]["dedupe_key"], "k-unk")

        # Flushing again does NOT retry unknown automatically
        self.hermes_mode_file.write_text("ok", encoding="utf-8")
        r_flush = self.run_cli("flush", "--json")
        self.assertEqual(json.loads(r_flush.stdout)["sent_count"], 0)

        # Configure new route, resolve to pending with --reroute, then flush to new channel
        self.run_cli("route", "set", "ci_failed", "discord:#ci-fail")
        r_res = self.run_cli(
            "resolve",
            "--dedupe-key", "k-unk",
            "--outcome", "pending",
            "--reason", "retry to ci-fail",
            "--reroute",
            "--json",
        )
        self.assertEqual(r_res.returncode, 0, r_res.stderr)
        self.assertEqual(json.loads(r_res.stdout)["target"], "discord:#ci-fail")

        r_flush2 = self.run_cli("flush", "--json")
        self.assertEqual(json.loads(r_flush2.stdout)["sent_count"], 1)
        calls = self.read_jsonl(self.hermes_log)
        self.assertEqual(calls[-1]["target"], "discord:#ci-fail")

    def test_05_tick_bootstraps_cursor_when_unset(self) -> None:
        self._append_watch_event(5, 10, "complete", {"outcome": "success"})
        self.run_cli("init", "--default-target", "discord:#general")
        r = self.run_cli("tick", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertTrue(data["bootstrapped"])
        self.assertEqual(data["cursor"], 5)
        self.assertEqual(self.read_jsonl(self.hermes_log), [])

    def test_06_ci_watch_routes_pass_fail_early_deadline_and_notes_tracker(self) -> None:
        self.tracker_items_file.write_text(
            json.dumps([
                {"id": 11, "status": "active", "title": "PR #1002 fix"},
                {"id": 12, "status": "waiting", "title": "Other"},
                {"id": 13, "status": "done", "title": "PR #1002 old"},
            ]),
            encoding="utf-8",
        )
        self.run_cli(
            "init",
            "--default-target", "discord:#general",
            "--route", "ci_passed=discord:#ci-pass",
            "--route", "ci_failed=discord:#ci-fail",
            "--route", "ci_early_failure=discord:#ci-fail",
            "--route", "ci_deadline=discord:#ci-fail",
            "--ci-watch-cursor", "0",
        )
        self._set_watch_request(
            77,
            {
                "id": 77,
                "pr": 1002,
                "head": SHA_A,
                "run_id": 10000000001,
                "attempt": 1,
                "observation": {"contexts": {"test_shell": {"state": "FAILURE"}, "test_sql": {"state": "SUCCESS"}}},
            },
        )
        self._set_watch_request(
            78,
            {"id": 78, "pr": 1003, "head": SHA_B, "run_id": 10000000002, "attempt": 2},
        )
        self._set_watch_request(
            79,
            {"id": 79, "pr": 1004, "head": SHA_A, "run_id": 10000000003, "attempt": 1},
        )
        self._set_watch_request(
            80,
            {"id": 80, "pr": 1005, "head": SHA_A, "run_id": 10000000004, "attempt": 1},
        )

        # Tick 1: early failure for 77, same-tick failure+complete suppression for 79
        self._append_watch_event(10, 77, "failure", {"context": "test_shell"})
        self._append_watch_event(11, 79, "failure", {"context": "test_sql"})
        self._append_watch_event(12, 79, "complete", {"outcome": "failure"})
        r1 = self.run_cli("tick", "--json")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        calls1 = self.read_jsonl(self.hermes_log)
        self.assertEqual(len(calls1), 2)
        self.assertEqual(calls1[0]["target"], "discord:#ci-fail")
        self.assertIn("[CI 조기 실패]", calls1[0]["body"])
        self.assertIn("PR #1002", calls1[0]["body"])
        self.assertEqual(calls1[1]["target"], "discord:#ci-fail")
        self.assertIn("[CI 실패]", calls1[1]["body"])
        self.assertNotIn("[CI 조기 실패]", calls1[1]["body"])

        # Tick 2: complete failure for 77, complete success for 78, deadline for 80
        self._append_watch_event(13, 77, "complete", {"outcome": "failure"})
        self._append_watch_event(14, 78, "complete", {"outcome": "success"})
        self._append_watch_event(15, 80, "deadline", {})
        r2 = self.run_cli("tick", "--json")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        calls2 = self.read_jsonl(self.hermes_log)[2:]
        self.assertEqual(len(calls2), 3)
        self.assertEqual(calls2[0]["target"], "discord:#ci-fail")
        self.assertIn("[CI 실패]", calls2[0]["body"])
        self.assertIn("test_shell", calls2[0]["body"])
        self.assertEqual(calls2[1]["target"], "discord:#ci-pass")
        self.assertIn("[CI 통과]", calls2[1]["body"])
        self.assertIn("https://github.com/CUBRID/cubrid/actions/runs/10000000002/attempts/2", calls2[1]["body"])
        self.assertEqual(calls2[2]["target"], "discord:#ci-fail")
        self.assertIn("[CI 감시 만료]", calls2[2]["body"])

        notes = [c for c in self.read_jsonl(self.tracker_log) if c[0] == "note"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0][1], "11")
        self.assertIn("PR #1002 CI failure", notes[0][2])
        self.assertEqual(notes[0][-1], "hermes-notify")

    def test_07_head_changed_supersedes_and_work_tracker_failure_is_nonfatal(self) -> None:
        self.run_cli("init", "--default-target", "discord:#general", "--ci-watch-cursor", "0")
        self._set_watch_request(
            81,
            {"id": 81, "pr": 1006, "head": SHA_A, "run_id": 111, "attempt": 1},
        )
        self._append_watch_event(10, 81, "head_changed", {"head": SHA_B})
        self._append_watch_event(11, 81, "complete", {"outcome": "success"})
        r1 = self.run_cli("tick", "--json")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(self.read_jsonl(self.hermes_log), [])

        self._set_watch_request(
            82,
            {"id": 82, "pr": 1007, "head": SHA_A, "run_id": 222, "attempt": 1},
        )
        self._append_watch_event(12, 82, "complete", {"outcome": "success"})
        r2 = self.run_cli("tick", "--json", extra_env={"HERMES_NOTIFY_WORK_TRACKER": "/nonexistent/wt"})
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["cursor"], 12)
        self.assertEqual(len(self.read_jsonl(self.hermes_log)), 1)

    def test_08_duplicate_serve_refused_and_service_unit_checks(self) -> None:
        self.run_cli("init", "--default-target", "discord:#general", "--ci-watch-cursor", "0")
        unit_text = render_unit(
            cli="/home/u/.local/bin/hermes-notify",
            state_dir=self.state_dir,
            interval=15,
            path_env="/home/u/.local/bin:/usr/bin",
        )
        self.assertTrue(unit_text.startswith("# managed-by: hermes-notify\n"))
        self.assertIn('"serve" "--interval" "15"', unit_text)
        self.assertIn("After=network-online.target cubrid-ci-watch.service", unit_text)

        owned = self.root / "owned.service"
        owned.write_text(unit_text, encoding="utf-8")
        ensure_owned(owned)

        foreign = self.root / "foreign.service"
        foreign.write_text("[Unit]\nDescription=Foreign\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            ensure_owned(foreign)

        # Duplicate serve refuses to start when serve.lock is held
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC_DIR)
        env["HERMES_NOTIFY_HERMES"] = str(self.fake_hermes)
        env["HERMES_NOTIFY_CI_WATCH"] = str(self.fake_ci_watch)
        env["HERMES_NOTIFY_WORK_TRACKER"] = str(self.fake_tracker)
        p1 = subprocess.Popen(
            [sys.executable, "-m", "hermes_notify", "--state-dir", str(self.state_dir), "serve", "--interval", "1"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        try:
            # Wait briefly for serve.lock to be acquired
            import time

            for _ in range(30):
                if (self.state_dir / "serve.lock").exists():
                    r_dup = self.run_cli("serve", "--interval", "1")
                    if r_dup.returncode == 2 and "already running" in r_dup.stderr:
                        break
                time.sleep(0.05)
            else:
                self.fail("duplicate serve did not fail with lock contention")
        finally:
            p1.terminate()
            p1.wait(timeout=5)

    def test_09_tc_base_mismatch_badge_rendered(self) -> None:
        card = render_card(kind="tc_base_mismatch", title="PR #8845 불일치")
        self.assertIn("**[TC 베이스 불일치] PR #8845 불일치**", card)

    def test_10_delivery_disabled_pause_force_and_dismiss(self) -> None:
        self.run_cli("init", "--default-target", "discord:#general", "--disable-delivery")
        r_enq = self.run_cli(
            "enqueue",
            "--dedupe-key",
            "paused:1",
            "--kind",
            "generic",
            "--title",
            "Paused alert",
            "--flush",
            "--json",
        )
        self.assertEqual(r_enq.returncode, 0, r_enq.stderr)
        payload = json.loads(r_enq.stdout)
        self.assertTrue(payload["flush"]["paused"])
        self.assertEqual(payload["flush"]["sent_count"], 0)
        self.assertEqual(self.read_jsonl(self.hermes_log), [])

        r_st = self.run_cli("status", "--json")
        st = json.loads(r_st.stdout)
        self.assertFalse(st["delivery_enabled"])
        self.assertEqual(st["notification_counts"]["pending"], 1)

        # Force flush delivers despite delivery_enabled=false
        r_force = self.run_cli("flush", "--force", "--json")
        self.assertEqual(r_force.returncode, 0, r_force.stderr)
        self.assertEqual(json.loads(r_force.stdout)["sent_count"], 1)

        # Enqueue another paused item and dismiss it
        self.run_cli(
            "enqueue",
            "--dedupe-key",
            "paused:2",
            "--kind",
            "generic",
            "--title",
            "Dismiss me",
        )
        r_dis = self.run_cli("dismiss", "--dedupe-key", "paused:2", "--reason", "not needed", "--json")
        self.assertEqual(r_dis.returncode, 0, r_dis.stderr)
        self.assertEqual(json.loads(r_dis.stdout)["notification"]["state"], "dismissed")

        # Re-enable delivery
        self.run_cli("init", "--enable-delivery")
        self.assertTrue(json.loads(self.run_cli("status", "--json").stdout)["delivery_enabled"])

    def test_11_drop_when_paused_discards_new_enqueues(self) -> None:
        self.run_cli(
            "init",
            "--default-target",
            "discord:#general",
            "--disable-delivery",
            "--drop-when-paused",
        )
        r_enq = self.run_cli(
            "enqueue",
            "--dedupe-key",
            "drop:1",
            "--kind",
            "generic",
            "--title",
            "Should drop",
            "--flush",
            "--json",
        )
        self.assertEqual(r_enq.returncode, 0, r_enq.stderr)
        payload = json.loads(r_enq.stdout)
        self.assertFalse(payload["created"])
        self.assertTrue(payload["dropped"])
        self.assertIsNone(payload["notification"])

        st = json.loads(self.run_cli("status", "--json").stdout)
        self.assertFalse(st["delivery_enabled"])
        self.assertTrue(st["drop_when_paused"])
        self.assertEqual(st["notification_counts"].get("pending", 0), 0)

        # Switch back to queue-when-paused and confirm queueing resumes
        self.run_cli("init", "--queue-when-paused")
        r_enq2 = self.run_cli(
            "enqueue",
            "--dedupe-key",
            "drop:2",
            "--kind",
            "generic",
            "--title",
            "Should queue",
            "--json",
        )
        self.assertEqual(r_enq2.returncode, 0, r_enq2.stderr)
        self.assertTrue(json.loads(r_enq2.stdout)["created"])
        st2 = json.loads(self.run_cli("status", "--json").stdout)
        self.assertFalse(st2["drop_when_paused"])
        self.assertEqual(st2["notification_counts"]["pending"], 1)


if __name__ == "__main__":
    unittest.main()
