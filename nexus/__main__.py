"""CLI entrypoint for running the local NEXUS MVP server (`python3 -m nexus`)."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import sys

from .adapters import build_default_registry
from .apple_local import AppleLocalBuildError, build_apple_local_adapter
from .models import ExecutionPolicy, LIVE_EXECUTION_DISABLED_REASON, default_db_path
from .server import NexusHTTPServer, create_server, validate_loopback_host

REMOVED_LIVE_OVERRIDE_FLAGS = (
    "--enable-live-providers",
    "--allow-unverified-tool-safety",
    "--allow-provider",
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m nexus",
        allow_abbrev=False,
        description=(
            "Run the local-first NEXUS multi-provider orchestration server (loopback only). "
            "External provider execution is hard-disabled in this prototype."
        ),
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
        "--enable-apple-local",
        action="store_true",
        help="Build the bundled Swift helper and opt in to Apple on-device assignments.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    for token in raw_argv:
        flag = token.split("=", 1)[0]
        if flag in REMOVED_LIVE_OVERRIDE_FLAGS:
            print(
                f"Error: flag '{flag}' is rejected and disabled in this prototype. "
                f"{LIVE_EXECUTION_DISABLED_REASON}",
                file=sys.stderr,
            )
            return 2

    parser = build_parser()
    args = parser.parse_args(raw_argv)

    try:
        host = validate_loopback_host(args.host)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    policy = ExecutionPolicy(
        allow_unknown_or_paid=False,
        allow_unverified_tool_safety=False,
        allowed_providers=frozenset(),
        allow_test_adapters=False,
        default_timeout_seconds=float(args.timeout),
        max_concurrent_workers=16,
        max_context_messages=max(0, int(args.max_context_messages)),
        max_context_chars=max(0, int(args.max_context_chars)),
    )

    registry = build_default_registry()
    with ExitStack() as resources:
        if args.enable_apple_local:
            try:
                registry.register(resources.enter_context(build_apple_local_adapter()))
            except AppleLocalBuildError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2
        server = create_server(host=host, port=args.port, db_path=args.db, registry=registry, policy=policy)
        return serve(server)


def serve(server: NexusHTTPServer) -> int:
    providers = server.orchestrator.list_providers()
    print(f"NEXUS listening on http://{server.bind_host}:{server.bind_port}/ (loopback only)")
    print(f"Database: {server.store.db_path}")
    print("External provider execution: HARD-DISABLED (no-overage cost & tool/workspace safety unverified)")
    print("Providers (readiness):")
    for p in providers:
        readiness = p.get("readiness") or {}
        overall = readiness.get("overall_status", "not_ready")
        state = "blocked" if not p["execution_enabled"] else "enabled"
        print(
            f"  - {p['display_name']} ({p['id']}): readiness={overall}, ready={readiness.get('ready', False)}, "
            f"availability={p['availability']}, execution={state} ({p['block_code']})"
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
