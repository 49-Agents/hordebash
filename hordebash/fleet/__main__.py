"""Command line entry point for the Hordebash fleet server."""

from __future__ import annotations

import argparse
import sys

from . import owner
from .errors import FleetError
from .publisher import DEFAULT_INTERVAL_S, run_forever, run_once
from .usage import Reader
from .forwarder import DEFAULT_MCP_URL, forward, validate_loopback_url
from .server import DEFAULT_DB_PATH, DEFAULT_HOST, DEFAULT_PORT, LOOPBACK_HOSTS, serve
from .viewer import DEFAULT_VIEW_HOST, DEFAULT_VIEW_PORT, view


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hordebash fleet", description="Hordebash fleet services"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    serve_parser = subparsers.add_parser("serve", help="serve the fleet MCP endpoint")
    serve_parser.add_argument(
        "--db",
        default=DEFAULT_DB_PATH,
        help="path to the fleet SQLite store",
    )
    serve_parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help="loopback address to bind (127.0.0.1 or ::1)",
    )
    serve_parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help="port to bind",
    )
    serve_parser.add_argument("--no-supervisor", action="store_true", help="do not launch or supervise sessions")

    demo_parser = subparsers.add_parser(
        "demo", help="show the fleet page with made-up data (no account or AI client needed)"
    )
    demo_parser.add_argument("--fleet", default="launch", choices=("launch", "fictional", "large", "stale"),
                             help="which made-up fleet to show")
    demo_parser.add_argument("--host", default=DEFAULT_VIEW_HOST, help="loopback address to bind (127.0.0.1 or ::1)")
    demo_parser.add_argument("--port", type=int, default=DEFAULT_VIEW_PORT, help="port to bind")

    view_parser = subparsers.add_parser(
        "view", help="serve the read-only fleet web viewer"
    )
    view_parser.add_argument(
        "--snapshot-dir",
        required=True,
        help="directory containing published snapshot.json",
    )
    view_parser.add_argument(
        "--host",
        default=DEFAULT_VIEW_HOST,
        help="loopback address to bind (127.0.0.1 or ::1)",
    )
    view_parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_VIEW_PORT,
        help="port to bind",
    )

    publish_parser = subparsers.add_parser(
        "publish", help="publish safe fleet snapshots from the fleet store"
    )
    publish_parser.add_argument(
        "--db",
        default=DEFAULT_DB_PATH,
        help="path to the fleet SQLite store",
    )
    publish_parser.add_argument(
        "--out",
        required=True,
        help="output directory for published snapshot.json",
    )
    publish_parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_S,
        help="publish interval in seconds",
    )
    publish_parser.add_argument(
        "--show-emails",
        action="store_true",
        help="show each account's login email on the page (off by default; the page may be shared)",
    )
    publish_parser.add_argument(
        "--once",
        action="store_true",
        help="publish one snapshot and exit",
    )
    forward_parser = subparsers.add_parser(
        "forward", help="forward stdio MCP to the fleet server"
    )
    forward_parser.add_argument(
        "--binding",
        required=True,
        help="binding ID for this session attempt",
    )
    forward_parser.add_argument(
        "--secret-file",
        required=True,
        help="path to the 0600 binding secret file",
    )
    forward_parser.add_argument(
        "--url",
        default=DEFAULT_MCP_URL,
        help="loopback fleet MCP URL",
    )
    owner.add_manager_subparser(subparsers)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command not in ("serve", "view", "demo", "publish", "forward", "manager"):
        parser.error(f"unknown command: {args.command}")
    if args.command in ("serve", "view", "demo") and args.host not in LOOPBACK_HOSTS:
        print(
            "hordebash.fleet: host must be a loopback address (127.0.0.1 or ::1)",
            file=sys.stderr,
        )
        return 2
    if args.command == "forward":
        try:
            validate_loopback_url(args.url)
        except ValueError as exc:
            print(f"hordebash.fleet: {exc}", file=sys.stderr)
            return 2
    try:
        if args.command == "serve":
            serve(args.db, args.host, args.port, supervise=not args.no_supervisor)
        elif args.command == "view":
            view(args.snapshot_dir, args.host, args.port)
        elif args.command == "demo":
            from .demo import run_demo
            run_demo(args.fleet, args.host, args.port)
        elif args.command == "forward":
            forward(binding_id=args.binding, secret_file=args.secret_file, url=args.url)
        elif args.command == "manager":
            return owner.run_manager_command(args)
        else:
            if args.once:
                run_once(args.db, args.out)
            else:
                run_forever(args.db, args.out, interval=args.interval, reader=Reader(), show_emails=args.show_emails)
    except KeyboardInterrupt:
        return 130
    except (FleetError, OSError, RuntimeError, ValueError) as exc:
        print(f"hordebash.fleet: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
