"""Token authentication helpers for `hermes-notify-web` write endpoints."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import hmac
from http.cookies import SimpleCookie
import os
from pathlib import Path
import secrets
import tempfile

AUTH_COOKIE_NAME = "hermes_notify_web_auth"


def resolve_web_token_path(env: Mapping[str, str] | None = None) -> Path:
    """Return path to the personal `hermes-notify-web` write token file."""
    env_map = env if env is not None else os.environ
    override = env_map.get("HERMES_NOTIFY_WEB_TOKEN_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = env_map.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "hermes-notify" / "web-token"


def load_web_token(path: Path) -> str | None:
    """Read the configured write token, returning `None` if absent or empty."""
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return raw or None


def ensure_web_token(path: Path) -> tuple[str, bool]:
    """Ensure a 0o600 write token file exists; return `(token, created)`."""
    existing = load_web_token(path)
    if existing is not None:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return existing, False

    token = secrets.token_urlsafe(24)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=".web-token.", dir=str(path.parent))
    try:
        os.chmod(fd, 0o600)
        os.write(fd, f"{token}\n".encode("utf-8"))
        os.close(fd)
        fd = -1
        os.replace(tmp_name, path)
    finally:
        if fd >= 0:
            os.close(fd)
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return token, True


def sign_auth_cookie(token: str) -> str:
    """Derive the HMAC cookie value stored in the browser."""
    return hmac.new(token.encode("utf-8"), b"hermes-notify-web-auth-v1", hashlib.sha256).hexdigest()


def verify_token(candidate: str | None, expected: str | None) -> bool:
    """Constant-time comparison of a candidate token against the configured secret."""
    if not candidate or not expected:
        return False
    return hmac.compare_digest(candidate.strip(), expected)


def _extract_bearer(headers: Mapping[str, str]) -> str | None:
    for key, value in headers.items():
        if key.lower() == "authorization":
            raw = value.strip()
            if raw.lower().startswith("bearer "):
                token = raw[7:].strip()
                return token or None
    return None


def _extract_cookie(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == "cookie":
            cookie: SimpleCookie[str] = SimpleCookie()
            try:
                cookie.load(value)
            except Exception:
                continue
            morsel = cookie.get(name)
            if morsel is not None and morsel.value:
                return morsel.value
    return None


def is_request_authorized(headers: Mapping[str, str], expected_token: str | None) -> bool:
    """Return True if the request carries a valid Bearer token or signed auth cookie."""
    if not expected_token:
        return False
    bearer = _extract_bearer(headers)
    if bearer and hmac.compare_digest(bearer, expected_token):
        return True
    cookie_val = _extract_cookie(headers, AUTH_COOKIE_NAME)
    if cookie_val:
        expected_sig = sign_auth_cookie(expected_token)
        if hmac.compare_digest(cookie_val, expected_sig):
            return True
    return False
