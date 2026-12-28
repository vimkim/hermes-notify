"""Read-only SQLite snapshot, systemd user unit inspection/control, and journal logs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from .db import db_path, get_meta, load_config, utc_now

MANAGED_UNITS: tuple[dict[str, Any], ...] = (
    {
        "unit": "hermes-notify.service",
        "group": "core",
        "label": "hermes-notify",
        "description": "Outbox 발송 및 CI Watch 이벤트 폴러 (15s)",
        "kind": "service",
        "self_protected": False,
    },
    {
        "unit": "hermes-gateway.service",
        "group": "core",
        "label": "hermes-gateway",
        "description": "Hermes Discord 게이트웨이 연결",
        "kind": "service",
        "self_protected": False,
    },
    {
        "unit": "hermes-notify-web.service",
        "group": "core",
        "label": "hermes-notify-web",
        "description": "웹 상태·제어 대시보드 서버",
        "kind": "service",
        "self_protected": True,
    },
    {
        "unit": "cubrid-ci-watch.service",
        "group": "producer",
        "label": "cubrid-ci-watch",
        "description": "GitHub Actions CI 이벤트 수집기",
        "kind": "service",
        "self_protected": False,
    },
    {
        "unit": "cubrid-pr-flow.service",
        "group": "producer",
        "label": "cubrid-pr-flow",
        "description": "PR 리뷰·CI·머지 자동화 오케스트레이터",
        "kind": "service",
        "self_protected": False,
    },
    {
        "unit": "herdr-commander-auto.service",
        "group": "producer",
        "label": "herdr-commander-auto",
        "description": "Herdr 자동 감시·10분 보고·결정 데몬",
        "kind": "service",
        "self_protected": False,
    },
    {
        "unit": "cubrid-review-flow.timer",
        "group": "producer",
        "label": "cubrid-review-flow",
        "description": "리뷰 대기열 알림 타이머 (15분)",
        "kind": "timer",
        "self_protected": False,
    },
    {
        "unit": "workflow-watchdog.timer",
        "group": "producer",
        "label": "workflow-watchdog",
        "description": "워크플로 상태 점검 타이머",
        "kind": "timer",
        "self_protected": False,
    },
    {
        "unit": "workflow-daily-digest.timer",
        "group": "producer",
        "label": "workflow-daily-digest",
        "description": "일일 운영 요약 타이머",
        "kind": "timer",
        "self_protected": False,
    },
    {
        "unit": "cubrid-tcr-patrol.timer",
        "group": "producer",
        "label": "cubrid-tcr-patrol",
        "description": "주간 반복 실패 TC 순찰 타이머",
        "kind": "timer",
        "self_protected": False,
    },
)

MANAGED_UNIT_MAP: dict[str, dict[str, Any]] = {item["unit"]: item for item in MANAGED_UNITS}

_UNIT_CACHE_LOCK = threading.Lock()
_UNIT_CACHE_TS = 0.0
_UNIT_CACHE_DATA: list[dict[str, Any]] | None = None
_UNIT_CACHE_TTL_S = 5.0

_SYSTEMCTL_PROPS = (
    "LoadState,ActiveState,SubState,UnitFileState,MainPID,"
    "ActiveEnterTimestamp,NextElapseUSecRealtime,LastTriggerUSec"
)


def invalidate_unit_cache() -> None:
    """Clear the cached systemd unit inspection snapshot."""
    global _UNIT_CACHE_TS, _UNIT_CACHE_DATA
    with _UNIT_CACHE_LOCK:
        _UNIT_CACHE_TS = 0.0
        _UNIT_CACHE_DATA = None


def _inspect_single_unit(meta: dict[str, Any]) -> dict[str, Any]:
    unit = meta["unit"]
    base: dict[str, Any] = {
        "unit": unit,
        "group": meta["group"],
        "label": meta["label"],
        "description": meta["description"],
        "kind": meta["kind"],
        "self_protected": bool(meta["self_protected"]),
        "load_state": "unavailable",
        "active_state": "unknown",
        "sub_state": "unknown",
        "unit_file_state": "unknown",
        "main_pid": None,
        "active_since": "",
        "next_elapse": "",
        "last_trigger": "",
    }
    if sys.platform != "linux" or not shutil.which("systemctl"):
        return base

    try:
        proc = subprocess.run(
            ["systemctl", "--user", "show", unit, f"--property={_SYSTEMCTL_PROPS}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return base

    if proc.returncode != 0:
        return base

    props = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
    pid_raw = props.get("MainPID", "0")
    pid = int(pid_raw) if pid_raw.isdecimal() and int(pid_raw) > 0 else None
    base.update(
        {
            "load_state": props.get("LoadState", "unknown"),
            "active_state": props.get("ActiveState", "unknown"),
            "sub_state": props.get("SubState", "unknown"),
            "unit_file_state": props.get("UnitFileState", "unknown"),
            "main_pid": pid,
            "active_since": props.get("ActiveEnterTimestamp", ""),
            "next_elapse": props.get("NextElapseUSecRealtime", ""),
            "last_trigger": props.get("LastTriggerUSec", ""),
        }
    )
    return base


def inspect_systemd_units(
    units: tuple[dict[str, Any], ...] = MANAGED_UNITS,
    *,
    force_refresh: bool = False,
) -> list[dict[str, Any]]:
    """Inspect allowlisted systemd user units with a short 5-second cache."""
    global _UNIT_CACHE_TS, _UNIT_CACHE_DATA
    use_default = units is MANAGED_UNITS
    now = time.monotonic()
    if use_default and not force_refresh:
        with _UNIT_CACHE_LOCK:
            if _UNIT_CACHE_DATA is not None and (now - _UNIT_CACHE_TS) < _UNIT_CACHE_TTL_S:
                return [dict(item) for item in _UNIT_CACHE_DATA]

    result = [_inspect_single_unit(meta) for meta in units]
    if use_default:
        with _UNIT_CACHE_LOCK:
            _UNIT_CACHE_TS = time.monotonic()
            _UNIT_CACHE_DATA = [dict(item) for item in result]
    return result


def control_systemd_unit(unit: str, action: str) -> dict[str, Any]:
    """Run start/stop/restart or timer trigger on an allowlisted systemd user unit."""
    meta = MANAGED_UNIT_MAP.get(unit)
    if meta is None:
        raise ValueError(f"unit is not in allowlist: {unit}")
    clean_action = (action or "").strip().lower()
    allowed_actions = ("start", "stop", "restart", "trigger") if meta["kind"] == "timer" else ("start", "stop", "restart")
    if clean_action not in allowed_actions:
        raise ValueError(f"unsupported action {action!r} for {unit}")
    if meta["self_protected"] and clean_action == "stop":
        raise ValueError("cannot stop dashboard service from itself")
    if sys.platform != "linux" or not shutil.which("systemctl"):
        raise RuntimeError("systemctl --user is unavailable on this host")

    if clean_action == "trigger":
        target_service = unit[:-6] + ".service"
        cmd = ["systemctl", "--user", "start", target_service, "--no-block"]
    else:
        cmd = ["systemctl", "--user", clean_action, unit]

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"systemctl {clean_action} {unit} failed: {exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"systemctl {clean_action} {unit} exited {proc.returncode}" + (f": {detail[:200]}" if detail else ""))

    invalidate_unit_cache()
    return _inspect_single_unit(meta)


def read_gateway_state(hermes_home: Path | None = None) -> dict[str, Any] | None:
    """Read Hermes gateway state JSON safely without failing if missing."""
    base = hermes_home or Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")).expanduser()
    state_file = base / "gateway_state.json"
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    platforms = raw.get("platforms") if isinstance(raw.get("platforms"), dict) else {}
    discord = platforms.get("discord") if isinstance(platforms.get("discord"), dict) else {}
    return {
        "gateway_state": str(raw.get("gateway_state") or "unknown"),
        "code_version": str(raw.get("code_version") or ""),
        "updated_at": str(raw.get("updated_at") or ""),
        "discord": {
            "state": str(discord.get("state") or "unknown"),
            "error_code": discord.get("error_code"),
            "error_message": discord.get("error_message"),
            "needs_attention": bool(discord.get("needs_attention", False)),
            "updated_at": str(discord.get("updated_at") or ""),
        },
    }


def open_ro_db(state_dir: Path) -> sqlite3.Connection | None:
    """Open notify.sqlite3 read-only when present, returning None if missing."""
    path = db_path(state_dir)
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_payload(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _format_notification_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    payload_raw = data.pop("payload_json", "{}")
    data["payload"] = _parse_payload(payload_raw)
    return data


def load_status_snapshot(
    state_dir: Path,
    *,
    force_refresh: bool = False,
    service_inspector: Callable[..., list[dict[str, Any]]] | None = None,
    gateway_reader: Callable[[], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Assemble live status snapshot of config, outbox counts, gateway, and managed units."""
    cfg = load_config(state_dir)
    delivery_enabled = bool(cfg.get("delivery_enabled", True))
    drop_when_paused = bool(cfg.get("drop_when_paused", False))
    enable_ci_watch = bool(cfg.get("enable_ci_watch", True))
    enable_work_tracker = bool(cfg.get("enable_work_tracker", True))
    routes = cfg.get("routes") if isinstance(cfg.get("routes"), dict) else {}

    counts: dict[str, int] = {"sent": 0, "pending": 0, "claimed": 0, "unknown": 0, "dismissed": 0}
    counts_24h: dict[str, int] = {"sent": 0, "pending": 0, "claimed": 0, "unknown": 0, "dismissed": 0}
    top_kinds: list[dict[str, Any]] = []
    channel_summary: list[dict[str, Any]] = []
    unknown_notifications: list[dict[str, Any]] = []
    pending_notifications: list[dict[str, Any]] = []
    cursor: int | None = None

    cutoff_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = open_ro_db(state_dir)
    if conn is not None:
        try:
            cursor_raw = get_meta(conn, "ci_watch_cursor")
            cursor = int(cursor_raw) if cursor_raw is not None and cursor_raw.lstrip("-").isdecimal() else None

            for r in conn.execute("SELECT state, COUNT(*) AS cnt FROM notifications GROUP BY state").fetchall():
                counts[r["state"]] = int(r["cnt"])

            for r in conn.execute(
                "SELECT state, COUNT(*) AS cnt FROM notifications WHERE created_at >= ? GROUP BY state",
                (cutoff_24h,),
            ).fetchall():
                counts_24h[r["state"]] = int(r["cnt"])

            top_kinds = [
                {"kind": r["kind"], "count": int(r["cnt"])}
                for r in conn.execute(
                    "SELECT kind, COUNT(*) AS cnt FROM notifications GROUP BY kind ORDER BY cnt DESC, kind ASC LIMIT 12"
                ).fetchall()
            ]
            channel_summary = [
                {"target": r["target"], "count": int(r["cnt"])}
                for r in conn.execute(
                    "SELECT target, COUNT(*) AS cnt FROM notifications GROUP BY target ORDER BY cnt DESC, target ASC"
                ).fetchall()
            ]
            unknown_notifications = [
                _format_notification_row(r)
                for r in conn.execute(
                    "SELECT * FROM notifications WHERE state='unknown' ORDER BY id ASC LIMIT 50"
                ).fetchall()
            ]
            pending_notifications = [
                _format_notification_row(r)
                for r in conn.execute(
                    "SELECT * FROM notifications WHERE state='pending' ORDER BY id ASC LIMIT 50"
                ).fetchall()
            ]
        finally:
            conn.close()

    inspector = service_inspector or (lambda: inspect_systemd_units(force_refresh=force_refresh))
    services = inspector()
    gateway = (gateway_reader or read_gateway_state)()

    service_map = {item["unit"]: item for item in services}
    notify_unit = service_map.get("hermes-notify.service")
    gateway_unit = service_map.get("hermes-gateway.service")
    discord_state = (gateway or {}).get("discord", {}).get("state", "unknown")

    issues: list[str] = []
    if not delivery_enabled:
        if drop_when_paused:
            issues.append("Discord 발송이 일시 중지되어 있으며, 새 알림은 pending으로 쌓지 않고 버립니다.")
        else:
            issues.append("Discord 발송이 일시 중지되어 있습니다. 새 알림은 pending으로 보관됩니다.")
    if notify_unit and notify_unit.get("active_state") != "active":
        issues.append(f"hermes-notify.service가 실행 중이 아닙니다 ({notify_unit.get('active_state')}).")
    if delivery_enabled and gateway_unit and gateway_unit.get("active_state") != "active":
        issues.append(f"hermes-gateway.service가 중지되어 있어 Discord 발송이 실패할 수 있습니다 ({gateway_unit.get('active_state')}).")
    elif delivery_enabled and gateway is not None and discord_state != "connected":
        issues.append(f"Hermes Discord 연결 상태가 connected가 아닙니다 ({discord_state}).")
    if counts.get("unknown", 0) > 0:
        issues.append(f"수동 확인이 필요한 unknown 알림이 {counts['unknown']}건 있습니다.")

    if notify_unit and notify_unit.get("active_state") not in ("active", "unknown"):
        overall = "down"
    elif not delivery_enabled:
        overall = "paused"
    elif issues:
        overall = "attention"
    else:
        overall = "ok"

    return {
        "overall": overall,
        "issues": issues,
        "state_dir": str(state_dir),
        "config": {
            "repo": cfg.get("repo"),
            "default_target": cfg.get("default_target"),
            "delivery_enabled": delivery_enabled,
            "drop_when_paused": drop_when_paused,
            "enable_ci_watch": enable_ci_watch,
            "enable_work_tracker": enable_work_tracker,
            "routes_count": len(routes),
        },
        "ci_watch_cursor": cursor,
        "counts": counts,
        "counts_24h": counts_24h,
        "top_kinds": top_kinds,
        "channel_summary": channel_summary,
        "gateway": gateway,
        "services": services,
        "unknown_notifications": unknown_notifications,
        "pending_notifications": pending_notifications,
        "generated_at": utc_now(),
    }


def load_notifications(
    state_dir: Path,
    *,
    state: str | None = None,
    kind: str | None = None,
    target: str | None = None,
    pr: int | None = None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Query filtered outbox notifications with total count and pagination."""
    conn = open_ro_db(state_dir)
    if conn is None:
        return {"total": 0, "limit": limit, "offset": offset, "items": []}

    clauses: list[str] = []
    params: list[Any] = []
    if state and state != "all":
        clauses.append("state = ?")
        params.append(state.strip())
    if kind:
        clauses.append("kind = ?")
        params.append(kind.strip())
    if target:
        clauses.append("target = ?")
        params.append(target.strip())
    if pr is not None:
        clauses.append("pr_number = ?")
        params.append(pr)
    if q and q.strip():
        like = f"%{q.strip()}%"
        clauses.append("(dedupe_key LIKE ? OR ticket LIKE ? OR rendered_text LIKE ? OR reason LIKE ?)")
        params.extend([like, like, like, like])

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    try:
        total_row = conn.execute(f"SELECT COUNT(*) AS cnt FROM notifications {where_sql}", params).fetchone()
        total = int(total_row["cnt"]) if total_row else 0
        rows = conn.execute(
            f"SELECT * FROM notifications {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        items = [_format_notification_row(r) for r in rows]
        return {"total": total, "limit": limit, "offset": offset, "items": items}
    finally:
        conn.close()


def load_journal_logs(unit: str = "hermes-notify.service", lines: int = 80) -> dict[str, Any]:
    """Fetch recent systemd user journal lines for an allowlisted unit."""
    meta = MANAGED_UNIT_MAP.get(unit)
    if meta is None:
        raise ValueError(f"unit is not in allowlist: {unit}")
    bounded = max(1, min(int(lines), 200))
    if sys.platform != "linux" or not shutil.which("journalctl"):
        return {"unit": unit, "lines": bounded, "text": "", "unavailable": True}

    unit_args = ["-u", unit]
    if meta["kind"] == "timer":
        unit_args.extend(["-u", unit[:-6] + ".service"])
    try:
        proc = subprocess.run(
            ["journalctl", "--user", *unit_args, "-n", str(bounded), "--no-pager", "--output=short-iso"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"journalctl failed: {exc}") from exc

    text = proc.stdout if proc.returncode == 0 else (proc.stderr or proc.stdout)
    return {"unit": unit, "lines": bounded, "text": text.strip(), "unavailable": False}
