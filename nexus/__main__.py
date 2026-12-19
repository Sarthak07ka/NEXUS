"""CLI entrypoint for running the local NEXUS MVP server (`python3 -m nexus`)."""

from __future__ import annotations

import argparse
import sys

from .models import ExecutionPolicy, default_db_path
from .server import create_server, validate_loopback_host


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m nexus",
        description="Run the local-first NEXUS multi-provider orchestration server (loopback only).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback bind host only (127.0.0.1, localhost, or ::1). Default: 127.0.0.1",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="TCP port to listen on (default: 8765; use 0 for an ephemeral port).",
    )
    parser.add_argument(
        "--db",
        default=str(default_db_path()),
        help=(
            "Path to the local SQLite database file. Default uses the standard local user "
            "application-data directory (macOS Application Support, XDG_DATA_HOME / "
            "~/.local/share on Linux, LOCALAPPDATA on Windows). Existing relative data/ "
            "files are never moved or deleted."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="Default per-provider timeout in seconds (default: 60).",
    )
    parser.add_argument(
        "--enable-live-providers",
        action="store_true",
        help=(
            "Explicit opt-in to allow invoking locally installed CLI providers whose cost "
            "policy is unknown or paid. Disabled by default."
        ),
    )
    parser.add_argument(
        "--allow-unverified-tool-safety",
        action="store_true",
        help=(
            "Explicit opt-in to allow invoking CLIs whose least-privilege/no-tool or sandbox "
            "behavior has not been verified locally. Fails closed by default."
        ),
    )
    parser.add_argument(
        "--max-context-messages",
        type=int,
        default=12,
        help="Maximum prior completed messages included in each normal dispatch snapshot (default: 12).",
    )
    parser.add_argument(
        "--max-context-chars",
        type=int,
        default=8000,
        help="Maximum total characters of prior completed context per normal dispatch (default: 8000).",
    )
    parser.add_argument(
        "--allow-provider",
        action="append",
        default=[],
        metavar="PROVIDER_ID",
        help=(
            "Explicitly allowlist a provider ID when --enable-live-providers is set. "
            "May be passed multiple times."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        host = validate_loopback_host(args.host)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.enable_live_providers and not args.allow_provider:
        print(
            "Warning: --enable-live-providers was passed without --allow-provider. "
            "Provide one or more --allow-provider <id> flags to restrict which live CLIs may run.",
            file=sys.stderr,
        )

    policy = ExecutionPolicy(
        allow_unknown_or_paid=bool(args.enable_live_providers),
        allow_unverified_tool_safety=bool(args.allow_unverified_tool_safety),
        allowed_providers=frozenset(p.strip().lower() for p in args.allow_provider if p.strip()),
        allow_test_adapters=False,
        default_timeout_seconds=float(args.timeout),
        max_concurrent_workers=16,
        max_context_messages=max(0, int(args.max_context_messages)),
        max_context_chars=max(0, int(args.max_context_chars)),
    )

    server = create_server(host=host, port=args.port, db_path=args.db, policy=policy)
    providers = server.orchestrator.list_providers()
    print(f"NEXUS listening on http://{server.bind_host}:{server.bind_port}/ (loopback only)")
    print(f"Database: {server.store.db_path}")
    print(f"Live unknown/paid execution enabled: {policy.allow_unknown_or_paid}")
    print(f"Unverified CLI tool/sandbox safety opt-in: {policy.allow_unverified_tool_safety}")
    print("Providers:")
    for p in providers:
        state = "enabled" if p["execution_enabled"] else f"blocked ({p['block_code']})"
        print(
            f"  - {p['display_name']} ({p['id']}): availability={p['availability']}, "
            f"cost={p['cost_policy']}, safety={p['safety_profile']} (verified={p['safety_verified']}), "
            f"auth_verified={p['auth_verified']}, execution={state}"
        )

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down NEXUS...")
    finally:
        server.orchestrator.wait_for_idle(timeout=5.0)
        server.server_close()
        server.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
