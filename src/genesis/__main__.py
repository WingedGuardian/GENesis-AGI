"""Genesis standalone server entry point.

Usage:
    python -m genesis serve                  # Start with defaults
    python -m genesis serve --port 8080      # Custom port
    python -m genesis serve --host 0.0.0.0   # Listen on all interfaces
    python -m genesis serve --no-telegram    # Skip Telegram adapter
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="genesis",
        description="Genesis standalone server",
    )
    sub = parser.add_subparsers(dest="command")

    serve_cmd = sub.add_parser("serve", help="Start Genesis standalone server")
    serve_cmd.add_argument(
        "--host", default="127.0.0.1",
        help="Bind address (default: 127.0.0.1)",
    )
    serve_cmd.add_argument(
        "--port", type=int, default=5000,
        help="Port number (default: 5000)",
    )
    serve_cmd.add_argument(
        "--no-telegram", action="store_true",
        help="Skip Telegram adapter even if configured",
    )

    # Phase 6: genesis contribute <sha>
    from genesis.contribution import cli as contrib_cli
    contrib_cli.add_parser(sub)

    # Eval harness: genesis eval run/results/datasets
    from genesis.eval import cli as eval_cli
    eval_cli.add_parser(sub)

    # Restore from your genesis-backups repo
    from genesis.restore import cli as restore_cli
    restore_cli.add_parser(sub)

    # Peer handoffs: genesis handoffs list/mark
    from genesis.session_awareness import handoffs_cli
    handoffs_cli.add_parser(sub)

    # Session id -> SendMessage peer name: genesis session-address <id>...
    from genesis.session_awareness import peer_address_cli
    peer_address_cli.add_parser(sub)

    # Lessons: genesis lessons list/sample/review/deprecate
    from genesis.learning.procedural import lessons_cli
    lessons_cli.add_parser(sub)

    from genesis.peers import cli as peers_cli
    peers_cli.add_parser(sub)

    # Encrypted card vault: genesis vault init/add/list/retire/status
    from genesis.payments import cli as vault_cli
    vault_cli.add_parser(sub)

    # Read-only SQL: genesis db query "<sql>"
    from genesis.db import query_cli
    query_cli.add_parser(sub)

    # Opt-in transcript analytics: genesis transcripts ingest/status/sql/...
    from genesis.transcript_analytics import cli as transcripts_cli
    transcripts_cli.add_parser(sub)

    # Shared MCP service caller credentials: genesis mcp-credentials ensure
    from genesis import caller_credentials
    caller_credentials.add_parser(sub)

    args = parser.parse_args()

    if args.command == "serve":
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        )

        from genesis.util.process_lock import ProcessLock

        with ProcessLock("genesis-server"):
            runtime = asyncio.run(_serve(args))
            # Inside the lock: the record exists before any next server can start.
            _record_clean_stop(runtime)
    elif args.command in (
        "contribute", "eval", "restore", "handoffs", "session-address", "vault", "peers",
        "lessons", "db", "transcripts", "mcp-credentials",
    ):
        sys.exit(args.func(args))
    else:
        parser.print_help()
        sys.exit(1)


async def _serve(args: argparse.Namespace):
    """Bootstrap and serve Genesis standalone; returns the runtime it ran."""
    from genesis.hosting.standalone import StandaloneAdapter

    adapter = StandaloneAdapter(
        host=args.host,
        port=args.port,
        no_telegram=args.no_telegram,
    )

    def _signal_handler():
        # Set event — serve() handles orderly shutdown after wait unblocks.
        # Mirrors bridge.py pattern: no bare create_task in signal handlers.
        adapter._shutdown_event.set()
        if adapter._runtime and adapter._runtime.awareness_loop is not None:
            adapter._runtime.awareness_loop.request_stop()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _signal_handler)

    await adapter.bootstrap()

    # Fail closed on a secrets file that is missing or unreadable. The unit loads
    # it with `-`, so the startup restore inside bootstrap gets its chance first;
    # if the file still cannot be read, serving would run the dashboard with no
    # password, which is auth disabled. Exit 1: systemd retries it, and the restore with it, up to
    # the unit's StartLimitBurst, then leaves the unit failed. A stopped server
    # is the intended end state; the CRITICAL alert already queued names the cause.
    from genesis.runtime.init.secrets import unloadable_secrets_file

    unloadable = unloadable_secrets_file()
    if unloadable is not None:
        logging.getLogger("genesis.runtime").critical(
            "Refusing to serve: secrets file missing or unreadable at %s after the startup restore",
            unloadable,
        )
        await adapter.shutdown()
        raise SystemExit(1)

    # A boot after a clean stop skipped its database check (init/db.py): it
    # runs now, out of process, once bootstrap is done.
    runtime = adapter._runtime
    if runtime is not None and runtime.is_bootstrapped and getattr(
        runtime, "_db_check_deferred", False,
    ):
        from genesis.db import background_check
        from genesis.db.connection import DEFAULT_DB_PATH
        from genesis.util.tasks import tracked_task

        # Not awaited: serving never waits on systemctl (bounded at 30 s per call).
        tracked_task(
            asyncio.to_thread(background_check.start, DEFAULT_DB_PATH),
            name="db-background-check-launch",
        )

    await adapter.serve()

    # Orderly shutdown after serve() returns (event was set by signal handler)
    await adapter.shutdown()
    return adapter._runtime


def _record_clean_stop(runtime) -> None:
    """After a clean exit of the serve loop, record it for the next boot
    (genesis.db.clean_stop): only when the runtime closed its database without
    error and the database is not quarantined. Never raises."""
    try:
        from genesis.db import clean_stop
        from genesis.db.connection import DEFAULT_DB_PATH
        from genesis.db.integrity import database_is_quarantined

        if runtime is None or not getattr(runtime, "_db_closed_ok", False):
            logging.getLogger("genesis.runtime").info(
                "No clean-stop record: the database was not closed cleanly"
            )
            return
        if database_is_quarantined(DEFAULT_DB_PATH):
            return
        clean_stop.record(DEFAULT_DB_PATH)
    except Exception:
        logging.getLogger("genesis.runtime").warning(
            "Could not write the clean-stop record", exc_info=True,
        )


if __name__ == "__main__":
    main()
