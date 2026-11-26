"""Reproducible systemd user service management for hermes-notify."""

from __future__ import annotations

import argparse
import getpass
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from .cli import main as cli_main
from .db import default_state_dir, load_config
from .outbox import check_routes

OWNERSHIP_MARKER = "# managed-by: hermes-notify\n"
DEFAULT_SERVE_INTERVAL = 15


def service_name() -> str:
    """Return the managed systemd user service name."""
    return os.environ.get("HERMES_NOTIFY_SERVICE_NAME", "hermes-notify.service")


def unit_dir() -> Path:
    """Return the systemd user unit directory."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "systemd/user"


def unit_path() -> Path:
    """Return the path to the owned systemd user unit file."""
    return unit_dir() / service_name()


def escape_systemd(value: str) -> str:
    """Quote and escape a value for a systemd unit assignment."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def resolve_cli_executable() -> str:
    """Locate the installed hermes-notify executable on PATH."""
    found = shutil.which("hermes-notify")
    if not found:
        raise ValueError("hermes-notify not found on PATH; run just sync")
    return found


def resolve_runtime() -> dict[str, str]:
    """Resolve CLI and tool directories so systemd child processes find them on PATH."""
    cli = resolve_cli_executable()
    dirs: list[str] = [str(Path(cli).parent)]
    for tool in ("hermes", "cubrid-ci-watch", "work-tracker"):
        found = shutil.which(tool)
        if found:
            parent = str(Path(found).parent)
            if parent not in dirs:
                dirs.append(parent)
    for entry in os.defpath.split(os.pathsep):
        if entry and entry not in dirs:
            dirs.append(entry)
    return {
        "cli": cli,
        "path": os.pathsep.join(dirs),
    }


def render_unit(
    *,
    cli: str,
    state_dir: Path,
    interval: int,
    path_env: str,
) -> str:
    """Render the systemd --user unit file contents."""
    exec_parts = [cli, "--state-dir", str(state_dir), "serve", "--interval", str(interval)]
    exec_start = " ".join(escape_systemd(part) for part in exec_parts)
    return (
        f"{OWNERSHIP_MARKER}"
        "[Unit]\n"
        "Description=Hermes Shared Discord Outbox & CI Watch Notifier\n"
        "After=network-online.target cubrid-ci-watch.service\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={exec_start}\n"
        f"Environment={escape_systemd('PATH=' + path_env)}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        "KillSignal=SIGTERM\n"
        "TimeoutStopSec=15\n"
        "StandardOutput=journal\n"
        "StandardError=journal\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def ensure_owned(path: Path) -> None:
    """Ensure the unit file is not a symlink or foreign unit."""
    if path.is_symlink():
        raise ValueError(f"refusing symlink service unit: {path}")
    if path.exists() and not path.read_text(encoding="utf-8").startswith(OWNERSHIP_MARKER):
        raise ValueError(f"foreign service unit at {path}; inspect before replacing")


def atomic_write(path: Path, text: str) -> None:
    """Atomically write unit file with 0600 permissions."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".unit-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def run_cmd(argv: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run a short management command."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"{Path(argv[0]).name} unavailable or timed out") from exc
    if check and proc.returncode:
        detail = proc.stderr.strip() or proc.stdout.strip()
        suffix = f": {detail}" if detail else ""
        raise ValueError(f"{' '.join(argv)} failed ({proc.returncode}){suffix}")
    return proc


def _require_linux_systemd() -> None:
    if sys.platform != "linux":
        raise ValueError("systemd user service requires Linux")
    for tool in ("systemctl", "systemd-analyze"):
        if not shutil.which(tool):
            raise ValueError(f"missing prerequisite: {tool}")


def setup_service(*, state_dir: Path | None = None, interval: int = DEFAULT_SERVE_INTERVAL) -> Path:
    """Validate, install, and reload the hermes-notify systemd user unit."""
    _require_linux_systemd()
    if interval <= 0:
        raise ValueError("--interval must be positive")
    runtime = resolve_runtime()
    resolved_state = (state_dir or default_state_dir()).expanduser().resolve()
    target = unit_path()
    ensure_owned(target)
    body = render_unit(
        cli=runtime["cli"],
        state_dir=resolved_state,
        interval=interval,
        path_env=runtime["path"],
    )
    with tempfile.TemporaryDirectory(prefix="hermes-notify-unit-") as tmpdir:
        staged = Path(tmpdir) / service_name()
        staged.write_text(body, encoding="utf-8")
        run_cmd(["systemd-analyze", "--user", "verify", str(staged)])
    if not target.exists() or target.read_text(encoding="utf-8") != body:
        atomic_write(target, body)
    run_cmd(["systemctl", "--user", "daemon-reload"])
    print(f"Configured {target}. Start with: just up")
    return target


def lifecycle(action: str) -> None:
    """Start, stop, or restart the managed systemd user service."""
    _require_linux_systemd()
    target = unit_path()
    if not target.exists():
        raise ValueError(f"service unit missing ({target}); run just setup")
    ensure_owned(target)
    name = service_name()
    verb = {"up": "start", "down": "stop", "restart": "restart"}[action]
    run_cmd(["systemctl", "--user", verb, name])
    if action in ("up", "restart"):
        state = run_cmd(
            ["systemctl", "--user", "show", name, "--property=ActiveState", "--value"]
        ).stdout.strip()
        if state != "active":
            raise ValueError(f"{name} did not become active ({state}); inspect with just logs")
    print(f"{action} completed ({name})")


def show_status(*, state_dir: Path | None = None) -> int:
    """Print systemd service status followed by hermes-notify status."""
    name = service_name()
    target = unit_path()
    if sys.platform == "linux" and shutil.which("systemctl"):
        if not target.exists():
            print(f"service: not configured ({target})")
        else:
            proc = run_cmd(
                [
                    "systemctl",
                    "--user",
                    "show",
                    name,
                    "--property=LoadState,ActiveState,SubState,UnitFileState,MainPID",
                ],
                check=False,
            )
            if proc.returncode:
                print(f"service: unavailable ({name})")
            else:
                props = dict(
                    line.split("=", 1)
                    for line in proc.stdout.splitlines()
                    if "=" in line
                )
                print(
                    f"service: {name} active={props.get('ActiveState', 'unknown')}/"
                    f"{props.get('SubState', 'unknown')} "
                    f"enabled={props.get('UnitFileState', 'unknown')} "
                    f"pid={props.get('MainPID', '0')}"
                )
    cli_args = ["--state-dir", str(state_dir)] if state_dir else []
    return cli_main([*cli_args, "status"])


def run_doctor(*, state_dir: Path | None = None) -> int:
    """Verify CLI, dependent tools, initialized state, Discord routes, and systemd unit."""
    ok = True

    def check(label: str, fn, remedy: str) -> str | None:
        nonlocal ok
        try:
            detail = fn()
            suffix = f" ({detail})" if detail else ""
            print(f"ok {label}{suffix}")
            return detail
        except (ValueError, RuntimeError, OSError) as exc:
            ok = False
            print(f"ERROR {label}: {exc}. {remedy}")
            return None

    def check_cli() -> str:
        exe = resolve_cli_executable()
        ver = run_cmd([exe, "--version"]).stdout.strip()
        return f"{exe} [{ver}]"

    def check_tool(name: str, version_arg: str | None = "--version") -> str:
        found = shutil.which(name)
        if not found:
            raise ValueError(f"{name} missing from PATH")
        if version_arg:
            ver = run_cmd([found, version_arg]).stdout.strip().splitlines()[0]
            return f"{found} [{ver}]"
        return found

    resolved_state = (state_dir or default_state_dir()).expanduser().resolve()
    loaded_cfg: dict | None = None

    def check_state() -> str:
        nonlocal loaded_cfg
        loaded_cfg = load_config(resolved_state)
        return f"{resolved_state} (default_target={loaded_cfg.get('default_target')}, routes={len(loaded_cfg.get('routes') or {})})"

    def check_discord_routes() -> str:
        assert loaded_cfg is not None
        res = check_routes(loaded_cfg)
        if not res["ok"]:
            missing = ", ".join(f"{r['route']}={r['target']}" for r in res["missing"])
            raise ValueError(f"missing Discord target(s): {missing}")
        return f"{len(res['checked'])} target(s) verified"

    check("hermes-notify CLI", check_cli, "Run just sync")
    check("hermes CLI", lambda: check_tool("hermes"), "Install Hermes CLI on PATH")
    check("cubrid-ci-watch CLI", lambda: check_tool("cubrid-ci-watch"), "Install cubrid-ci-watch")
    check("work-tracker CLI", lambda: check_tool("work-tracker"), "Install work-tracker on PATH")
    check("state_dir", check_state, "Run hermes-notify init --default-target discord:#general")
    if loaded_cfg is not None:
        check("Discord routes", check_discord_routes, "Create missing channels or update routes with hermes-notify route set")

    target = unit_path()
    name = service_name()
    if not target.exists():
        print(f"NOTE service unit not set up yet ({target}); run just setup")
    else:
        def check_unit() -> str:
            ensure_owned(target)
            props = dict(
                line.split("=", 1)
                for line in run_cmd(
                    ["systemctl", "--user", "show", name, "--property=LoadState,ActiveState,UnitFileState"]
                ).stdout.splitlines()
                if "=" in line
            )
            if props.get("LoadState") != "loaded":
                raise ValueError(f"LoadState={props.get('LoadState', 'unknown')}")
            return f"active={props.get('ActiveState')} enabled={props.get('UnitFileState')}"

        check("systemd user unit", check_unit, "Run just setup")

    return 0 if ok else 1


def autostart(mode: str) -> None:
    """Enable or disable boot autostart for the managed systemd user service."""
    _require_linux_systemd()
    target = unit_path()
    if not target.exists():
        raise ValueError(f"service unit missing ({target}); run just setup")
    ensure_owned(target)
    name = service_name()
    if mode == "enable":
        linger = run_cmd(
            ["loginctl", "show-user", str(os.getuid()), "--property=Linger", "--value"]
        ).stdout.strip()
        if linger != "yes":
            raise ValueError(
                f"boot autostart requires user linger; run loginctl enable-linger {getpass.getuser()}"
            )
    run_cmd(["systemctl", "--user", mode, name])
    print(f"autostart {mode} completed ({name})")


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `python3 -m hermes_notify.service`."""
    parser = argparse.ArgumentParser(description="Manage hermes-notify systemd user service.")
    sub = parser.add_subparsers(dest="action", required=True)

    setup_p = sub.add_parser("setup")
    setup_p.add_argument("--state-dir", type=Path, default=None)
    setup_p.add_argument("--interval", type=int, default=DEFAULT_SERVE_INTERVAL)

    for act in ("up", "down", "restart", "logs"):
        sub.add_parser(act)

    status_p = sub.add_parser("status")
    status_p.add_argument("--state-dir", type=Path, default=None)

    doctor_p = sub.add_parser("doctor")
    doctor_p.add_argument("--state-dir", type=Path, default=None)

    serve_p = sub.add_parser("serve")
    serve_p.add_argument("--state-dir", type=Path, default=None)
    serve_p.add_argument("--interval", type=int, default=DEFAULT_SERVE_INTERVAL)

    auto_p = sub.add_parser("autostart")
    auto_p.add_argument("mode", choices=("enable", "disable"))

    args = parser.parse_args(argv)
    try:
        if args.action == "setup":
            setup_service(state_dir=args.state_dir, interval=args.interval)
            return 0
        if args.action in ("up", "down", "restart"):
            lifecycle(args.action)
            return 0
        if args.action == "status":
            return show_status(state_dir=args.state_dir)
        if args.action == "doctor":
            return run_doctor(state_dir=args.state_dir)
        if args.action == "logs":
            _require_linux_systemd()
            os.execvp(
                "journalctl",
                ["journalctl", "--user", "-u", service_name(), "-n", "100", "-f"],
            )
        if args.action == "serve":
            cli_args = []
            if args.state_dir:
                cli_args += ["--state-dir", str(args.state_dir)]
            cli_args += ["serve", "--interval", str(args.interval)]
            return cli_main(cli_args)
        if args.action == "autostart":
            autostart(args.mode)
            return 0
        return 2
    except ValueError as exc:
        print(f"hermes-notify service: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
