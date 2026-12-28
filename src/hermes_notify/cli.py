"""CLI interface for hermes-notify."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from . import __version__
from .ci_watch import serve_notify, tick_ci_watch
from .db import (
    connect_db,
    default_state_dir,
    ensure_schema,
    get_meta,
    init_state,
    load_config,
    set_route,
    unset_route,
)
from .outbox import (
    check_routes,
    dismiss_all_pending,
    dismiss_notification,
    enqueue_notification,
    flush_outbox,
    resolve_notification,
)


def _emit_output(data: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, (dict, list)):
                print(f"{key}: {json.dumps(value, ensure_ascii=False)}")
            else:
                print(f"{key}: {value}")
    elif isinstance(data, list):
        for item in data:
            print(json.dumps(item, ensure_ascii=False))
    else:
        print(str(data))


def _parse_json_object(raw: str | None, label: str) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} must be valid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} must be a JSON object")
    return parsed


def _parse_route_pairs(items: list[str] | None) -> dict[str, str] | None:
    if items is None:
        return None
    routes: dict[str, str] = {}
    for raw in items:
        key, sep, target = raw.partition("=")
        if not sep:
            raise ValueError(f"invalid --route {raw!r}; expected KIND=TARGET")
        routes[key] = target
    return routes


def build_parser() -> argparse.ArgumentParser:
    """Construct the hermes-notify argument parser."""
    parser = argparse.ArgumentParser(
        prog="hermes-notify",
        description="Shared Discord outbox, kind-based router, and cubrid-ci-watch notifier.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="Override state directory (default: $XDG_STATE_HOME/hermes-notify)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    # init
    p_init = sub.add_parser("init", help="Initialize or update state directory config and SQLite schema")
    p_init.add_argument("--default-target", help="Default Discord target (e.g. discord:#general)")
    p_init.add_argument("--route", action="append", default=None, help="Route KIND=TARGET (repeatable)")
    p_init.add_argument("--replace-routes", action="store_true", help="Replace existing routes instead of merging")
    p_init.add_argument("--hermes-bin", help="Path or name of hermes CLI")
    p_init.add_argument("--ci-watch-bin", help="Path or name of cubrid-ci-watch CLI")
    p_init.add_argument("--work-tracker-bin", help="Path or name of work-tracker CLI")
    p_init.add_argument("--repo", help="GitHub repository (default: CUBRID/cubrid)")
    p_init.add_argument("--ci-watch-cursor", type=int, default=None, help="Seed cubrid-ci-watch event cursor")
    deliv_group = p_init.add_mutually_exclusive_group()
    deliv_group.add_argument("--enable-delivery", dest="delivery_enabled", action="store_true", default=None)
    deliv_group.add_argument("--disable-delivery", dest="delivery_enabled", action="store_false", default=None)
    drop_group = p_init.add_mutually_exclusive_group()
    drop_group.add_argument("--drop-when-paused", dest="drop_when_paused", action="store_true", default=None)
    drop_group.add_argument("--queue-when-paused", dest="drop_when_paused", action="store_false", default=None)
    ci_group = p_init.add_mutually_exclusive_group()
    ci_group.add_argument("--enable-ci-watch", dest="enable_ci_watch", action="store_true", default=None)
    ci_group.add_argument("--disable-ci-watch", dest="enable_ci_watch", action="store_false", default=None)
    wt_group = p_init.add_mutually_exclusive_group()
    wt_group.add_argument("--enable-work-tracker", dest="enable_work_tracker", action="store_true", default=None)
    wt_group.add_argument("--disable-work-tracker", dest="enable_work_tracker", action="store_false", default=None)
    p_init.add_argument("--json", action="store_true")

    # route
    p_route = sub.add_parser("route", help="Manage and verify kind->target routes")
    route_sub = p_route.add_subparsers(dest="route_cmd", required=True, metavar="SUBCOMMAND")

    p_route_ls = route_sub.add_parser("list", help="Show default_target and kind routes")
    p_route_ls.add_argument("--json", action="store_true")

    p_route_set = route_sub.add_parser("set", help="Set target for a notification kind")
    p_route_set.add_argument("kind")
    p_route_set.add_argument("target")
    p_route_set.add_argument("--json", action="store_true")

    p_route_unset = route_sub.add_parser("unset", help="Remove route for a notification kind")
    p_route_unset.add_argument("kind")
    p_route_unset.add_argument("--json", action="store_true")

    p_route_chk = route_sub.add_parser("check", help="Check configured targets against `hermes send --list discord`")
    p_route_chk.add_argument("--json", action="store_true")

    # enqueue
    p_enq = sub.add_parser("enqueue", help="Enqueue an idempotent notification routed by kind")
    p_enq.add_argument("--dedupe-key", required=True)
    p_enq.add_argument("--kind", required=True)
    p_enq.add_argument("--title", default="")
    p_enq.add_argument("--summary", default="")
    p_enq.add_argument("--pr", type=int, default=None)
    p_enq.add_argument("--head", default="")
    p_enq.add_argument("--ticket", default="")
    p_enq.add_argument("--action-code", default="")
    p_enq.add_argument("--target", default="")
    p_enq.add_argument("--run-url", default="")
    p_enq.add_argument("--report-url", default="")
    p_enq.add_argument("--comment-url", default="")
    p_enq.add_argument("--question", default="")
    p_enq.add_argument("--cause", action="append", default=None, help="Suspected cause bullet (repeatable)")
    p_enq.add_argument("--body", default="", help="Pre-rendered message body override")
    p_enq.add_argument("--extra-json", default="", help="Optional JSON object stored in payload_json")
    p_enq.add_argument("--flush", action="store_true", help="Flush the outbox immediately after enqueueing")
    p_enq.add_argument("--json", action="store_true")

    # flush
    p_flush = sub.add_parser("flush", help="Send pending outbox notifications through hermes send")
    p_flush.add_argument("--target", default=None, help="Override delivery target")
    p_flush.add_argument("--force", action="store_true", help="Flush even when delivery_enabled is false")
    p_flush.add_argument("--json", action="store_true")

    # resolve
    p_res = sub.add_parser("resolve", help="Resolve an unknown outbox delivery after manual verification")
    p_res.add_argument("--dedupe-key", required=True)
    p_res.add_argument("--outcome", choices=("sent", "pending"), required=True)
    p_res.add_argument("--reason", required=True)
    p_res.add_argument("--reroute", action="store_true", help="Re-evaluate route target when resetting to pending")
    p_res.add_argument("--json", action="store_true")

    # dismiss
    p_dis = sub.add_parser("dismiss", help="Dismiss pending or unknown notifications without sending")
    dis_target = p_dis.add_mutually_exclusive_group(required=True)
    dis_target.add_argument("--dedupe-key", default=None)
    dis_target.add_argument("--all-pending", action="store_true")
    p_dis.add_argument("--reason", required=True)
    p_dis.add_argument("--json", action="store_true")

    # tick
    p_tick = sub.add_parser("tick", help="Poll cubrid-ci-watch events once, enqueue CI alerts, and flush outbox")
    p_tick.add_argument("--json", action="store_true")

    # serve
    p_serve = sub.add_parser("serve", help="Run tick loop continuously")
    p_serve.add_argument("--interval", type=int, default=15, help="Poll interval in seconds (default: 15)")

    # status
    p_status = sub.add_parser("status", help="Show routing config, cursor, and outbox summary")
    p_status.add_argument("--json", action="store_true")

    return parser


def _handle_route(state_dir: Path, args: argparse.Namespace) -> int:
    if args.route_cmd == "list":
        cfg = load_config(state_dir)
        _emit_output(
            {
                "default_target": cfg.get("default_target"),
                "routes": cfg.get("routes", {}),
            },
            as_json=args.json,
        )
        return 0
    if args.route_cmd == "set":
        cfg = set_route(state_dir, args.kind, args.target)
        _emit_output(
            {
                "ok": True,
                "default_target": cfg.get("default_target"),
                "routes": cfg.get("routes", {}),
            },
            as_json=args.json,
        )
        return 0
    if args.route_cmd == "unset":
        cfg, removed = unset_route(state_dir, args.kind)
        _emit_output(
            {
                "ok": True,
                "removed": removed,
                "default_target": cfg.get("default_target"),
                "routes": cfg.get("routes", {}),
            },
            as_json=args.json,
        )
        return 0
    cfg = load_config(state_dir)
    res = check_routes(cfg)
    _emit_output(res, as_json=args.json)
    return 0 if res["ok"] else 1


def _handle_status(state_dir: Path, as_json: bool) -> int:
    cfg = load_config(state_dir)
    conn = connect_db(state_dir)
    try:
        ensure_schema(conn)
        cursor_raw = get_meta(conn, "ci_watch_cursor")
        notif_counts = {
            r["state"]: r["cnt"]
            for r in conn.execute("SELECT state, COUNT(*) AS cnt FROM notifications GROUP BY state").fetchall()
        }
        unknown_notifications = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, dedupe_key, kind, target, pr_number, ticket, reason, updated_at
                  FROM notifications
                 WHERE state='unknown'
                 ORDER BY id ASC
                 LIMIT 20
                """
            ).fetchall()
        ]
        pending_notifications = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, dedupe_key, kind, target, pr_number, ticket, created_at
                  FROM notifications
                 WHERE state='pending'
                 ORDER BY id ASC
                 LIMIT 20
                """
            ).fetchall()
        ]
    finally:
        conn.close()

    payload = {
        "state_dir": str(state_dir),
        "repo": cfg.get("repo"),
        "default_target": cfg.get("default_target"),
        "routes": cfg.get("routes", {}),
        "delivery_enabled": bool(cfg.get("delivery_enabled", True)),
        "drop_when_paused": bool(cfg.get("drop_when_paused", False)),
        "enable_ci_watch": bool(cfg.get("enable_ci_watch", True)),
        "enable_work_tracker": bool(cfg.get("enable_work_tracker", True)),
        "ci_watch_cursor": int(cursor_raw) if cursor_raw is not None else None,
        "notification_counts": notif_counts,
        "unknown_notifications": unknown_notifications,
        "pending_notifications": pending_notifications,
    }
    _emit_output(payload, as_json=as_json)
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning process exit status."""
    parser = build_parser()
    args = parser.parse_args(argv)
    state_dir = (args.state_dir or default_state_dir()).expanduser().resolve()

    try:
        if args.cmd == "init":
            routes = _parse_route_pairs(args.route)
            cfg = init_state(
                state_dir,
                default_target=args.default_target,
                routes=routes,
                replace_routes=args.replace_routes,
                hermes_bin=args.hermes_bin,
                ci_watch_bin=args.ci_watch_bin,
                work_tracker_bin=args.work_tracker_bin,
                repo=args.repo,
                delivery_enabled=args.delivery_enabled,
                drop_when_paused=args.drop_when_paused,
                enable_ci_watch=args.enable_ci_watch,
                enable_work_tracker=args.enable_work_tracker,
                ci_watch_cursor=args.ci_watch_cursor,
            )
            _emit_output({"state_dir": str(state_dir), "config": cfg}, as_json=args.json)
            return 0

        if args.cmd == "route":
            return _handle_route(state_dir, args)

        if args.cmd == "enqueue":
            cfg = load_config(state_dir)
            extra_payload = _parse_json_object(args.extra_json, "extra_json")
            res = enqueue_notification(
                state_dir,
                cfg,
                dedupe_key=args.dedupe_key,
                kind=args.kind,
                title=args.title,
                summary=args.summary,
                pr_number=args.pr,
                head_sha=args.head,
                ticket=args.ticket,
                action_code=args.action_code,
                target=args.target,
                run_url=args.run_url,
                report_url=args.report_url,
                comment_url=args.comment_url,
                question=args.question,
                probable_causes=args.cause,
                body=args.body,
                extra_payload=extra_payload,
            )
            if args.flush:
                res["flush"] = flush_outbox(state_dir, cfg, target_override=args.target or None)
            _emit_output(res, as_json=args.json)
            return 0

        if args.cmd == "flush":
            cfg = load_config(state_dir)
            res = flush_outbox(state_dir, cfg, target_override=args.target, force=args.force)
            _emit_output(res, as_json=args.json)
            return 0

        if args.cmd == "resolve":
            cfg = load_config(state_dir)
            res = resolve_notification(
                state_dir,
                cfg,
                dedupe_key=args.dedupe_key,
                outcome=args.outcome,
                reason=args.reason,
                reroute=args.reroute,
            )
            _emit_output(res, as_json=args.json)
            return 0

        if args.cmd == "dismiss":
            load_config(state_dir)
            if args.all_pending:
                count = dismiss_all_pending(state_dir, reason=args.reason)
                _emit_output({"ok": True, "dismissed_count": count}, as_json=args.json)
            else:
                notif = dismiss_notification(state_dir, dedupe_key=args.dedupe_key, reason=args.reason)
                _emit_output({"ok": True, "notification": notif}, as_json=args.json)
            return 0

        if args.cmd == "tick":
            cfg = load_config(state_dir)
            res = tick_ci_watch(state_dir, cfg)
            _emit_output(res, as_json=args.json)
            return 0

        if args.cmd == "serve":
            cfg = load_config(state_dir)
            return serve_notify(state_dir, cfg, interval=args.interval)

        if args.cmd == "status":
            return _handle_status(state_dir, args.json)

        parser.error(f"unknown command: {args.cmd}")
        return 2
    except (ValueError, RuntimeError) as exc:
        print(f"hermes-notify: {exc}", file=sys.stderr)
        return 2
