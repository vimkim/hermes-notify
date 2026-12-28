"""SQLite schema, config, locking, routing, and validation helpers for hermes-notify."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Iterator

DEFAULT_REPO = "CUBRID/cubrid"
DEFAULT_TARGET = "discord:#general"
SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
KIND_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    pr_number INTEGER,
    head_sha TEXT NOT NULL DEFAULT '',
    ticket TEXT NOT NULL DEFAULT '',
    action_code TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    rendered_text TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    sent_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_notifications_state
    ON notifications(state, id);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def utc_now() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_state_dir() -> Path:
    """Resolve the default state directory from XDG_STATE_HOME."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base).expanduser() / "hermes-notify"


def validate_kind(value: str) -> str:
    """Validate and normalize a notification kind slug."""
    cleaned = (value or "").strip().lower()
    if not KIND_RE.fullmatch(cleaned):
        raise ValueError(f"invalid notification kind {value!r}; expected lowercase slug")
    return cleaned


def validate_sha(value: str, *, required: bool = False) -> str:
    """Validate and normalize a 40-character hexadecimal Git SHA."""
    cleaned = (value or "").strip().lower()
    if not cleaned:
        if required:
            raise ValueError("head_sha is required")
        return ""
    if not SHA_RE.fullmatch(cleaned):
        raise ValueError(f"invalid 40-char head_sha: {value!r}")
    return cleaned


def validate_positive_int(value: int | str | None, label: str) -> int:
    """Validate a positive integer argument."""
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a positive integer") from exc
    if parsed <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return parsed


def atomic_write(path: Path, content: str, mode: int = 0o600) -> None:
    """Atomically write text to path with restrictive permissions."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-hermes-notify-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


@contextmanager
def exclusive_lock(state_dir: Path, name: str, *, blocking: bool = False) -> Iterator[None]:
    """Acquire an exclusive flock on state_dir/<name>.lock."""
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = state_dir / f"{name}.lock"
    handle = open(lock_path, "a", encoding="utf-8")
    flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        try:
            fcntl.flock(handle.fileno(), flags)
        except BlockingIOError as exc:
            raise RuntimeError(f"{name} is already running") from exc
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def config_path(state_dir: Path) -> Path:
    """Return path to config.json inside state_dir."""
    return state_dir / "config.json"


def db_path(state_dir: Path) -> Path:
    """Return path to notify.sqlite3 inside state_dir."""
    return state_dir / "notify.sqlite3"


def connect_db(state_dir: Path, *, manual_transactions: bool = False) -> sqlite3.Connection:
    """Open notify.sqlite3 with WAL mode, busy timeout, and Row factory."""
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    isolation = None if manual_transactions else ""
    conn = sqlite3.connect(
        db_path(state_dir),
        timeout=10.0,
        isolation_level=isolation,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create tables and indexes if they do not exist."""
    conn.executescript(SCHEMA_SQL)


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    """Read a persisted key/value metadata entry."""
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row is not None else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Persist a key/value metadata entry."""
    with conn:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def resolve_hermes_bin(cfg: dict) -> str:
    """Resolve the hermes executable from environment override or config."""
    return os.environ.get("HERMES_NOTIFY_HERMES") or cfg.get("hermes_bin") or "hermes"


def resolve_ci_watch_bin(cfg: dict) -> str:
    """Resolve the cubrid-ci-watch executable from environment override or config."""
    return os.environ.get("HERMES_NOTIFY_CI_WATCH") or cfg.get("ci_watch_bin") or "cubrid-ci-watch"


def resolve_work_tracker_bin(cfg: dict) -> str:
    """Resolve the work-tracker executable from environment override or config."""
    return os.environ.get("HERMES_NOTIFY_WORK_TRACKER") or cfg.get("work_tracker_bin") or "work-tracker"


def resolve_target(cfg: dict, *, kind: str, explicit_target: str | None = None) -> str:
    """Resolve delivery target from explicit override, env, kind route, or default_target."""
    routes = cfg.get("routes") if isinstance(cfg.get("routes"), dict) else {}
    target = (
        explicit_target
        or os.environ.get("HERMES_NOTIFY_TARGET")
        or routes.get(kind)
        or cfg.get("default_target")
        or DEFAULT_TARGET
    ).strip()
    if not target:
        raise ValueError("delivery target must not be empty")
    return target


def _normalize_routes(raw: dict[str, str] | None) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for k, v in (raw or {}).items():
        clean_k = validate_kind(k)
        clean_v = (v or "").strip()
        if not clean_v:
            raise ValueError(f"route target for {clean_k!r} must not be empty")
        normalized[clean_k] = clean_v
    return normalized


def init_state(
    state_dir: Path,
    *,
    default_target: str | None = None,
    routes: dict[str, str] | None = None,
    replace_routes: bool = False,
    hermes_bin: str | None = None,
    ci_watch_bin: str | None = None,
    work_tracker_bin: str | None = None,
    repo: str | None = None,
    delivery_enabled: bool | None = None,
    drop_when_paused: bool | None = None,
    enable_ci_watch: bool | None = None,
    enable_work_tracker: bool | None = None,
    ci_watch_cursor: int | None = None,
) -> dict:
    """Initialize or idempotently update config.json and notify.sqlite3."""
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state_dir, 0o700)
    cfg_file = config_path(state_dir)
    if cfg_file.exists():
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            raise ValueError("corrupted config.json")
    else:
        cfg = {
            "schema_version": 1,
            "repo": DEFAULT_REPO,
            "default_target": DEFAULT_TARGET,
            "routes": {},
            "hermes_bin": "hermes",
            "ci_watch_bin": "cubrid-ci-watch",
            "work_tracker_bin": "work-tracker",
            "delivery_enabled": True,
            "drop_when_paused": False,
            "enable_ci_watch": True,
            "enable_work_tracker": True,
        }

    cfg.setdefault("schema_version", 1)
    cfg.setdefault("repo", DEFAULT_REPO)
    cfg.setdefault("default_target", DEFAULT_TARGET)
    cfg.setdefault("routes", {})
    if not isinstance(cfg["routes"], dict):
        raise ValueError("corrupted routes in config.json")
    cfg.setdefault("hermes_bin", "hermes")
    cfg.setdefault("ci_watch_bin", "cubrid-ci-watch")
    cfg.setdefault("work_tracker_bin", "work-tracker")
    cfg.setdefault("delivery_enabled", True)
    cfg.setdefault("drop_when_paused", False)
    cfg.setdefault("enable_ci_watch", True)
    cfg.setdefault("enable_work_tracker", True)

    if default_target is not None:
        cleaned = default_target.strip()
        if not cleaned:
            raise ValueError("default_target must not be empty")
        cfg["default_target"] = cleaned
    if repo is not None:
        cleaned_repo = repo.strip()
        if "/" not in cleaned_repo:
            raise ValueError("repo must look like owner/name")
        cfg["repo"] = cleaned_repo
    if hermes_bin is not None:
        cfg["hermes_bin"] = hermes_bin.strip() or "hermes"
    if ci_watch_bin is not None:
        cfg["ci_watch_bin"] = ci_watch_bin.strip() or "cubrid-ci-watch"
    if work_tracker_bin is not None:
        cfg["work_tracker_bin"] = work_tracker_bin.strip() or "work-tracker"
    if delivery_enabled is not None:
        cfg["delivery_enabled"] = bool(delivery_enabled)
    if drop_when_paused is not None:
        cfg["drop_when_paused"] = bool(drop_when_paused)
    if enable_ci_watch is not None:
        cfg["enable_ci_watch"] = bool(enable_ci_watch)
    if enable_work_tracker is not None:
        cfg["enable_work_tracker"] = bool(enable_work_tracker)

    if routes is not None:
        normalized = _normalize_routes(routes)
        if replace_routes:
            cfg["routes"] = normalized
        else:
            existing = _normalize_routes(cfg.get("routes"))
            existing.update(normalized)
            cfg["routes"] = existing

    if ci_watch_cursor is not None and ci_watch_cursor < 0:
        raise ValueError("ci_watch_cursor must be non-negative")

    save_config(state_dir, cfg)
    conn = connect_db(state_dir)
    try:
        ensure_schema(conn)
        if ci_watch_cursor is not None:
            set_meta(conn, "ci_watch_cursor", str(ci_watch_cursor))
    finally:
        conn.close()
    return cfg


def load_config(state_dir: Path) -> dict:
    """Load initialized config.json and ensure schema exists."""
    cfg_file = config_path(state_dir)
    if not cfg_file.exists():
        raise ValueError(f"state directory is not initialized: {state_dir} (run 'hermes-notify init' first)")
    cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError("invalid config.json")
    return cfg


def save_config(state_dir: Path, cfg: dict) -> None:
    """Atomically persist config.json with 0600 permissions."""
    atomic_write(config_path(state_dir), json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", mode=0o600)


def set_route(state_dir: Path, kind: str, target: str) -> dict:
    """Set or update one kind->target route in config.json."""
    clean_kind = validate_kind(kind)
    clean_target = (target or "").strip()
    if not clean_target:
        raise ValueError("target must not be empty")
    cfg = load_config(state_dir)
    routes = dict(cfg.get("routes") or {})
    routes[clean_kind] = clean_target
    cfg["routes"] = routes
    save_config(state_dir, cfg)
    return cfg


def unset_route(state_dir: Path, kind: str) -> tuple[dict, bool]:
    """Remove one kind->target route from config.json."""
    clean_kind = validate_kind(kind)
    cfg = load_config(state_dir)
    routes = dict(cfg.get("routes") or {})
    removed = clean_kind in routes
    routes.pop(clean_kind, None)
    cfg["routes"] = routes
    save_config(state_dir, cfg)
    return cfg, removed


def update_settings(
    state_dir: Path,
    *,
    default_target: str | None = None,
    delivery_enabled: bool | None = None,
    drop_when_paused: bool | None = None,
    enable_ci_watch: bool | None = None,
    enable_work_tracker: bool | None = None,
) -> dict:
    """Update runtime settings in config.json without modifying routes."""
    cfg = load_config(state_dir)
    if default_target is not None:
        cleaned = default_target.strip()
        if not cleaned:
            raise ValueError("default_target must not be empty")
        cfg["default_target"] = cleaned
    if delivery_enabled is not None:
        cfg["delivery_enabled"] = bool(delivery_enabled)
    if drop_when_paused is not None:
        cfg["drop_when_paused"] = bool(drop_when_paused)
    if enable_ci_watch is not None:
        cfg["enable_ci_watch"] = bool(enable_ci_watch)
    if enable_work_tracker is not None:
        cfg["enable_work_tracker"] = bool(enable_work_tracker)
    save_config(state_dir, cfg)
    return cfg
