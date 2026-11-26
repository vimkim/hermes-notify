"""cubrid-ci-watch event consumer, work-tracker verdict recorder, and serve loop."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

from .db import (
    DEFAULT_REPO,
    SHA_RE,
    connect_db,
    ensure_schema,
    exclusive_lock,
    get_meta,
    load_config,
    resolve_ci_watch_bin,
    resolve_work_tracker_bin,
    set_meta,
    validate_positive_int,
)
from .outbox import enqueue_notification, flush_outbox


def _run_cmd(args: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except OSError as exc:
        raise RuntimeError(f"{Path(args[0]).name} executable error: {type(exc).__name__}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{Path(args[0]).name} timed out") from exc


def _fetch_ci_watch_events(ci_watch_bin: str, after_id: int) -> list[dict]:
    proc = _run_cmd([ci_watch_bin, "events", "--after", str(after_id)], timeout=30)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"cubrid-ci-watch events exited {proc.returncode}" + (f": {detail[:200]}" if detail else ""))
    events: list[dict] = []
    for line in proc.stdout.splitlines():
        raw = line.strip()
        if not raw:
            continue
        parsed = json.loads(raw)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("id"), int):
            raise RuntimeError("invalid cubrid-ci-watch event JSONL line")
        events.append(parsed)
    return events


def _ensure_ci_watch_cursor(state_dir: Path, cfg: dict) -> tuple[int, bool]:
    conn = connect_db(state_dir)
    try:
        ensure_schema(conn)
        existing = get_meta(conn, "ci_watch_cursor")
        if existing is not None:
            return int(existing), False
    finally:
        conn.close()

    ci_watch_bin = resolve_ci_watch_bin(cfg)
    events = _fetch_ci_watch_events(ci_watch_bin, 0)
    max_id = max((int(e["id"]) for e in events), default=0)
    conn = connect_db(state_dir)
    try:
        ensure_schema(conn)
        if get_meta(conn, "ci_watch_cursor") is None:
            set_meta(conn, "ci_watch_cursor", str(max_id))
            return max_id, True
        return int(get_meta(conn, "ci_watch_cursor", "0") or "0"), False
    finally:
        conn.close()


def _fetch_ci_watch_request(
    ci_watch_bin: str,
    request_id: int,
    cache: dict[int, dict | None],
) -> dict | None:
    if request_id in cache:
        return cache[request_id]
    req_data: dict | None = None
    try:
        proc = _run_cmd([ci_watch_bin, "show", str(request_id), "--json"], timeout=15)
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = json.loads(proc.stdout)
            if isinstance(parsed, dict) and isinstance(parsed.get("request"), dict):
                req_data = parsed["request"]
    except (RuntimeError, ValueError, TypeError):
        req_data = None
    cache[request_id] = req_data
    return req_data


def _build_run_url(repo: str, watch_req: dict | None) -> str:
    if not isinstance(watch_req, dict):
        return ""
    run_id = watch_req.get("run_id")
    if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
        return ""
    url = f"https://github.com/{repo}/actions/runs/{run_id}"
    attempt = watch_req.get("attempt")
    if isinstance(attempt, int) and not isinstance(attempt, bool) and attempt > 1:
        return f"{url}/attempts/{attempt}"
    return url


def _summarize_failed_contexts(watch_req: dict | None) -> list[str]:
    if not isinstance(watch_req, dict):
        return []
    observation = watch_req.get("observation")
    if not isinstance(observation, dict):
        return []
    contexts = observation.get("contexts")
    if not isinstance(contexts, dict):
        return []
    failed: list[str] = []
    for name, info in contexts.items():
        if not isinstance(info, dict):
            continue
        state = str(info.get("state") or "").strip().upper()
        if state and state not in ("SUCCESS", "PENDING", "EXPECTED", "SKIPPED"):
            failed.append(str(name))
    return sorted(failed)


def _extract_watch_pr_info(watch_req: dict | None) -> tuple[int, str] | None:
    if not isinstance(watch_req, dict):
        return None
    if str(watch_req.get("outcome") or "").strip().lower() in ("head_changed", "superseded"):
        return None
    pr_raw = watch_req.get("pr")
    if isinstance(pr_raw, bool):
        return None
    try:
        pr_num = validate_positive_int(pr_raw, "pr")
    except ValueError:
        return None
    raw_head = str(watch_req.get("head") or "").strip().lower()
    head_sha = raw_head if SHA_RE.fullmatch(raw_head) else ""
    return pr_num, head_sha


def _note_ci_verdict(
    work_tracker_bin: str,
    pr_number: int,
    head_sha: str,
    request_id: int,
    outcome: str,
    *,
    run_url: str = "",
) -> None:
    """Best-effort work-tracker note after the watch cursor has been committed."""
    logger = logging.getLogger(__name__)
    reference = f"PR #{pr_number}"
    pattern = re.compile(rf"\b{re.escape(reference)}\b", re.IGNORECASE)
    detail_parts: list[str] = []
    if head_sha:
        detail_parts.append(head_sha[:10])
    detail_parts.append(f"watch request {request_id}")
    if run_url:
        detail_parts.append(run_url)
    message = f"{reference} CI {outcome} ({', '.join(detail_parts)})."

    def read_tracker(*args: str):
        proc = _run_cmd([work_tracker_bin, *args, "--json"], timeout=5)
        if proc.returncode:
            raise RuntimeError(f"work-tracker {args[0]} exited {proc.returncode}")
        return json.loads(proc.stdout)

    try:
        items = read_tracker("search", reference, "--limit", "2147483647")
        if not isinstance(items, list):
            raise ValueError("unexpected work-tracker search output")
    except (RuntimeError, ValueError) as exc:
        logger.warning("%s CI verdict could not be recorded: %s", reference, exc)
        print(f"hermes-notify: {reference} CI verdict could not be recorded: {exc}", file=sys.stderr)
        return

    for item in items:
        if not isinstance(item, dict) or item.get("status") not in ("pending", "active", "waiting", "blocked"):
            continue
        item_id = str(item.get("id", ""))
        if not item_id.isdecimal():
            continue
        try:
            if not any(pattern.search(str(item.get(field, ""))) for field in ("title", "snippet")):
                details = read_tracker("show", item_id)
                if not pattern.search(str(details.get("description", ""))):
                    history = read_tracker("history", item_id)
                    if not any(pattern.search(str(entry.get("note", ""))) for entry in history):
                        continue
            proc = _run_cmd([work_tracker_bin, "note", item_id, message, "--actor", "hermes-notify"], timeout=5)
            if proc.returncode:
                raise RuntimeError(f"work-tracker note exited {proc.returncode}")
        except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
            logger.warning("%s CI verdict could not be recorded on work item %s: %s", reference, item_id, exc)
            print(
                f"hermes-notify: {reference} CI verdict could not be recorded on work item {item_id}: {exc}",
                file=sys.stderr,
            )


def tick_ci_watch(state_dir: Path, cfg: dict) -> dict:
    """Consume cubrid-ci-watch events, enqueue CI alerts, note work-tracker, and flush outbox."""
    repo = cfg.get("repo") or DEFAULT_REPO
    ci_watch_bin = resolve_ci_watch_bin(cfg)
    work_tracker_bin = resolve_work_tracker_bin(cfg)

    with exclusive_lock(state_dir, "tick", blocking=False):
        if not cfg.get("enable_ci_watch", True):
            flush_info = flush_outbox(state_dir, cfg)
            return {
                "ok": True,
                "ci_watch_enabled": False,
                "bootstrapped": False,
                "events_seen": 0,
                "processed_events": 0,
                "actions": [],
                "flush": flush_info,
            }

        cursor, bootstrapped = _ensure_ci_watch_cursor(state_dir, cfg)
        if bootstrapped:
            flush_info = flush_outbox(state_dir, cfg)
            return {
                "ok": True,
                "ci_watch_enabled": True,
                "bootstrapped": True,
                "cursor": cursor,
                "events_seen": 0,
                "processed_events": 0,
                "actions": [],
                "flush": flush_info,
            }

        events = _fetch_ci_watch_events(ci_watch_bin, cursor)
        terminal_req_ids = {
            int(ev["request_id"])
            for ev in events
            if int(ev["id"]) > cursor
            and ev.get("request_id") is not None
            and str(ev.get("kind") or "") in ("complete", "deadline")
        }
        watch_cache: dict[int, dict | None] = {}
        superseded_req_ids: set[int] = set()
        processed = 0
        max_id = cursor
        actions_taken: list[dict] = []
        verdicts: list[tuple[int, str, int, str, str]] = []

        for ev in events:
            ev_id = int(ev["id"])
            if ev_id <= cursor:
                continue
            max_id = max(max_id, ev_id)
            raw_req_id = ev.get("request_id")
            kind = str(ev.get("kind") or "")
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}

            if raw_req_id is None:
                continue
            req_id = int(raw_req_id)

            if kind in ("head_changed", "superseded"):
                superseded_req_ids.add(req_id)
                continue

            if kind == "no_verdict":
                continue

            if kind == "failure":
                if req_id in terminal_req_ids or req_id in superseded_req_ids:
                    continue
                watch_req = _fetch_ci_watch_request(ci_watch_bin, req_id, watch_cache)
                extracted = _extract_watch_pr_info(watch_req)
                if extracted is None:
                    continue
                pr_num, head_sha = extracted
                run_url = _build_run_url(repo, watch_req)
                ctx = str(payload.get("context") or "").strip()
                summary_text = (
                    f"{ctx} 실패가 감지되었습니다. 나머지 스위트가 끝날 때까지 계속 감시합니다."
                    if ctx
                    else "CI 스위트 실패가 감지되었습니다. 전체 종료까지 계속 감시합니다."
                )
                enqueue_notification(
                    state_dir,
                    cfg,
                    dedupe_key=f"ci-early-failure:{req_id}",
                    kind="ci_early_failure",
                    title=f"PR #{pr_num} CI 조기 실패 감지",
                    summary=summary_text,
                    pr_number=pr_num,
                    head_sha=head_sha,
                    run_url=run_url,
                )
                processed += 1
                actions_taken.append({"event_id": ev_id, "kind": "failure", "pr": pr_num, "request_id": req_id})
                continue

            if kind == "complete":
                if req_id in superseded_req_ids:
                    continue
                outcome = str(payload.get("outcome") or "").strip().lower()
                watch_req = _fetch_ci_watch_request(ci_watch_bin, req_id, watch_cache)
                extracted = _extract_watch_pr_info(watch_req)
                if extracted is None:
                    continue
                pr_num, head_sha = extracted
                run_url = _build_run_url(repo, watch_req)
                failed_contexts = _summarize_failed_contexts(watch_req)

                if outcome == "success":
                    processed += 1
                    verdicts.append((pr_num, head_sha, req_id, outcome, run_url))
                    enqueue_notification(
                        state_dir,
                        cfg,
                        dedupe_key=f"ci-passed:{pr_num}:{head_sha}:{req_id}",
                        kind="ci_passed",
                        title=f"PR #{pr_num} CI 통과",
                        summary="전체 CI가 통과했습니다.",
                        pr_number=pr_num,
                        head_sha=head_sha,
                        run_url=run_url,
                    )
                    actions_taken.append(
                        {"event_id": ev_id, "kind": "complete", "outcome": "success", "pr": pr_num, "request_id": req_id}
                    )
                elif outcome in ("failure", "no_verdict"):
                    processed += 1
                    verdicts.append((pr_num, head_sha, req_id, outcome, run_url))
                    if failed_contexts:
                        summary_text = f"실패 컨텍스트: {', '.join(failed_contexts)}"
                    elif outcome == "failure":
                        summary_text = "CI가 실패로 종료되었습니다."
                    else:
                        summary_text = "CI가 판정 불가(no_verdict)로 종료되었습니다."
                    enqueue_notification(
                        state_dir,
                        cfg,
                        dedupe_key=f"ci-failed:{pr_num}:{head_sha}:{req_id}",
                        kind="ci_failed",
                        title=f"PR #{pr_num} CI 종료 ({outcome})",
                        summary=summary_text,
                        pr_number=pr_num,
                        head_sha=head_sha,
                        run_url=run_url,
                    )
                    actions_taken.append(
                        {"event_id": ev_id, "kind": "complete", "outcome": outcome, "pr": pr_num, "request_id": req_id}
                    )
                continue

            if kind == "deadline":
                if req_id in superseded_req_ids:
                    continue
                watch_req = _fetch_ci_watch_request(ci_watch_bin, req_id, watch_cache)
                extracted = _extract_watch_pr_info(watch_req)
                if extracted is None:
                    continue
                pr_num, head_sha = extracted
                run_url = _build_run_url(repo, watch_req)
                processed += 1
                verdicts.append((pr_num, head_sha, req_id, "deadline", run_url))
                enqueue_notification(
                    state_dir,
                    cfg,
                    dedupe_key=f"ci-deadline:{req_id}",
                    kind="ci_deadline",
                    title=f"PR #{pr_num} CI 감시 만료 (48h)",
                    summary="48시간 감시 기한 내 최종 완료를 확인하지 못했습니다.",
                    pr_number=pr_num,
                    head_sha=head_sha,
                    run_url=run_url,
                )
                actions_taken.append({"event_id": ev_id, "kind": "deadline", "pr": pr_num, "request_id": req_id})
                continue

        if max_id > cursor:
            conn = connect_db(state_dir)
            try:
                set_meta(conn, "ci_watch_cursor", str(max_id))
            finally:
                conn.close()

        if cfg.get("enable_work_tracker", True) and repo.casefold() == DEFAULT_REPO.casefold():
            for pr_num, head_sha, req_id, outcome, run_url in verdicts:
                _note_ci_verdict(work_tracker_bin, pr_num, head_sha, req_id, outcome, run_url=run_url)

        flush_info = flush_outbox(state_dir, cfg)
        return {
            "ok": True,
            "ci_watch_enabled": True,
            "bootstrapped": False,
            "previous_cursor": cursor,
            "cursor": max_id,
            "events_seen": len(events),
            "processed_events": processed,
            "actions": actions_taken,
            "flush": flush_info,
        }


def serve_notify(state_dir: Path, cfg: dict, *, interval: int = 15) -> int:
    """Continuously run tick_ci_watch until SIGINT or SIGTERM, refusing duplicate servers."""
    if interval <= 0:
        raise ValueError("--interval must be positive")
    stop = False

    def _handle_signal(signum, frame) -> None:  # noqa: ARG001
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    with exclusive_lock(state_dir, "serve", blocking=False):
        while not stop:
            try:
                current_cfg = load_config(state_dir)
            except Exception:
                current_cfg = cfg
            try:
                tick_ci_watch(state_dir, current_cfg)
            except Exception as exc:
                print(f"hermes-notify serve tick error: {exc}", file=sys.stderr, flush=True)
            for _ in range(max(1, interval)):
                if stop:
                    break
                time.sleep(1)
    return 0
