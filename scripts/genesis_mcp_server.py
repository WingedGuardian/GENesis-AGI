#!/usr/bin/env python3
"""Genesis MCP Server — standalone wrapper for CC and HTTP integration.

Launches one of the Genesis MCP servers (health, memory, outreach, recon) as
either a stdio process (for Claude Code via .mcp.json) or an HTTP server
(for external clients like speech models, Home Assistant, or other agents).

Usage:
    # Stdio (default, for CC integration):
    python genesis_mcp_server.py --server health

    # HTTP (for external clients):
    python genesis_mcp_server.py --server health --transport streamable-http --port 8100

Legacy mcp.run(transport=...) owns the event loop (via anyio); its synchronous
bootstrappers open async DB connections in FastMCP's lifespan. Explicit
--shared-service startup instead owns resources around the Uvicorn lifecycle.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastmcp import FastMCP

logger = logging.getLogger(__name__)

_VALID_SERVERS = {"health", "memory", "outreach", "recon", "discord-bot", "ego"}

_SERVER_DECLARED_VARS: dict[str, frozenset[str]] = {
    "health": frozenset(
        {
            "FIRECRAWL_API_KEY",  # mcp/health/web_tools.py: _SEARCH_BACKEND_KEYS
            "API_KEY_TINYFISH",  # mcp/health/web_tools.py: _SEARCH_BACKEND_KEYS
            "API_KEY_TAVILY",  # mcp/health/web_tools.py: _SEARCH_BACKEND_KEYS
            "API_KEY_EXA",  # mcp/health/web_tools.py: _SEARCH_BACKEND_KEYS
            "API_KEY_PERPLEXITY",  # mcp/health/web_tools.py: _SEARCH_BACKEND_KEYS
            "API_KEY_BRAVE",  # web/search.py: WebSearcher, reached via web_tools.py
            "GENESIS_BACKUP_REPO",  # mcp/health/errors.py
            "GENESIS_VNC_PASSWORD",  # mcp/health/browser.py
        }
    ),
    "memory": frozenset(
        {
            "API_KEY_VOYAGE",  # memory/reranker.py, constructed in _bootstrap_memory
        }
    ),
    "outreach": frozenset(
        {
            "DISCORD_WEBHOOK_URL",  # mcp/outreach_mcp.py via _discord_webhook_env
            "OUTREACH_RECIPIENT_DISCORD",  # mcp/outreach_mcp.py
        }
    ),
    "recon": frozenset(),  # No additional secret reads beyond _MCP_VARS.
    "discord-bot": frozenset(),  # DISCORD_BOT_TOKEN is already in _MCP_VARS.
    # mcp/ego_recall.py reads the database via _MCP_VARS. Its scope, GENESIS_EGO_SOURCE,
    # comes from the session config and is deliberately not loadable from secrets.env.
    "ego": frozenset(),
}

_SERVER_DECLARED_PREFIXES: dict[str, tuple[str, ...]] = {
    "health": (),  # No dynamic key families beyond the declared health keys.
    "memory": (),  # No dynamic key families beyond the declared memory key.
    "outreach": ("DISCORD_WEBHOOK_",),  # mcp/outreach_mcp.py via _discord_webhook_env
    "recon": (),  # No additional dynamic key families.
    "discord-bot": (),  # No additional dynamic key families.
    "ego": (),  # No dynamic key families.
}

_STANDALONE_ROUTER_SERVERS = frozenset({"health", "memory", "outreach", "recon"})


def _standalone_routing_env_names(server: str, *, required: bool = False) -> frozenset[str]:
    if server not in _STANDALONE_ROUTER_SERVERS:
        return frozenset()

    try:
        from genesis.env import repo_root
        from genesis.routing.config import load_config
        from genesis.routing.litellm_delegate import api_key_env_names

        config = load_config(
            repo_root() / "config" / "model_routing.yaml",
            check_api_keys=False,
        )
        types = {provider.provider_type for provider in config.providers.values()}
        if required:
            # A selected secrets file can enable one of these configured
            # providers after discovery. Freeze its keys before that load too.
            types.update(config.disabled_providers.values())
        return frozenset(
            name
            for provider_type in types
            for name in api_key_env_names(provider_type)
        )
    except Exception:
        if required:
            raise ValueError("external dependency keys unavailable") from None
        return frozenset()


def _external_file_keys(server: str) -> frozenset[str]:
    """File-import population for the retained external health/memory readers."""
    common = frozenset({
        "GENESIS_DB_PATH", "GENESIS_DB_BUSY_TIMEOUT_MS", "GENESIS_MCP_HTTP_TOKEN",
        "GENESIS_MCP_ENV_RECORDER",
        # Both external readers count shared-connection discards (#4511).
        "GENESIS_DB_WRITE_COUNTS_DISABLED",
    })
    if server == "health":
        return common
    if server != "memory":
        raise ValueError("unsupported external server")
    return common | _standalone_routing_env_names(server, required=True) | {
        "QDRANT_URL", "OLLAMA_URL", "API_KEY_DEEPINFRA", "API_KEY_QWEN", "API_KEY_VOYAGE",
        "GENESIS_ENABLE_OLLAMA", "OLLAMA_EMBEDDING_MODEL", "GENESIS_EMBED_LOCAL_FIRST",
        "GENESIS_EMBED_PRIORITY_TIER", "GENESIS_RECALL_READ_POOL_OFF",
        "GENESIS_SESSION_READ_POOL_SIZE", "GENESIS_RECALL_READ_POOL_SIZE",
        "GENESIS_GRAPH_TELEMETRY_DISABLED", "GENESIS_MEMORY_WRITEBACKS_OFF",
        "GENESIS_MEMORY_RERANK_OFF", "GENESIS_FALKORDB_STORE_DISABLED",
        "GENESIS_ENABLE_LM_STUDIO", "LM_STUDIO_URL", "LM_STUDIO_HEALTH_URL",
        "GENESIS_DAILY_BUDGET_DISABLED",
        # Admitted knowledge_recall uses corrective web augmentation internally.
        "API_KEY_TINYFISH", "API_KEY_BRAVE", "SEARXNG_URL", "BRAVE_API_URL",
    }


_DEFAULT_FLAG = Path.home() / ".genesis" / "cc_context_enabled"
_DEFAULT_STATUS = Path.home() / ".genesis" / "status.json"


def _default_db_path() -> Path:
    from genesis.env import genesis_db_path

    return genesis_db_path()


_DEFAULT_DB = _default_db_path()


_VALID_TRANSPORTS = {"stdio", "streamable-http"}

# Default HTTP ports per server (avoids conflicts when running multiple)
_DEFAULT_PORTS = {
    "health": 8100,
    "memory": 8101,
    "outreach": 8102,
    "recon": 8103,
    "discord-bot": 8104,
}


def _check_antigravity_invocation(
    parser: argparse.ArgumentParser, args: argparse.Namespace, raw: list[str],
) -> None:
    """Accept only the dedicated launcher shape, including its explicit stdio role."""
    if (args.server not in {"health", "memory", "outreach", "recon"}
            or raw != ["--antigravity", args.antigravity, "--server", args.server]):
        parser.error("Antigravity requires the dedicated stdio invocation")
    if args.antigravity == "external":
        args.external_client = "external"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Genesis MCP Server (standalone)")
    parser.add_argument("--antigravity", choices=["owner", "external"], help="Restricted Antigravity stdio role")
    parser.add_argument(
        "--external-client",
        nargs="?", const="external", choices=["external", "validator"],
        help="Enforce an external tool profile and disable Claude bookmark processing",
    )
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument(
        "--server",
        choices=sorted(_VALID_SERVERS),
        help="Which MCP server to run",
    )
    selection.add_argument(
        "--shared-service",
        choices=sorted(_STANDALONE_ROUTER_SERVERS),
        help="Explicit owned shared HTTP service (requires configured limits and P3 credentials)",
    )
    parser.add_argument(
        "--transport",
        choices=sorted(_VALID_TRANSPORTS),
        default="stdio",
        help="Transport protocol (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="HTTP bind address (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="HTTP port (default: per-server, 8100-8103)",
    )
    parser.add_argument(
        "--auth-token",
        default=None,
        help="Bearer token for HTTP auth (default: GENESIS_MCP_HTTP_TOKEN env var)",
    )
    args = parser.parse_args(argv)
    if args.antigravity:
        _check_antigravity_invocation(parser, args, sys.argv[1:] if argv is None else argv)
    if args.shared_service is not None:
        if (args.transport != "streamable-http" or args.host is not None or args.port is not None
                or args.auth_token is not None or args.external_client is not None):
            parser.error("Shared service requires streamable-http and configured bind/auth/profile authority")
        args.server = args.shared_service
    elif args.host is None:
        args.host = "127.0.0.1"
    if args.external_client and args.server not in {"health", "memory"}:
        parser.error("External client profiles support only health and memory servers")
    if args.server == "ego" and args.transport != "stdio":
        parser.error("The Ego recall server supports stdio only")
    return args


def is_genesis_enabled(*, flag_path: Path = _DEFAULT_FLAG) -> bool:
    """Check if Genesis CC context is enabled via flag file."""
    return flag_path.exists()


def _build_transport_kwargs(args: argparse.Namespace) -> dict:
    """Build kwargs dict for mcp.run() from parsed CLI args."""
    kwargs: dict = {"transport": args.transport}
    if args.transport == "streamable-http":
        kwargs["host"] = args.host
        kwargs["port"] = args.port or _DEFAULT_PORTS.get(args.server, 8100)
        kwargs["path"] = "/mcp"
        kwargs["stateless_http"] = True
        kwargs["log_level"] = "warning"
    return kwargs


def _run_disabled_stub(transport_kwargs: dict) -> None:
    """Run a minimal MCP server that reports Genesis context is disabled."""
    from fastmcp import FastMCP

    stub = FastMCP("genesis-disabled")

    @stub.tool()
    async def genesis_status() -> str:
        """Genesis context is disabled. Use /genesis on to enable."""
        return "Genesis context is disabled. Run /genesis on in interactive CC to enable."

    _run_mcp(stub, transport_kwargs)


def _init_standalone_health_router() -> None:
    """Initialize the router needed by ordinary standalone health actions."""
    # Bootstrap standalone router for LLM-dependent tools
    try:
        from genesis.routing.standalone import create_standalone_router
    except ImportError:
        logger.warning("genesis.routing.standalone not available", exc_info=True)
    else:
        create_standalone_router()


async def _init_standalone_health_actions(db) -> None:
    """Wire dispatch and campaign actions only for ordinary standalone clients."""
    # Wire direct session tools with DB-only access.
    # Standalone MCP enqueues to direct_session_queue;
    # the Genesis server's poll loop handles dispatch.
    # Ensure queue table exists (standalone doesn't call db.init()).
    try:
        from genesis.db.schema import INDEXES, TABLES

        await db.execute(TABLES["direct_session_queue"])
        for idx_ddl in INDEXES:
            if "direct_session_queue" in idx_ddl:
                await db.execute(idx_ddl)
        await db.commit()

        from genesis.mcp.health.direct_session_tools import (
            init_direct_session_tools,
        )

        init_direct_session_tools(db=db)
    except Exception:
        logger.warning(
            "Direct session tools not available in standalone MCP",
            exc_info=True,
        )

    # Wire campaign tools with DB-only access.
    # Standalone MCP provides read/update access to campaigns;
    # trigger and schedule hot-reload require the main server.
    try:
        from genesis.mcp.health.campaign_tools import init_campaign_tools

        init_campaign_tools(runner=None, db=db)
    except Exception:
        logger.warning(
            "Campaign tools not available in standalone MCP",
            exc_info=True,
        )


def _counting(lifespan, process: str):
    """``lifespan`` with this process's shared-connection discard counts saved
    (#4511): every 30 seconds from a background task, and once, bounded, after
    the lifespan has closed its connection (so a discard by that close is
    counted). Claude Code's close of a stdio server kills the process before
    that exit flush (``write_counts.MCP_FLUSH_INTERVAL_S``), so the period is
    what saves a session's counts. Tool calls never wait on it; it writes on a
    connection of its own."""

    @asynccontextmanager
    async def _with_counts(server) -> AsyncIterator[None]:
        from genesis.db.write_counts import flushing

        async with flushing(_DEFAULT_DB, process=process), lifespan(server) as state:
            yield state

    return _with_counts


def _prepare_health(*, external_profile: str | None = None) -> FastMCP:
    """Prepare the existing health server without starting its transport.

    Uses StandaloneHealthDataService which reads ~/.genesis/status.json
    instead of requiring live GenesisRuntime objects. When the DB exists,
    opens an aiosqlite connection via FastMCP's lifespan hook so that
    heartbeat queries and event-based tools work.

    Like ordinary bootstrap, this prepares the module server once per process;
    profile middleware and degraded no-DB initialization remain eager.
    """
    from genesis.mcp.health_mcp import init_health_mcp, mcp
    from genesis.mcp.standalone_health import StandaloneHealthDataService
    from genesis.observability.provider_activity import ProviderActivityTracker

    if external_profile is not None:
        from genesis.mcp.external_profiles import ExternalProfileMiddleware

        mcp.add_middleware(ExternalProfileMiddleware("health", external_profile))

    if not _DEFAULT_DB.exists():
        # No DB — run without heartbeat/event queries (graceful degradation)
        svc = StandaloneHealthDataService(status_path=_DEFAULT_STATUS, db=None)
        tracker = ProviderActivityTracker()
        init_health_mcp(svc, activity_tracker=tracker)
        clear_mcp_crash("health")
        return mcp

    @asynccontextmanager
    async def _lifespan(server) -> AsyncIterator[None]:
        from genesis.db.connection import get_db

        # Long-lived shared connection: use the SerializedConnection (get_db) so
        # concurrent tool calls can't interleave-wedge the transaction state.
        # foreign_keys=False preserves the prior raw-connection behavior.
        db = await get_db(_DEFAULT_DB, foreign_keys=False)
        try:

            if external_profile is None:
                _init_standalone_health_router()

            svc = StandaloneHealthDataService(
                status_path=_DEFAULT_STATUS,
                db=db,
            )
            tracker = ProviderActivityTracker()
            tracker.persist_activity = external_profile != "validator"
            tracker.set_db(db)
            init_health_mcp(svc, activity_tracker=tracker)

            if external_profile is None:
                await _init_standalone_health_actions(db)

            clear_mcp_crash("health")
            yield
        finally:
            from genesis.mcp.health.browser import async_cleanup as _browser_cleanup
            await _browser_cleanup()
            await db.close()

    mcp._lifespan = _counting(_lifespan, "health")
    return mcp


def _bootstrap_health(transport_kwargs: dict, *, external_profile: str | None = None) -> None:
    """Prepare and run the ordinary health server."""
    _run_mcp(_prepare_health(external_profile=external_profile), transport_kwargs)


def _prepare_memory(
    *, process_pending_bookmarks: bool = True,
    external_profile: str | None = None,
) -> FastMCP | None:
    """Prepare the existing memory server without starting its transport.

    Opens the ordinary database, vector and embedding dependencies inside
    the MCP event loop via FastMCP's lifespan hook.
    Returns None on the existing missing-DB refusal. Preparation is once per
    process; resource initialization still belongs to the returned lifespan.
    """
    from genesis.env import qdrant_url
    from genesis.mcp.memory_mcp import mcp

    if external_profile is not None:
        from genesis.mcp.external_profiles import ExternalProfileMiddleware

        mcp.add_middleware(ExternalProfileMiddleware("memory", external_profile))
        process_pending_bookmarks = False

    @asynccontextmanager
    async def _lifespan(server) -> AsyncIterator[None]:
        from qdrant_client import QdrantClient

        from genesis.db.connection import ReadConnectionPool, get_db
        from genesis.env import recall_read_pool_off, session_read_pool_size
        from genesis.mcp.memory_mcp import init
        from genesis.memory.embeddings import EmbeddingProvider
        from genesis.memory.reranker import VoyageReranker
        from genesis.observability.provider_activity import ProviderActivityTracker

        # Long-lived shared connection via SerializedConnection (see _bootstrap_health).
        db = await get_db(_DEFAULT_DB, foreign_keys=False)

        # Read-only recall pool (WS-1 PR-1): reads leave the shared write
        # connection, so this child stops contending for the WAL writer slot on
        # every recall read — fewer convoy participants. Mirrors the server-side
        # wiring in runtime/init/memory.py: same size knob, same kill switch,
        # and failure degrades to read_pool=None (all reads on the shared
        # connection — the pre-pool behavior), never a startup failure.
        read_pool = None
        if not recall_read_pool_off():
            try:
                # session_read_pool_size, NOT recall_read_pool_size: this process
                # is one MCP child PER CC SESSION, so a host-derived size is
                # multiplied by the number of live sessions. The server's pool is
                # the one that carries every session's per-prompt recall.
                pool = ReadConnectionPool(_DEFAULT_DB, size=session_read_pool_size())
                await pool.open()
                read_pool = pool
            except Exception:
                logger.warning(
                    "recall read pool unavailable — reads stay on the shared connection",
                    exc_info=True,
                )
                read_pool = None

        storage_embedding = recall_embedding = None
        try:

            # Bootstrap standalone router for LLM-dependent tools
            try:
                from genesis.routing.standalone import create_standalone_router
            except ImportError:
                logger.warning("genesis.routing.standalone not available", exc_info=True)
            else:
                create_standalone_router()

            qdrant = QdrantClient(url=qdrant_url(), timeout=5)
            # Split providers, mirroring runtime/init/memory.py: writes on the
            # ordinary rate tier, recall on the priority tier the operator
            # lever selects. One shared provider would put memory_recall /
            # knowledge_recall on the ordinary tier, whose documented queue
            # under load (8.6-13.3s) then becomes interactive recall latency.
            # Both chains come from build_chain, so they share one vector space.
            from genesis.env import embed_priority_tier

            storage_embedding = EmbeddingProvider(
                backends=EmbeddingProvider.build_chain(),
            )
            recall_embedding = EmbeddingProvider(
                backends=EmbeddingProvider.build_chain(
                    priority_tier=embed_priority_tier(),
                ),
            )
            # The activity tracker enables InstrumentationMiddleware, which also
            # runs the per-call commit/rollback boundary that releases read
            # snapshots (WS-15 follow-up). Without a tracker the middleware — and
            # thus the boundary — never attaches.
            tracker = ProviderActivityTracker()
            tracker.set_db(db)
            # Wire the Voyage reranker into the standalone MCP retriever too, so
            # memory_recall / knowledge_recall rerank here exactly as in the
            # full runtime. Degrades to a no-op without API_KEY_VOYAGE.
            reranker = VoyageReranker()
            init(db=db, qdrant_client=qdrant,
                 storage_embedding_provider=storage_embedding,
                 recall_embedding_provider=recall_embedding,
                 activity_tracker=tracker, reranker=reranker, read_pool=read_pool,
                 process_pending_bookmarks=process_pending_bookmarks)
            clear_mcp_crash("memory")
            yield
        finally:
            try:
                for embedder in (storage_embedding, recall_embedding):
                    if embedder is not None:
                        try:
                            await embedder.close_cache()
                        except Exception:
                            logger.exception("Embedding cache close failed")
            finally:
                # An in-flight read may fall back to the shared connection
                # when the pool closes. Keep the shared connection open until
                # pool shutdown finishes, even if cache cleanup was interrupted.
                try:
                    if read_pool is not None:
                        await read_pool.close()
                finally:
                    await db.close()

    if not _DEFAULT_DB.exists():
        logger.error("DB not found at %s — memory MCP cannot start", _DEFAULT_DB)
        return

    mcp._lifespan = _counting(_lifespan, "memory")
    return mcp


def _bootstrap_memory(
    transport_kwargs: dict, *, process_pending_bookmarks: bool = True,
    external_profile: str | None = None,
) -> None:
    """Prepare and run the ordinary memory server when its DB exists."""
    mcp = _prepare_memory(
        process_pending_bookmarks=process_pending_bookmarks, external_profile=external_profile,
    )
    if mcp is not None:
        _run_mcp(mcp, transport_kwargs)


def _bootstrap_recon(transport_kwargs: dict) -> None:
    """Bootstrap and run the recon MCP server."""
    from genesis.mcp.recon_mcp import mcp

    @asynccontextmanager
    async def _lifespan(server) -> AsyncIterator[None]:
        from genesis.db.connection import get_db
        from genesis.mcp.recon_mcp import init_recon_mcp
        from genesis.observability.provider_activity import ProviderActivityTracker

        # Long-lived shared connection via SerializedConnection (see _bootstrap_health).
        db = await get_db(_DEFAULT_DB, foreign_keys=False)

        try:

            # Bootstrap standalone router for LLM-dependent tools
            try:
                from genesis.routing.standalone import create_standalone_router
            except ImportError:
                logger.warning("genesis.routing.standalone not available", exc_info=True)
            else:
                create_standalone_router()

            # Tracker enables InstrumentationMiddleware + its read-snapshot
            # boundary (WS-15 follow-up) — see _bootstrap_memory.
            tracker = ProviderActivityTracker()
            tracker.set_db(db)
            init_recon_mcp(db=db, activity_tracker=tracker)
            clear_mcp_crash("recon")
            yield
        finally:
            await db.close()

    if not _DEFAULT_DB.exists():
        logger.error("DB not found at %s — recon MCP cannot start", _DEFAULT_DB)
        return

    mcp._lifespan = _counting(_lifespan, "recon")
    _run_mcp(mcp, transport_kwargs)


def _bootstrap_outreach(transport_kwargs: dict) -> None:
    """Bootstrap and run the outreach MCP server.

    In standalone mode, pipeline/engagement/config are None — outreach_send
    returns 'not initialized'. Read-only tools (outreach_queue, outreach_digest,
    outreach_engagement) work with just DB.
    """
    from genesis.mcp.outreach_mcp import mcp

    @asynccontextmanager
    async def _lifespan(server) -> AsyncIterator[None]:
        from genesis.db.connection import get_db
        from genesis.mcp.outreach_mcp import init_outreach_mcp
        from genesis.observability.provider_activity import ProviderActivityTracker

        # Long-lived shared connection via SerializedConnection (see _bootstrap_health).
        db = await get_db(_DEFAULT_DB, foreign_keys=False)

        try:
            # Standalone: pipeline=None means outreach_send returns "not initialized".
            # DB-only tools (outreach_queue, outreach_digest, outreach_engagement) work.
            # Bootstrap standalone router for LLM-dependent tools
            try:
                from genesis.routing.standalone import create_standalone_router
            except ImportError:
                logger.warning("genesis.routing.standalone not available", exc_info=True)
            else:
                create_standalone_router()

            # Tracker enables InstrumentationMiddleware + its read-snapshot
            # boundary (WS-15 follow-up) — see _bootstrap_memory.
            tracker = ProviderActivityTracker()
            tracker.set_db(db)
            init_outreach_mcp(
                pipeline=None, engagement=None, config=None, db=db,
                activity_tracker=tracker,
            )
            clear_mcp_crash("outreach")
            yield
        finally:
            await db.close()

    if not _DEFAULT_DB.exists():
        logger.error("DB not found at %s — outreach MCP cannot start", _DEFAULT_DB)
        return

    mcp._lifespan = _counting(_lifespan, "outreach")
    _run_mcp(mcp, transport_kwargs)


def _bootstrap_discord_bot(transport_kwargs: dict) -> None:
    """Bootstrap and run the discord-bot MCP server.

    Provides read/write Discord access via bot token for campaign sessions.
    Opens a BEST-EFFORT genesis.db connection (WS5) so send_reply can record
    capability-shadow observations — the server stays fully functional if the
    DB is missing or fails to open (db=None => shadow is a no-op).
    """
    import os

    from genesis.mcp.discord_bot_mcp import init_discord_bot, mcp

    bot_token = os.environ.get("DISCORD_BOT_TOKEN", "")
    if not bot_token:
        logger.error("DISCORD_BOT_TOKEN not set — discord-bot cannot start")
        return

    @asynccontextmanager
    async def _lifespan(server) -> AsyncIterator[None]:
        from genesis.db.connection import get_db

        # WS5 capability-shadow DB — opened ONCE for the server's lifetime (never
        # per-call, to avoid a WAL-lock hang on the reply path). NON-fatal: the
        # discord-bot's core job (send_reply) must work even with no shadow DB.
        db = None
        if _DEFAULT_DB.exists():
            try:
                db = await get_db(_DEFAULT_DB, foreign_keys=False)
            except Exception:
                logger.warning(
                    "discord-bot: shadow DB open failed — continuing without shadow",
                    exc_info=True,
                )
        init_discord_bot(bot_token=bot_token, db=db)
        clear_mcp_crash("discord-bot")
        try:
            yield
        finally:
            if db is not None:
                await db.close()

    mcp._lifespan = _counting(_lifespan, "discord-bot")
    _run_mcp(mcp, transport_kwargs)


_BOOTSTRAPPERS = {
    "health": _bootstrap_health,
    "memory": _bootstrap_memory,
    "outreach": _bootstrap_outreach,
    "recon": _bootstrap_recon,
    "discord-bot": _bootstrap_discord_bot,
}


def _run_mcp(mcp_instance, transport_kwargs: dict) -> None:
    """Run an MCP server with the configured transport.

    For stdio: delegates directly to mcp.run().
    For HTTP with auth: injects a raw ASGI auth wrapper via FastMCP's
    middleware parameter, then delegates to mcp.run() so lifespan
    handling works correctly.

    """
    if mode := transport_kwargs.pop("_antigravity", None):
        from genesis.mcp.antigravity_stdio import install

        service, role = mode
        policy = Path(__file__).resolve().parents[1] / "config/mcp_tool_classification.toml"
        install(mcp_instance, service, role, policy)
    auth_token = transport_kwargs.pop("_auth_token", None)

    if auth_token and transport_kwargs["transport"] != "stdio":
        transport_kwargs["middleware"] = [_bearer_auth_middleware(auth_token)]

    mcp_instance.run(**transport_kwargs)






def _resolve_http_auth_token(cli_token: str | None) -> str:
    """The HTTP transport's bearer token: ``--auth-token`` if given, else the env.

    Both are stripped, so a whitespace-only value is unconfigured here exactly as
    it is on the dashboard's /v1 routes (#2110). Before this, a quoted "   " in
    secrets.env became the literal MCP secret while the dashboard read the same
    value as absent.

    Reads ONLY ``GENESIS_MCP_HTTP_TOKEN``. The desk-scoped token must never reach
    this transport, which exposes the full MCP tool surface (#2442). A non-ASCII
    token is unconfigured here too (``genesis.env.ascii_bearer``).
    """
    from genesis.env import ascii_bearer, bearer_token

    cli = (cli_token or "").strip()
    if cli:
        # An explicit override is never replaced by the environment token: an
        # invalid one leaves the transport unconfigured, so startup refuses,
        # rather than quietly accepting a credential the operator meant to replace.
        return ascii_bearer(cli, "--auth-token")
    return bearer_token("GENESIS_MCP_HTTP_TOKEN")


def _bearer_auth_middleware(expected_token: str):
    """Create a raw ASGI middleware for bearer token auth.

    Returns a Starlette Middleware wrapping a pure-ASGI class so SSE
    streaming responses pass through without buffering (unlike
    BaseHTTPMiddleware which breaks text/event-stream).
    """
    import json as _json

    from starlette.middleware import Middleware

    from genesis.env import bearer_matches

    _token = expected_token

    class _AuthGuard:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] not in ("http", "websocket"):
                return await self.app(scope, receive, send)

            # Compare BYTES, never decoded str: a strict decode raises on
            # non-UTF-8 header bytes, and compare_digest raises on non-ASCII
            # str, so either turned a bad credential into a 500 (#2467).
            headers = dict(scope.get("headers", []))
            auth = headers.get(b"authorization", b"")
            if auth.startswith(b"Bearer ") and bearer_matches(auth[7:], _token):
                return await self.app(scope, receive, send)

            if scope["type"] == "http":
                body = _json.dumps({"error": "Unauthorized"}).encode()
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        [b"content-type", b"application/json"],
                        [b"content-length", str(len(body)).encode()],
                    ],
                })
                await send({"type": "http.response.body", "body": body})
                return

            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 4001})
                return

    return Middleware(_AuthGuard)


def _try_health_frontend(args, argv, transport_kwargs):
    actual_args = list(sys.argv[1:] if argv is None else argv)
    if (actual_args != ["--server", "health"] or args.transport != "stdio"
            or args.external_client is not None):
        return False
    try:
        from genesis.mcp.shared_client import select_health_frontend

        root = Path(__file__).resolve().parents[1]
        run = select_health_frontend(root, [sys.executable, str(root / "scripts/genesis_mcp_server.py"), *actual_args])
    except Exception as error:
        logger.warning("Local shared frontend preflight declined (%s)", type(error).__name__)
        return False
    if run is None:
        return False
    server = _prepare_health()
    if not run(server, _DEFAULT_DB, _DEFAULT_STATUS):
        _run_mcp(server, transport_kwargs)
    return True


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    shared_root = None
    if args.shared_service is not None:
        from genesis.mcp.shared_runner import require_source_checkout

        # Bind imports before loading any checkout-dependent secrets/config.
        shared_root = require_source_checkout(Path(__file__).resolve().parents[1])

    logging.basicConfig(
        level=logging.WARNING,
        format="%(name)s %(levelname)s: %(message)s",
        stream=sys.stderr,  # MCP uses stdout for protocol; logs go to stderr
    )

    # Load infrastructure URLs and provider API keys from secrets.env.
    # MCP servers need these to reach Ollama, Qdrant, and embedding APIs.
    # Principle of least privilege: only load vars the MCP servers actually use.
    # Without the API keys, EmbeddingProvider gets zero backends and silently degrades.
    _MCP_VARS = {
        # Infrastructure
        "OLLAMA_URL", "QDRANT_URL", "GENESIS_DB_PATH", "GENESIS_CC_PROJECT_ID",
        # Browser (CDP remote backend)
        "GENESIS_CDP_URL",
        # Embedding providers (required for memory MCP)
        "API_KEY_DEEPINFRA", "API_KEY_QWEN",
        # LLM providers (used by recon/outreach MCP tools)
        "GOOGLE_API_KEY", "API_KEY_GROQ", "API_KEY_MISTRAL", "API_KEY_OPENROUTER",
        "API_KEY_DEEPSEEK",
        # Ollama config
        "GENESIS_ENABLE_OLLAMA", "OLLAMA_EMBEDDING_MODEL",
        # Embedding chain levers read when the memory child builds its chains
        # (env.embed_local_first / env.embed_priority_tier). Absent here, a value
        # set only in secrets.env is dropped and the child disagrees with the
        # main runtime about the order and the recall tier.
        "GENESIS_EMBED_LOCAL_FIRST", "GENESIS_EMBED_PRIORITY_TIER",
        # HTTP transport auth
        "GENESIS_MCP_HTTP_TOKEN",
        # Discord bot (used by discord-bot MCP server)
        "DISCORD_BOT_TOKEN",
        # SQLite busy_timeout override (must pass the allowlist or a
        # secrets.env-set value would be silently dropped before the
        # setdefault below)
        "GENESIS_DB_BUSY_TIMEOUT_MS",
        # Recall read-pool knobs — _bootstrap_memory honors the same kill
        # switch + size as the server runtime, so a secrets.env-configured
        # value must reach the child too (Codex P2 on #1302)
        # GENESIS_SESSION_READ_POOL_SIZE is the one _bootstrap_memory actually
        # reads now (this process is a per-session child, not the server) —
        # without it here the documented lever is INERT, which is the third
        # instance of this class in this list after #1302 and #1587.
        "GENESIS_RECALL_READ_POOL_OFF",
        "GENESIS_RECALL_READ_POOL_SIZE",
        "GENESIS_SESSION_READ_POOL_SIZE",
        # deliberate() (Model Fusion) timeout budget — the health MCP server hosts the
        # `deliberate` tool, so a secrets.env-set override must reach this child or the
        # documented knob is inert and every call silently stays at the 1000s default
        # (Codex P2 on #1587).
        "GENESIS_DELIBERATE_TIMEOUT_S",
        # Graph-traversal telemetry kill switch (memory/graph_telemetry.py): the
        # memory server makes most traversals, so a secrets.env setting that never
        # reached it would leave the documented switch inert where it matters.
        "GENESIS_GRAPH_TELEMETRY_DISABLED",
        # File-viewer secrets kill switch (dashboard/file_viewer_secrets_config.py):
        # the settings tool decides whether an enable pages from it, so one set
        # in secrets.env must reach this process as it reaches the server.
        "GENESIS_FILE_VIEWER_SECRETS_DISABLED",
        # Discard-count kill switch (db/write_counts_config.py, #4511): every MCP
        # process counts and saves, so one set in secrets.env must reach them all.
        "GENESIS_DB_WRITE_COUNTS_DISABLED",
        "GENESIS_MCP_ENV_RECORDER",  # File-only opt-out must precede installation.
    }
    import os

    from genesis.env import secrets_path

    secrets = secrets_path()
    external_file_names = frozenset()
    if args.external_client:
        from genesis.routing.standalone import configure_external_secrets, load_external_secrets

        configure_external_secrets(_external_file_keys(args.server))
        external_file_names = load_external_secrets(secrets)
    elif secrets.exists():
        from dotenv import dotenv_values

        for key, value in dotenv_values(secrets).items():
            if key in _MCP_VARS and key not in os.environ and value:
                os.environ[key] = value

    # MCP children wait LONGER for the WAL writer slot than the server's 5s
    # default (WS-1 PR-1, follow-up 2d88740d): N child processes race ONE
    # writer slot with no queue fairness, so a child's write loses to any
    # server-side batch that outlasts 5s. 15s lengthens how long a write
    # WAITS — it never shortens or skips work. setdefault AFTER the secrets
    # load so an operator override (env or secrets.env) wins; applied at
    # connect time by get_db/get_raw_db/open_ro_connection via
    # env.db_busy_timeout_ms(). Worst case if the DB is genuinely wedged:
    # 4 attempts x 15s + ~1.75s backoff ≈ 62s for one write episode (the
    # SerializedConnection retry holds its asyncio lock throughout) — accepted:
    # failing that write faster would help nothing.
    os.environ.setdefault("GENESIS_DB_BUSY_TIMEOUT_MS", "15000")

    try:
        from dotenv import dotenv_values

        from genesis.env import genesis_home
        from genesis.observability.mcp_env_reads import install

        secret_keys = external_file_names if args.external_client else (
            frozenset(dotenv_values(secrets)) if secrets.is_file() else frozenset()
        )
        declared = (
            frozenset(_MCP_VARS)
            | _SERVER_DECLARED_VARS[args.server]
            | _standalone_routing_env_names(args.server)
        )
        install(
            args.server,
            declared=declared,
            declared_prefixes=_SERVER_DECLARED_PREFIXES[args.server],
            secret_keys=secret_keys,
            log_path=genesis_home() / "logs" / "mcp_env_reads.jsonl",
        )
    except Exception:
        logger.warning("Could not install MCP environment read recorder", exc_info=True)

    # The Ego recall server runs its own stdio app, after the secrets load (it
    # reads GENESIS_DB_PATH) and the environment-read recorder, like every server.
    if args.server == "ego":
        if not is_genesis_enabled():
            _run_disabled_stub({"transport": "stdio"})
            return
        from genesis.mcp.ego_recall import mcp

        mcp.run(transport="stdio")
        return

    if args.shared_service is not None:
        from genesis.env import genesis_home
        from genesis.mcp.shared_runner import run_shared

        home = genesis_home()
        run_shared(args.shared_service, source_root=shared_root,
            db_path=_default_db_path(), status_path=home / "status.json",
            cache_dir=home / "embedding_cache",
            enabled=lambda: is_genesis_enabled(flag_path=home / "cc_context_enabled"),
            setup_routing=_init_standalone_health_router,
            setup_health_actions=_init_standalone_health_actions)
        return

    transport_kwargs = _build_transport_kwargs(args)

    # HTTP transport: validate auth token is configured
    if args.transport == "streamable-http":
        token = _resolve_http_auth_token(args.auth_token)
        if not token:
            logger.error(
                "HTTP transport requires auth token. Set GENESIS_MCP_HTTP_TOKEN "
                "env var or pass --auth-token."
            )
            sys.exit(1)
        transport_kwargs["_auth_token"] = token
        logger.warning(
            "Starting %s MCP server on http://%s:%d/mcp",
            args.server,
            transport_kwargs["host"],
            transport_kwargs["port"],
        )

    if not is_genesis_enabled():
        _run_disabled_stub(transport_kwargs)
        return

    # Snapshot this subprocess's code identity ONCE, before any tool can run, so
    # the stale-code guard can detect a deploy that lands after this start. Must
    # be eager (not lazy-on-first-guarded-call) — see mcp_spawn_identity.
    from genesis.observability.mcp_spawn_identity import capture_spawn_identity

    capture_spawn_identity()

    bootstrapper = _BOOTSTRAPPERS[args.server]
    if args.antigravity:
        transport_kwargs["_antigravity"] = (args.server, args.antigravity)
    options = {"external_profile": args.external_client} if args.external_client else {}
    try:
        if _try_health_frontend(args, argv, transport_kwargs):
            return
        bootstrapper(transport_kwargs, **options)
    except Exception:
        _record_mcp_crash(args.server)
        raise


# ── MCP crash reporting ───────────────────────────────────────────────
# Per-server crash files under ~/.genesis/mcp_crashes/<server>.json.
# Written on crash, cleared on successful lifespan init.
# Read by SessionStart hook + health snapshot to surface failures loudly.

_MCP_CRASH_DIR = Path.home() / ".genesis" / "mcp_crashes"


def _record_mcp_crash(server_name: str) -> None:
    """Write crash info so SessionStart hook and health snapshot can report it."""
    import json
    import traceback
    from datetime import UTC, datetime

    try:
        _MCP_CRASH_DIR.mkdir(parents=True, exist_ok=True)
        crash_file = _MCP_CRASH_DIR / f"{server_name}.json"
        tb = traceback.format_exc()
        crash_file.write_text(json.dumps({
            "server": server_name,
            "error": tb.splitlines()[-1] if tb.strip() else "unknown",
            "traceback": "\n".join(tb.splitlines()[-15:]),
            "timestamp": datetime.now(UTC).isoformat(),
        }, indent=2))
    except Exception:
        pass  # Best-effort — don't mask the original crash


def clear_mcp_crash(server_name: str) -> None:
    """Remove crash file after successful startup."""
    try:
        crash_file = _MCP_CRASH_DIR / f"{server_name}.json"
        if crash_file.exists():
            crash_file.unlink()
    except Exception:
        pass


if __name__ == "__main__":
    main()
