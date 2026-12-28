"""Idempotent outbox enqueue, flush via `hermes send`, resolution, and Discord route check."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from .db import (
    DEFAULT_REPO,
    connect_db,
    ensure_schema,
    exclusive_lock,
    resolve_hermes_bin,
    resolve_target,
    utc_now,
    validate_kind,
    validate_positive_int,
    validate_sha,
)
from .render import render_card

# Generous limits: the host is shared, and build bursts from other users have
# pushed load past 4x the core count, stalling `hermes` startup beyond 15-30s.
# workflow-watchdog wraps `route check` with a longer outer timeout; keep it above HERMES_LIST_TIMEOUT_S.
HERMES_SEND_TIMEOUT_S = 60
HERMES_LIST_TIMEOUT_S = 60

DISCORD_LIST_RE = re.compile(r"^\s*discord:(.+?)\s+\[([^\]]+)\]\s*$")


def enqueue_notification(
    state_dir: Path,
    cfg: dict,
    *,
    dedupe_key: str,
    kind: str,
    title: str = "",
    summary: str = "",
    pr_number: int | None = None,
    head_sha: str = "",
    ticket: str = "",
    action_code: str = "",
    target: str = "",
    run_url: str = "",
    report_url: str = "",
    comment_url: str = "",
    question: str = "",
    probable_causes: list[str] | None = None,
    body: str = "",
    extra_payload: dict | None = None,
) -> dict:
    """Atomically enqueue a notification with dedupe_key idempotency and kind-based target routing."""
    clean_dedupe = (dedupe_key or "").strip()
    if not clean_dedupe:
        raise ValueError("dedupe_key is required")
    clean_kind = validate_kind(kind)
    if not (title or "").strip() and not (body or "").strip():
        raise ValueError("title or body is required")

    pr_num = validate_positive_int(pr_number, "pr_number") if pr_number is not None else None
    sha = validate_sha(head_sha, required=False)
    clean_ticket = (ticket or "").strip()
    clean_action_code = (action_code or "").strip()
    resolved_target = resolve_target(cfg, kind=clean_kind, explicit_target=target or None)
    if not bool(cfg.get("delivery_enabled", True)) and bool(cfg.get("drop_when_paused", False)):
        return {
            "created": False,
            "dropped": True,
            "reason": "delivery_disabled_drop",
            "notification": None,
        }
    repo = cfg.get("repo") or DEFAULT_REPO
    now = utc_now()

    payload_obj = {
        "title": title.strip(),
        "summary": summary.strip(),
        "run_url": run_url.strip(),
        "report_url": report_url.strip(),
        "comment_url": comment_url.strip(),
        "question": question.strip(),
        "probable_causes": probable_causes or [],
        "body": body.strip(),
        "extra": extra_payload or {},
    }

    conn = connect_db(state_dir)
    try:
        ensure_schema(conn)
        with conn:
            existing_notif = conn.execute(
                "SELECT * FROM notifications WHERE dedupe_key=?",
                (clean_dedupe,),
            ).fetchone()
            if existing_notif is not None:
                return {
                    "created": False,
                    "notification": dict(existing_notif),
                }

            rendered = render_card(
                kind=clean_kind,
                title=title.strip(),
                summary=summary.strip(),
                pr_number=pr_num,
                head_sha=sha,
                ticket=clean_ticket,
                repo=repo,
                run_url=run_url.strip(),
                report_url=report_url.strip(),
                comment_url=comment_url.strip(),
                question=question.strip(),
                action_code=clean_action_code,
                probable_causes=probable_causes,
                body=body.strip(),
            )
            cur = conn.execute(
                """
                INSERT INTO notifications (
                    dedupe_key, kind, pr_number, head_sha, ticket, action_code,
                    target, payload_json, rendered_text, state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    clean_dedupe,
                    clean_kind,
                    pr_num,
                    sha,
                    clean_ticket,
                    clean_action_code,
                    resolved_target,
                    json.dumps(payload_obj, ensure_ascii=False, sort_keys=True),
                    rendered,
                    now,
                    now,
                ),
            )
            notif_dict = dict(
                conn.execute(
                    "SELECT * FROM notifications WHERE id=?",
                    (cur.lastrowid,),
                ).fetchone()
            )
        return {
            "created": True,
            "notification": notif_dict,
        }
    finally:
        conn.close()


def _send_via_hermes(hermes_bin: str, target: str, text: str, msg_dir: Path) -> tuple[bool, str]:
    """Send a rendered text body through `hermes send --file ... --json`."""
    msg_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_path = tempfile.mkstemp(dir=msg_dir, prefix="msg-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp_path, 0o600)
        try:
            proc = subprocess.run(
                [hermes_bin, "send", "--to", target, "--file", tmp_path, "--json"],
                capture_output=True,
                text=True,
                timeout=HERMES_SEND_TIMEOUT_S,
            )
        except OSError as exc:
            return False, f"hermes executable error: {type(exc).__name__}"
        except subprocess.TimeoutExpired:
            return False, f"hermes send timed out after {HERMES_SEND_TIMEOUT_S}s"

        if proc.returncode != 0:
            return False, f"hermes send exited {proc.returncode}"
        try:
            ack = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return False, "hermes send returned invalid JSON"
        if isinstance(ack, dict) and (ack.get("success") is True or ack.get("ok") is True):
            return True, ""
        return False, "hermes send did not confirm success"
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def flush_outbox(
    state_dir: Path,
    cfg: dict,
    *,
    target_override: str | None = None,
    force: bool = False,
) -> dict:
    """Deliver pending outbox rows via `hermes send`, marking uncertain outcomes as unknown."""
    hermes_bin = resolve_hermes_bin(cfg)
    msg_dir = state_dir / "messages"
    sent: list[dict] = []
    unknown: list[dict] = []

    with exclusive_lock(state_dir, "flush", blocking=True):
        if not force and not bool(cfg.get("delivery_enabled", True)):
            return {
                "paused": True,
                "sent_count": 0,
                "unknown_count": 0,
                "sent": [],
                "unknown": [],
            }

        conn = connect_db(state_dir)
        try:
            ensure_schema(conn)
            now = utc_now()
            with conn:
                conn.execute(
                    """
                    UPDATE notifications
                       SET state='unknown',
                           reason='interrupted submission',
                           updated_at=?
                     WHERE state='claimed'
                    """,
                    (now,),
                )
            rows = conn.execute(
                "SELECT * FROM notifications WHERE state='pending' ORDER BY id ASC"
            ).fetchall()

            for row in rows:
                claim_time = utc_now()
                with conn:
                    claimed = conn.execute(
                        """
                        UPDATE notifications
                           SET state='claimed', updated_at=?
                         WHERE id=? AND state='pending'
                        """,
                        (claim_time, row["id"]),
                    )
                if claimed.rowcount != 1:
                    continue

                target = target_override or row["target"] or resolve_target(cfg, kind=row["kind"])
                ok, reason = _send_via_hermes(hermes_bin, target, row["rendered_text"], msg_dir)
                done_time = utc_now()
                if ok:
                    with conn:
                        conn.execute(
                            """
                            UPDATE notifications
                               SET state='sent', reason='', sent_at=?, updated_at=?
                             WHERE id=?
                            """,
                            (done_time, done_time, row["id"]),
                        )
                    sent.append({"id": row["id"], "dedupe_key": row["dedupe_key"], "target": target})
                else:
                    with conn:
                        conn.execute(
                            """
                            UPDATE notifications
                               SET state='unknown', reason=?, updated_at=?
                             WHERE id=?
                            """,
                            (reason, done_time, row["id"]),
                        )
                    unknown.append(
                        {
                            "id": row["id"],
                            "dedupe_key": row["dedupe_key"],
                            "target": target,
                            "reason": reason,
                        }
                    )
        finally:
            conn.close()

    return {
        "paused": False,
        "sent_count": len(sent),
        "unknown_count": len(unknown),
        "sent": sent,
        "unknown": unknown,
    }


def resolve_notification(
    state_dir: Path,
    cfg: dict,
    *,
    dedupe_key: str,
    outcome: str,
    reason: str,
    reroute: bool = False,
) -> dict:
    """Resolve an unknown notification to sent or pending after operator inspection."""
    if outcome not in ("sent", "pending"):
        raise ValueError("outcome must be 'sent' or 'pending'")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValueError("reason is required")
    clean_key = dedupe_key.strip()

    with exclusive_lock(state_dir, "flush", blocking=True):
        conn = connect_db(state_dir)
        try:
            ensure_schema(conn)
            existing = conn.execute(
                "SELECT * FROM notifications WHERE dedupe_key=? AND state='unknown'",
                (clean_key,),
            ).fetchone()
            if existing is None:
                raise ValueError(f"unknown notification not found for dedupe_key={dedupe_key!r}")

            new_target = existing["target"]
            if outcome == "pending" and reroute:
                new_target = resolve_target(cfg, kind=existing["kind"])

            now = utc_now()
            sent_at = now if outcome == "sent" else ""
            with conn:
                conn.execute(
                    """
                    UPDATE notifications
                       SET state=?,
                           reason=?,
                           target=?,
                           sent_at=CASE WHEN ? != '' THEN ? ELSE sent_at END,
                           updated_at=?
                     WHERE dedupe_key=? AND state='unknown'
                    """,
                    (
                        outcome,
                        f"operator resolution: {clean_reason}",
                        new_target,
                        sent_at,
                        sent_at,
                        now,
                        clean_key,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM notifications WHERE dedupe_key=?",
                    (clean_key,),
                ).fetchone()
            return dict(row)
        finally:
            conn.close()


def dismiss_notification(state_dir: Path, *, dedupe_key: str, reason: str) -> dict:
    """Mark a pending or unknown notification as dismissed so it will not be sent."""
    clean_key = (dedupe_key or "").strip()
    if not clean_key:
        raise ValueError("dedupe_key is required")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValueError("reason is required")

    with exclusive_lock(state_dir, "flush", blocking=True):
        conn = connect_db(state_dir)
        try:
            ensure_schema(conn)
            existing = conn.execute(
                "SELECT * FROM notifications WHERE dedupe_key=? AND state IN ('pending', 'unknown')",
                (clean_key,),
            ).fetchone()
            if existing is None:
                raise ValueError(f"pending/unknown notification not found for dedupe_key={dedupe_key!r}")
            now = utc_now()
            with conn:
                conn.execute(
                    """
                    UPDATE notifications
                       SET state='dismissed',
                           reason=?,
                           updated_at=?
                     WHERE dedupe_key=? AND state IN ('pending', 'unknown')
                    """,
                    (f"operator dismissed: {clean_reason}", now, clean_key),
                )
                row = conn.execute(
                    "SELECT * FROM notifications WHERE dedupe_key=?",
                    (clean_key,),
                ).fetchone()
            return dict(row)
        finally:
            conn.close()


def dismiss_all_pending(state_dir: Path, *, reason: str) -> int:
    """Mark all pending notifications as dismissed and return the number of updated rows."""
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValueError("reason is required")

    with exclusive_lock(state_dir, "flush", blocking=True):
        conn = connect_db(state_dir)
        try:
            ensure_schema(conn)
            now = utc_now()
            with conn:
                cur = conn.execute(
                    """
                    UPDATE notifications
                       SET state='dismissed',
                           reason=?,
                           updated_at=?
                     WHERE state='pending'
                    """,
                    (f"operator dismissed: {clean_reason}", now),
                )
            return int(cur.rowcount)
        finally:
            conn.close()


def list_discord_targets(cfg: dict) -> list[dict]:
    """Return available Discord channels and threads parsed from `hermes send --list discord`."""
    hermes_bin = resolve_hermes_bin(cfg)
    try:
        proc = subprocess.run(
            [hermes_bin, "send", "--list", "discord"],
            capture_output=True,
            text=True,
            timeout=HERMES_LIST_TIMEOUT_S,
        )
    except OSError as exc:
        raise RuntimeError(f"hermes executable error: {type(exc).__name__}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"hermes send --list discord timed out after {HERMES_LIST_TIMEOUT_S}s") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"hermes send --list discord exited {proc.returncode}" + (f": {detail[:200]}" if detail else ""))

    targets: list[dict] = []
    for line in proc.stdout.splitlines():
        match = DISCORD_LIST_RE.match(line)
        if not match:
            continue
        label = match.group(1).strip()
        target_id = match.group(2).strip()
        is_thread = "/" in label or ":" in target_id
        channel_name = "" if is_thread else label.lstrip("#").strip()
        targets.append(
            {
                "label": label,
                "id": target_id,
                "channel_name": channel_name,
                "type": "thread" if is_thread else "channel",
            }
        )
    return targets


def _target_matches_discord(target: str, available: list[dict]) -> bool:
    if not target.startswith("discord:"):
        return True
    spec = target[len("discord:") :].strip()
    if not spec:
        return False
    if spec.startswith("#"):
        wanted_name = spec[1:].strip().casefold()
        return any(
            entry["type"] == "channel" and entry["channel_name"].casefold() == wanted_name
            for entry in available
        )
    wanted_cf = spec.casefold()
    return any(
        entry["id"] == spec or (entry["type"] == "channel" and entry["channel_name"].casefold() == wanted_cf)
        for entry in available
    )


def check_routes(cfg: dict) -> dict:
    """Validate default_target and configured kind routes against `hermes send --list discord`."""
    available = list_discord_targets(cfg)
    entries: list[tuple[str, str]] = [("default_target", str(cfg.get("default_target") or "").strip())]
    for kind, target in sorted((cfg.get("routes") or {}).items()):
        entries.append((kind, str(target).strip()))

    checked: list[dict] = []
    missing: list[dict] = []
    for key, target in entries:
        ok = _target_matches_discord(target, available)
        row = {"route": key, "target": target, "ok": ok}
        checked.append(row)
        if not ok:
            missing.append(row)

    return {
        "ok": not missing,
        "available": available,
        "checked": checked,
        "missing": missing,
    }
