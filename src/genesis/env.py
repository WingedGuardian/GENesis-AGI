"""Shared environment and path resolution for Genesis runtime.

Centralizes machine-specific defaults so runtime code does not hardcode one
developer's home directory, LAN topology, or venv layout.

Configuration precedence (highest to lowest):
  1. Environment variable (e.g. OLLAMA_URL)
  2. ~/.genesis/config/genesis.yaml  (local install config)
  3. Hardcoded default (safe for a fresh clone)

Exception: ``user_timezone()`` deliberately inverts this to FILE-first
(genesis.yaml -> USER_TIMEZONE env fallback -> UTC) because timezone is the one
setting with a live, dashboard-owned mutation surface; see its docstring.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_DEFAULT_QDRANT_URL = "http://localhost:6333"
_DEFAULT_OLLAMA_URL = "http://localhost:11434"
_DEFAULT_LM_STUDIO_URL = "http://localhost:1234/v1"

# ---------------------------------------------------------------------------
# Local config overlay — ~/.genesis/config/genesis.yaml
# ---------------------------------------------------------------------------

_LOCAL_CONFIG: dict | None = None
_LOCAL_CONFIG_LOADED: bool = False


def _invalidate_local_config() -> None:
    """Clear the cached local config so next access re-reads from disk."""
    global _LOCAL_CONFIG, _LOCAL_CONFIG_LOADED
    _LOCAL_CONFIG = None
    _LOCAL_CONFIG_LOADED = False


def _local_config() -> dict:
    """Load ~/.genesis/config/genesis.yaml (cached after first call).

    Returns an empty dict if the file is absent or unreadable — all callers
    must fall through to their hardcoded defaults gracefully.
    """
    global _LOCAL_CONFIG, _LOCAL_CONFIG_LOADED
    if _LOCAL_CONFIG_LOADED:
        # Normalized on the CACHED path too, not just after a load: this function
        # has two returns, and guarding only the loader would leave the one that
        # serves every call after the first unprotected.
        return _LOCAL_CONFIG if isinstance(_LOCAL_CONFIG, dict) else {}
    _LOCAL_CONFIG_LOADED = True
    cfg_path = Path.home() / ".genesis" / "config" / "genesis.yaml"
    if not cfg_path.is_file():
        _LOCAL_CONFIG = {}
        return {}
    try:
        import yaml  # noqa: PLC0415 — lazy import, yaml is always available

        with cfg_path.open() as fh:
            loaded = yaml.safe_load(fh)
        # `or {}` alone covers a null/empty file but KEEPS a truthy non-mapping
        # root (a yaml list, or a bare scalar from a stray edit), and every caller
        # below then calls `.get` on it. Hand-edited file, documented graceful
        # contract: anything that is not a mapping is treated as absent.
        #
        # AND IT SAYS SO. Discarding the whole file silently is the same defect the
        # section guard was fixed for, one level up: an accidental top-level list
        # still CONTAINS the operator's settings, so `{}` throws away a declared
        # policy — including the opt-out that stops recall using the paid lane —
        # and `_local_section` never gets the chance to warn, because there is no
        # section left to be malformed. Before this normalization the resulting
        # exception at least surfaced a memory-bootstrap degradation; a quiet
        # fallback is worse than the crash it replaced unless it is announced.
        if loaded is not None and not isinstance(loaded, dict):
            logger.warning(
                "genesis.yaml root is %s, not a mapping — the ENTIRE file is being "
                "ignored and every setting falls back to its default. Nothing in it "
                "is in force. Fix the file (its top level must be a mapping) to "
                "restore your declared policy. Path: %s",
                type(loaded).__name__,
                cfg_path,
            )
        _LOCAL_CONFIG = loaded if isinstance(loaded, dict) else {}
    except Exception:
        logger.warning("Failed to load local config from %s", cfg_path, exc_info=True)
        _LOCAL_CONFIG = {}
    return _LOCAL_CONFIG


#: The spellings every env-var branch in this module already treats as FALSE.
#: Kept as one set so the yaml branch cannot drift from the environment branch.
_FALSEY_TOKENS = frozenset({"0", "false", "no", "off"})


def _yaml_bool(value: object) -> bool:
    """Interpret a yaml scalar as a boolean the SAME way the env branch does.

    ``bool()`` alone is wrong here and the failure is silent: PyYAML returns a
    plain string for a QUOTED scalar, so ``embed_priority_tier: "false"`` is a
    non-empty string and ``bool()`` reads it as TRUE — the opposite of what the
    operator wrote, and in that particular case it keeps the PAID lane running.
    The same yaml written unquoted parses to a real ``False``, so the meaning of
    an identical setting would depend on quoting alone; written in secrets.env
    instead, the env branch already reads it correctly. Three spellings of one
    intention must not disagree.

    Strings are matched case-insensitively against the same token set the env
    branches use; every other type falls back to ``bool()`` (a real yaml
    ``false``, ``0``, an empty list — all already correct under it).
    """
    if isinstance(value, str):
        stripped = value.strip()
        # EMPTY IS FALSE, and this branch has to say so explicitly. The token set
        # below answers "is this one of the words meaning no", and an empty string
        # is in none of them — so without this line `ollama_enabled: ""` would read
        # as TRUE, where the `bool()` it replaced correctly read it as False. That
        # is a regression this helper would have introduced while fixing its
        # sibling: `embed_priority_tier: ""` would silently select the PAID lane.
        # An empty value is an absent value, not an affirmation.
        if not stripped:
            return False
        return stripped.lower() not in _FALSEY_TOKENS
    return bool(value)


def _local_section(name: str) -> dict:
    """Return the named local-config section, or ``{}`` if it is not a mapping.

    Every accessor that reads a nested key MUST go through this rather than
    ``_local_config().get(name, {})``. That spelling supplies its default only
    for a MISSING key, so both shapes a hand-edited yaml actually produces —
    ``memory:`` with the child commented out (loads as ``None``) and
    ``memory: enabled`` (loads as ``str``) — survive it and raise AttributeError
    on the next ``.get``.

    That raise is not contained. ``runtime/init/memory.py`` catches ``Exception``
    around the memory bootstrap and records an init degradation, so a one-line
    typo in the user-editable config silently runs the whole install with no
    vector memory — while ``_local_config``'s docstring promises callers fall
    through to their defaults gracefully.
    """
    section = _local_config().get(name)
    if section is not None and not isinstance(section, dict):
        # Never discard a declared policy SILENTLY. Two of the settings under here
        # fail toward spending money (the paid embedding lane) and toward running an
        # autonomous job the operator switched off, so "your config was ignored" has
        # to be visible. Matches the existing precedent for an unreadable-but-present
        # setting elsewhere in the tree: enforce the default, and say so.
        logger.warning(
            "genesis.yaml section %r is %s, not a mapping — ignoring it and using the "
            "default for every setting under it. Fix the config to restore your "
            "declared policy.",
            name,
            type(section).__name__,
        )
    return section if isinstance(section, dict) else {}


def repo_root() -> Path:
    value = os.environ.get("GENESIS_REPO_ROOT")
    return Path(value).expanduser() if value else _REPO_ROOT


def venv_path() -> Path:
    """Resolve the Python venv used by Genesis services and MCP servers."""
    value = os.environ.get("VENV_PATH")
    if value:
        return Path(value).expanduser()
    return repo_root() / ".venv"


def secrets_path() -> Path:
    """The credentials file this process reads (order: ``genesis.secrets_location``)."""
    from genesis.secrets_location import resolve

    resolved = resolve(environ=os.environ, repo_root=repo_root())
    logger.debug("secrets_path → %s", resolved)
    return resolved


def genesis_db_path() -> Path:
    value = os.environ.get("GENESIS_DB_PATH")
    if value:
        return Path(value).expanduser()
    return repo_root() / "data" / "genesis.db"


def genesis_home() -> Path:
    """Resolve the Genesis runtime home (~/.genesis): output, sessions, config."""
    value = os.environ.get("GENESIS_HOME")
    return Path(value).expanduser() if value else Path.home() / ".genesis"


def falkordb_socket_path() -> Path:
    """Unix socket the graph engine listens on (``~/.genesis/falkordb/falkordb.sock``).

    Composed from ``genesis_home()`` so it honors ``GENESIS_HOME``, which is what
    lets a test point it at a tmp dir instead of the live engine. The path is a
    convention shared with the systemd unit template, which renders the same
    location — the unit is the writer, this is the reader, and they must agree.

    Socket-only by design: the engine runs with ``--port 0``, so there is no TCP
    URL accessor to pair with this one.
    """
    return genesis_home() / "falkordb" / "falkordb.sock"


def vault_socket_path() -> Path:
    """Unix socket of the payment-card vault service (``~/.genesis/run/payment_vault.sock``).

    genesis-server listens; ``python -m genesis vault`` connects. Its directory
    is the 0700 boundary (``~/.genesis`` itself is 0755). Composed from
    ``genesis_home()`` so tests redirect it to a tmp dir.
    """
    return genesis_home() / "run" / "payment_vault.sock"


def alert_queue_root() -> Path:
    """Durable alert-queue root for the CONTAINER side (``~/.genesis/alerts/queue``).

    Resolved via ``genesis_home()`` so it honors the ``GENESIS_HOME`` override.
    That lets the test suite isolate it to a tmp dir (see the
    ``_isolate_alert_queue`` conftest fixture) instead of writing real alerts the
    live server would drain to the owner's Telegram. The HOST guardian uses
    ``config.state_path/"alerts"/"queue"`` (a different, non-home path) and is
    unaffected by this resolver.
    """
    return genesis_home() / "alerts" / "queue"


def boundary_key_path() -> Path:
    """Path to the per-install secret that keys content-boundary ids.

    ``ContentSanitizer.wrap_content`` derives each wrap's marker id from this key
    and the content, so the same content always wraps identically (caches and
    duplicate checks keep working) while text inside a block cannot compute the
    id that would close it. Created once, mode 0600, by the sanitizer.
    """
    return genesis_home() / "boundary_key"


def mcp_credentials_dir() -> Path:
    """Directory of the shared MCP service's caller credentials (``~/.genesis/mcp_credentials``).

    Holds the static forwarder secret and one credential per external-client
    profile, each mode 0600 in a 0700 directory. Written only by
    ``genesis.caller_credentials.ensure_caller_credentials`` and read by its
    resolver and explicit forwarder. Composed from ``genesis_home()`` so tests redirect it.
    """
    return genesis_home() / "mcp_credentials"


def internal_api_token_path() -> Path:
    """Path to the persistent internal API token (generated once at server boot).

    Trusted loopback/host callers read this to authenticate to ``/api`` mutation
    endpoints when a dashboard password is set (see the dashboard auth gate).
    Distinct from the optional ``GENESIS_MCP_HTTP_TOKEN`` (the voice, OpenClaw
    and desk-brain HTTP surfaces) — this one always exists once the server has
    booted, so callers need no configuration.
    Written by the dashboard auth layer with mode 0600.
    """
    return genesis_home() / "internal_api_token"


def read_internal_api_token() -> str | None:
    """Return the internal API token, or ``None`` if absent / unreadable.

    Pure read — never generates (only the server does, at boot). A ``None`` here
    is correct on a fresh box where no dashboard password is set and the ``/api``
    mutation gate is inactive: callers simply send no bearer.
    """
    try:
        tok = internal_api_token_path().read_text().strip()
        return tok or None
    except OSError:
        return None


def bearer_token(name: str) -> str:
    """Return an operator-configured bearer token, or ``""`` when unconfigured.

    THE one reader for ``GENESIS_MCP_HTTP_TOKEN`` and ``GENESIS_DESK_TOKEN``.
    Stripped, so a quoted whitespace-only value in secrets.env counts as
    unconfigured everywhere. That agreement is the point (#2110): three readers
    once disagreed, and a whitespace-only value became the literal MCP HTTP
    secret while the dashboard treated the same value as absent. A test locks
    every other raw read of these names out of ``src/`` and ``scripts/``.

    A non-ASCII value is also unconfigured: see ``ascii_bearer``.
    """
    return ascii_bearer(os.environ.get(name, "").strip(), name)


_NON_ASCII_BEARER_WARNED: set[str] = set()


def ascii_bearer(value: str, label: str) -> str:
    """``value`` if it is ASCII, else ``""`` (unconfigured), warning once per label.

    HTTP fixes no charset for header values, so a non-ASCII token has more than
    one byte spelling (UTF-8, latin-1). Accepting several spellings lets two
    different configured tokens match the same bytes: a desk token ``ö`` sent as
    UTF-8 equals a broad token ``Ã¶`` sent as latin-1, which would open broad
    routes to a desk client. With ASCII tokens there is exactly one spelling.
    """
    if value.isascii():
        return value
    if label not in _NON_ASCII_BEARER_WARNED:
        _NON_ASCII_BEARER_WARNED.add(label)
        logger.warning(
            "%s contains non-ASCII characters and is ignored; bearer tokens must be ASCII",
            label,
        )
    return ""


def bearer_matches(presented: bytes, token: str) -> bool:
    """Constant-time check that ``presented`` (the bytes after ``Bearer ``) is
    ``token``. Configured tokens are ASCII (``ascii_bearer``), so there is one
    byte spelling to compare; a non-ASCII token never matches."""
    import hmac

    if not token or not token.isascii():
        return False
    return hmac.compare_digest(presented, token.encode("ascii"))


def memory_writebacks_off() -> bool:
    """True when retrieval write-backs (retrieved_count / last_retrieved_at
    bumps on recall) must be suppressed.

    Recall is read-mostly, not read-only: it mutates usage-tracking payloads in
    Qdrant and SQLite on every hit. That's correct in production (activation
    scoring reflects real usage) but wrong for evaluation harnesses reading a
    frozen memory snapshot — the eval bench (``genesis eval bench``) sets
    GENESIS_MEMORY_WRITEBACKS_OFF=1 in its MCP-server env so Genesis-arm
    recalls neither pollute the production Qdrant payloads (GENESIS_DB_PATH
    redirects only SQLite; Qdrant is shared) nor let earlier bench tasks
    re-rank memories for later ones. Default off: production unaffected.
    """
    return os.environ.get("GENESIS_MEMORY_WRITEBACKS_OFF", "").strip() in (
        "1",
        "true",
        "yes",
    )


def daily_budget_disabled() -> bool:
    """True when the per-provider daily budget ledger must be inert
    (kill switch). With the switch on, ``DailyBudgetLedger.exhausted()``
    is always False and ``record()`` no-ops — routing behaves exactly as
    before the feature existed. Read live per check, so toggling does not
    require a restart.
    """
    return os.environ.get("GENESIS_DAILY_BUDGET_DISABLED", "").strip() in (
        "1",
        "true",
        "yes",
    )


def memory_rerank_off() -> bool:
    """True when Voyage cross-encoder reranking on the MCP recall tools must be
    suppressed (kill switch).

    memory_recall / knowledge_recall / reference_lookup rerank by default once
    the retriever has a reranker. This env kill (plus the ``reranker`` mode in
    ``config/memory_recall.yaml``) lets an operator turn that tool-path rerank
    off — for a Voyage cost/latency/outage concern — without a restart or code
    change. Default off: reranking stays on. Does NOT gate the internal runtime
    context stack (its reranking predates this switch); unset ``API_KEY_VOYAGE``
    for a full stop.
    """
    return os.environ.get("GENESIS_MEMORY_RERANK_OFF", "").strip() in (
        "1",
        "true",
        "yes",
    )


def recall_read_pool_off() -> bool:
    """True when the recall read-connection pool must NOT be built (kill switch).

    Recall's read stages (FTS5, activation, enrich, breadcrumbs) normally run on
    a dedicated ``mode=ro`` connection pool so they stop queuing behind the whole
    server's writes on the shared ``SerializedConnection`` (follow-up ac27b693).
    This env kill makes the runtime skip building the pool — every recall read
    falls back to the shared connection (the pre-pool behavior) — without a code
    change. Default off: the pool is built.
    """
    return os.environ.get("GENESIS_RECALL_READ_POOL_OFF", "").strip() in (
        "1",
        "true",
        "yes",
    )


def recall_read_pool_size() -> int:
    """Size of the recall read-only connection pool (default from
    ``DEFAULT_READ_POOL_SIZE``).

    Each connection is one genuinely-parallel reader plus one OS thread and a
    modest page cache, so this bounds how many concurrent recall read-chains run
    in parallel before the next blocks on checkout. Tunable per install via
    ``GENESIS_RECALL_READ_POOL_SIZE``; the pool floors it at 1. A missing or
    non-integer value falls back to the default.
    """
    from genesis.db.connection import DEFAULT_READ_POOL_SIZE

    raw = os.environ.get("GENESIS_RECALL_READ_POOL_SIZE", "").strip()
    if not raw:
        return DEFAULT_READ_POOL_SIZE
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_READ_POOL_SIZE


def session_read_pool_size() -> int:
    """Size of the read pool in a PER-SESSION MCP child (not the server's).

    Deliberately a separate reader from :func:`recall_read_pool_size`, because the
    two callers differ in CARDINALITY, not just in taste: the server is one per
    box and fields every session's per-prompt recall, while an MCP child exists
    once PER CC SESSION and serves only that session's explicit ``memory_recall``
    calls. One host-derived number applied to both is multiplied by the number of
    live sessions — MEASURED with 6 children on an 8-core box, that is 56 pooled
    connections instead of 28.

    Tunable via ``GENESIS_SESSION_READ_POOL_SIZE``; the pool floors it at 1, and a
    missing or non-integer value falls back to the default. Set it explicitly on
    an install that genuinely runs concurrent tool calls within one session.
    """
    from genesis.db.connection import DEFAULT_SESSION_READ_POOL_SIZE

    # Precedence: the new per-session knob, then the LEGACY one, then the default.
    #
    # The legacy fallback is a compatibility obligation, not politeness. Before
    # the role split this process honoured GENESIS_RECALL_READ_POOL_SIZE, so an
    # install that set it to CONSTRAIN per-session resource use — say 1 — would
    # otherwise be silently RAISED to the new default on upgrade, in every live
    # MCP child at once. That is the opposite of what such an operator asked for,
    # and nothing would report it.
    for var in ("GENESIS_SESSION_READ_POOL_SIZE", "GENESIS_RECALL_READ_POOL_SIZE"):
        raw = os.environ.get(var, "").strip()
        if not raw:
            continue
        try:
            return int(raw)
        except ValueError:
            # A malformed value in the PREFERRED variable must not silently fall
            # through to the legacy one — that would let a typo change which knob
            # is in effect. Take the default, as the server-side reader does.
            return DEFAULT_SESSION_READ_POOL_SIZE
    return DEFAULT_SESSION_READ_POOL_SIZE


# SQLite busy_timeout default (ms). Defined HERE, not in db/connection.py: it is
# an env-tunable default (see db_busy_timeout_ms below), and env.py must sit
# below the db layer in the import graph — connection.py re-exports it for its
# historical importers (structural review on WS-1 PR-1).
BUSY_TIMEOUT_MS = 5000


def db_busy_timeout_ms() -> int:
    """SQLite ``busy_timeout`` (ms) for Genesis connections (default
    ``BUSY_TIMEOUT_MS``, 5000).

    How long SQLite itself waits for the WAL writer slot before surfacing
    "database is locked". Overridable via ``GENESIS_DB_BUSY_TIMEOUT_MS`` per
    PROCESS — the MCP child entrypoint raises it to 15s for itself (N MCP writer
    processes race ONE writer slot with no queue fairness; 5s loses to any
    server-side batch), while the server keeps the default. Floored at 100ms so
    a typo can't turn every contended write into an instant failure; missing or
    non-integer values fall back to the default. It lengthens how long a write
    WAITS — it never shortens or skips work.
    """
    raw = os.environ.get("GENESIS_DB_BUSY_TIMEOUT_MS", "").strip()
    if not raw:
        return BUSY_TIMEOUT_MS
    try:
        return max(100, int(raw))
    except ValueError:
        return BUSY_TIMEOUT_MS


def sqlite_slow_ms() -> int:
    """Threshold (ms) at which a timed SQLite statement is logged as slow
    (``genesis.db._slow_log``; default 1000).

    Overridable via ``GENESIS_SQLITE_SLOW_MS``; ``0`` or a negative value turns
    the log off. Missing or non-integer values fall back to the default. It only
    decides what is LOGGED — it never changes how a statement runs.
    """
    raw = os.environ.get("GENESIS_SQLITE_SLOW_MS", "").strip()
    if not raw:
        return 1000
    try:
        return int(raw)
    except ValueError:
        return 1000


def sqlite_txn_hold_ms() -> int:
    """Threshold (ms) at which a shared connection's write transaction, held
    open from its first write to its commit or rollback, is logged
    (``genesis.db._txn_hold``; default 1000).

    Overridable via ``GENESIS_SQLITE_TXN_HOLD_MS``; ``0`` or a negative value
    turns it off. Missing or non-integer values fall back to the default. It
    only decides what is LOGGED — it never changes how a transaction runs.
    """
    raw = os.environ.get("GENESIS_SQLITE_TXN_HOLD_MS", "").strip()
    if not raw:
        return 1000
    try:
        return int(raw)
    except ValueError:
        return 1000


def recall_rerank_gate_off() -> bool:
    """True when the recall rerank rate-gate + circuit-breaker must NOT be built
    (kill switch).

    Recall's Voyage rerank normally runs behind a shared rate gate (skip to the
    RRF+graph floor instead of burning a 429 when over Voyage's RPM) and a
    timeout-only circuit breaker (skip during a Voyage hang) — follow-up
    ac27b693, PR-3. This env kill makes the runtime skip building them, so the
    rerank call is unguarded exactly as before the change — no code change.
    Default off: the gate+breaker are built.
    """
    return os.environ.get("GENESIS_RECALL_RERANK_GATE_OFF", "").strip() in (
        "1",
        "true",
        "yes",
    )


def recall_rerank_rpm() -> int:
    """Requests-per-minute the recall rerank rate gate paces Voyage to.

    Voyage's free tier (no payment method) is 3 RPM; paid usage tiers are higher,
    so this is tunable per install via ``GENESIS_RECALL_RERANK_RPM`` rather than
    hardcoded (generalizability). Floored at 1; a missing/non-integer value falls
    back to the free-tier default of 3.
    """
    raw = os.environ.get("GENESIS_RECALL_RERANK_RPM", "").strip()
    if not raw:
        return 3
    try:
        return max(1, int(raw))
    except ValueError:
        return 3


def skill_gate_off() -> bool:
    """True when the skill-edit Critic must be suppressed entirely (kill switch).

    The skill-evolution pipeline screens self-proposed SKILL.md edits through a
    shadow Critic (``learning/skills/skill_edit_critic``) that logs a verdict
    but never blocks the edit. This env kill (plus the ``mode`` in
    ``config/skill_evolution_gate.yaml``) lets an operator stop the Critic — for
    a judge cost/latency/outage concern — without a restart or code change.
    Checked BEFORE the config mode, so it is a hard override. Default off: the
    Critic runs in shadow.
    """
    return os.environ.get("GENESIS_SKILL_EVOLUTION_GATE_OFF", "").strip() in (
        "1",
        "true",
        "yes",
    )


# A real deploy completes in minutes (update.sh's health-check phase caps at
# ~3 min). A state file whose start is older than this cutoff is a crashed or
# abandoned deploy, not a live one — treating it as stale bounds the (rare)
# PID-reuse window in which a leftover state file could otherwise suppress the
# watchdog's restart guard indefinitely.
_UPDATE_STALE_AFTER_S = 4 * 3600  # 4 hours


def _deploy_state_is_recent(state: dict) -> bool:
    """False if update_state.json's ``started_at`` is older than the stale cutoff.

    Absent/unparseable timestamp → True (fall back to PID liveness alone; never
    let a formatting quirk be the thing that suppresses the watchdog).
    """
    started_at = state.get("started_at")
    if not started_at:
        return True
    try:
        started = datetime.fromisoformat(started_at)
    except (ValueError, TypeError):
        return True
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return (datetime.now(UTC) - started).total_seconds() < _UPDATE_STALE_AFTER_S


def _marker_holder_live(pid: int) -> bool:
    """Is `pid` a LIVE holder of a deploy signal?

    ``os.kill(pid, 0)`` alone says yes for a zombie (a killed deploy its parent
    has not reaped), which kept the watchdog from reviving a down server until
    the parent reaped it. So: running and not a zombie. Nothing here compares
    clocks, so a wall-clock step can never make a live holder read as stale. A
    reused pid still reads as live; recording the holder's start tick with its
    pid is the complete fix (a marker format change for every writer, tracked
    separately). Where /proc cannot answer, liveness is all there is. Mirrors
    ``_deploy_marker_holder_live`` in scripts/lib/deploy_marker.sh.
    """
    if pid <= 1:  # 0 and -1 address process GROUPS; 1 is init (and AsyncMock().pid)
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat[stat.rindex(")") + 2 :].split()[0] != "Z"
    except (OSError, ValueError, IndexError):
        return True


#: As scripts/lib/update_state_guard.STATE_BYTES (a test holds them equal):
#: the state file is a few hundred bytes; one far over that no writer made.
UPDATE_STATE_BYTES = 1 << 20


def read_update_state(path: str | os.PathLike) -> bytes:
    """``update_state.json``'s bytes, read as the restart guard reads them
    (update_state_guard.read_state, #3964; the runtime cannot import that kit
    file, so this mirrors it and a parity test pins the two): never through a
    final symlink, never blocking on a FIFO, a regular file of at most
    UPDATE_STATE_BYTES. Raises OSError or ValueError otherwise."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{path} is not a regular file")
        chunks, size = [], 0
        while size <= UPDATE_STATE_BYTES and (chunk := os.read(fd, UPDATE_STATE_BYTES + 1 - size)):
            chunks.append(chunk)
            size += len(chunk)
    finally:
        os.close(fd)
    if size > UPDATE_STATE_BYTES:
        raise ValueError(f"{path} is over {UPDATE_STATE_BYTES} bytes")
    return b"".join(chunks)


def update_in_progress() -> bool:
    """True while a Genesis self-update (deploy) is actively running.

    Read by the autonomy watchdog to DEFER restarting genesis-server during a
    deploy. ``update.sh`` intentionally stops the server for its
    merge/bootstrap/migrate window; a mid-deploy revival takes the DB write lock
    and deadlocks bootstrap's procedure seed (incident IR-2). Two independent
    deploy signals are honored — either one alive → in progress:

    * ``~/.genesis/update_in_progress.pid`` — a bare-integer PID. Written by the
      dashboard-orchestrated update path (``dashboard/routes/updates.py``) and by
      ``scripts/restore.sh`` while it holds the server stopped to rebuild the DB
      (so the watchdog does not revive it into a half-built database). A CLI
      ``./scripts/update.sh`` run does not write it — it uses the state file
      below. Any writer is honored: only liveness is checked, never identity.
    * ``~/.genesis/update_state.json`` — ``{phase, pid, started_at, ...}`` written
      per-phase by ``update.sh::_write_state`` (the CLI path; the incident path).
      Counts only while ``phase != "done"`` (``done`` is written immediately
      before the file is removed) and ``started_at`` is recent.

    A signal counts only if its PID is > 1 (an ``AsyncMock().pid`` is 1) AND
    that process is a live holder of it (``_marker_holder_live``: running and not
    a zombie). Any dead / zombie / absent / corrupt / ``done`` / expired signal
    is treated as "no deploy", so a stale file can never permanently disable
    the watchdog. This check is defensive by contract: it
    NEVER raises into the caller (the watchdog restart path).
    """
    try:
        home = genesis_home()

        # Dashboard path: bare-int PID file (dashboard-only; absent for CLI runs).
        pid_file = home / "update_in_progress.pid"
        if pid_file.exists():
            try:
                pid = int(pid_file.read_text().strip())
                if pid > 1 and _marker_holder_live(pid):
                    return True
            except (ValueError, OSError):
                pass  # dead / zombie / invalid PID — not an active deploy

        # CLI path: update.sh state file with phase + owning PID + start time.
        state_file = home / "update_state.json"
        if state_file.exists() or state_file.is_symlink():
            try:
                # Bounded (#3964): a FIFO there must not block the caller, which
                # may hold update.lock (the dashboard's Dismiss).
                state = json.loads(read_update_state(state_file).decode("utf-8"))
            except (OSError, ValueError, RecursionError):
                state = None
            if (
                isinstance(state, dict)
                and state.get("phase") != "done"
                and _deploy_state_is_recent(state)
            ):
                pid = state.get("pid")
                if isinstance(pid, int) and pid > 1:
                    try:
                        if _marker_holder_live(pid):
                            return True
                    except OSError:
                        pass  # owning process gone — stale state file

        return False
    except Exception:  # never raise into the watchdog loop — fail open to "no deploy"
        logger.warning(
            "update_in_progress() check failed — assuming no deploy in progress",
            exc_info=True,
        )
        return False


def claude_home() -> Path:
    """Resolve the Claude Code home (~/.claude): plans, skills, projects."""
    value = os.environ.get("CLAUDE_HOME")
    return Path(value).expanduser() if value else Path.home() / ".claude"


def plans_dir() -> Path:
    """Working plan/roadmap docs (~/.claude/plans)."""
    value = os.environ.get("GENESIS_PLANS_DIR")
    return Path(value).expanduser() if value else claude_home() / "plans"


def output_dir() -> Path:
    """Genesis report/spec/content output (~/.genesis/output)."""
    value = os.environ.get("GENESIS_OUTPUT_DIR")
    return Path(value).expanduser() if value else genesis_home() / "output"


def specs_dir() -> Path:
    """Where specs live (~/.genesis/output/specs): the one place a spec is saved."""
    return output_dir() / "specs"


def voice_transcript_dir() -> Path:
    """Voice conversation transcripts (~/.genesis/voice-transcripts).

    Per-session CC-format JSONL written by the voice transcript writer and
    read incrementally by the memory extraction job. Deliberately outside
    both the repo tree and Claude Code's projects directory (so the CC
    resume picker never lists voice sessions).
    """
    value = os.environ.get("GENESIS_VOICE_TRANSCRIPT_DIR")
    return Path(value).expanduser() if value else genesis_home() / "voice-transcripts"


def cc_project_dir() -> str:
    """Claude Code project directory name, derived from repo root path.

    CC uses the absolute working directory path with / replaced by - as the
    project identifier.  E.g. ``/path/to/repo`` → ``-path-to-repo``.
    """
    override = os.environ.get("GENESIS_CC_PROJECT_ID")
    if override:
        return override
    return str(repo_root()).replace("/", "-")


def qdrant_url() -> str:
    return os.environ.get("QDRANT_URL", _DEFAULT_QDRANT_URL).strip()


def qdrant_health_url() -> str:
    return _join_url(qdrant_url(), "/healthz")


def qdrant_collections_url() -> str:
    return _join_url(qdrant_url(), "/collections")


def ollama_url() -> str:
    env_val = os.environ.get("OLLAMA_URL")
    if env_val:
        return env_val.strip()
    local_val = _local_section("network").get("ollama_url")
    if local_val:
        return str(local_val).strip()
    return _DEFAULT_OLLAMA_URL


def ollama_tags_url() -> str:
    return _join_url(ollama_url(), "/api/tags")


def ollama_embed_url() -> str:
    return _join_url(ollama_url(), "/api/embed")


def lm_studio_url() -> str:
    env_val = os.environ.get("LM_STUDIO_URL")
    if env_val:
        return env_val.strip()
    local_val = _local_section("network").get("lm_studio_url")
    if local_val:
        return str(local_val).strip()
    return _DEFAULT_LM_STUDIO_URL


def lm_studio_health_url() -> str:
    return os.environ.get("LM_STUDIO_HEALTH_URL", _join_url(lm_studio_url(), "/models")).strip()


def ollama_enabled() -> bool:
    """Check if Ollama local inference is enabled.

    Defaults to False (cloud-primary architecture). Set GENESIS_ENABLE_OLLAMA=true
    in secrets.env or network.ollama_enabled in ~/.genesis/config/genesis.yaml.
    """
    # Empty means unset (see embed_priority_tier): this lever decides whether
    # the Ollama rung joins the embedding chain, and the memory MCP child drops
    # empty secrets.env values, so "" must not mean "on" here alone.
    env_val = os.environ.get("GENESIS_ENABLE_OLLAMA")
    if env_val is not None and env_val.strip():
        return env_val.strip().lower() not in {"0", "false", "no", "off"}
    local_val = _local_section("network").get("ollama_enabled")
    if local_val is not None:
        return _yaml_bool(local_val)
    return False


def embed_priority_tier() -> bool:
    """Whether RECALL embeddings request DeepInfra's paid priority tier.

    Defaults to TRUE, and that default is a deliberate cost/quality call worth
    stating rather than burying.

    DeepInfra queues default-tier requests when a model is under load (their
    Priority Service Tier announcement, 2026-06-29). MEASURED 2026-09-04 on
    Qwen3-Embedding-0.6B: default 8.6-13.3s, priority ~650ms flat across input
    sizes. The proactive-recall route has a 4.5s deadline, so on the default
    tier recall failed 100% of the time — 20 of 20 through the live endpoint.

    The premium is 1.5x: $0.010 -> $0.015 per 1M tokens. MEASURED volume on this
    install is 217 recall requests in 24h at ~120 tokens each, so the difference
    is roughly HALF A CENT PER MONTH. Defaulting to False would ship a feature
    that does not work, to save an amount too small to measure — which the
    project's stated "quality over cost, always" principle rules out.

    Only the deadline-bound RECALL chain uses this. Storage embedding is a
    background write with no deadline and stays on the normal rate.

    Set GENESIS_EMBED_PRIORITY_TIER=false in secrets.env, or
    memory.embed_priority_tier: false in ~/.genesis/config/genesis.yaml, to opt
    out — recall then degrades to the keyword-only path whenever the queue runs
    deeper than the deadline.
    """
    # An EMPTY value is unset, not a vote: the memory MCP child drops empty
    # secrets.env values before they reach its environment, so treating "" as
    # an answer here would let the two processes resolve one setting apart.
    env_val = os.environ.get("GENESIS_EMBED_PRIORITY_TIER")
    if env_val is not None and env_val.strip():
        return env_val.strip().lower() not in {"0", "false", "no", "off"}
    # Via `_local_section`, which tolerates every shape a hand-edited yaml can
    # produce: the documented opt-out must not be able to break the thing it opts
    # out of. See that helper for what an unguarded read costs here specifically.
    local_val = _local_section("memory").get("embed_priority_tier")
    if local_val is not None:
        return _yaml_bool(local_val)
    return True


def embed_local_first() -> bool:
    """Whether embedding chains put the local backend (Ollama) ahead of cloud.

    Defaults to FALSE: cloud leads and Ollama is the fallback rung. Local
    embedding is inference, so on a host without a GPU every call burns CPU the
    rest of the system needs. MEASURED 2026-09-26 through the shipped chain, 20
    calls each: Ollama p50 2395.8ms, DeepInfra p50 207.8ms.

    This is an install-local preference, not a code decision: a host with a GPU,
    or one that wants embeddings to stay on the box, can flip it. It sets the
    order of every chain built without an explicit ``ollama_first`` (storage and
    recall alike). It never changes WHICH model writes; the chain stays in the
    corpus's vector space whatever the order (see
    ``EmbeddingProvider.build_chain``). Recall has a 4.5s deadline, so on a slow
    host local-first recall can push recall onto its keyword-only fallback.

    Set GENESIS_EMBED_LOCAL_FIRST=true in secrets.env, or
    memory.embed_local_first: true in ~/.genesis/config/genesis.yaml. Read when a
    chain is built, so a change takes effect on restart.
    """
    # Empty means unset, for the same reason as embed_priority_tier above.
    env_val = os.environ.get("GENESIS_EMBED_LOCAL_FIRST")
    if env_val is not None and env_val.strip():
        return _yaml_bool(env_val)
    local_val = _local_section("memory").get("embed_local_first")
    if local_val is not None:
        return _yaml_bool(local_val)
    return False


def embedding_cache_size_bytes() -> int:
    """Disk space target for the shared embedding cache."""
    default = 1_000_000_000
    value = _local_section("memory").get("embedding_cache_size_bytes", default)
    if type(value) is int and 0 < value < 2**63:
        return value
    logger.warning("Invalid memory.embedding_cache_size_bytes; using 1 GB")
    return default


def build_lane_enabled() -> bool:
    """Check if the autonomous capability-build lane is active.

    Defaults to False — the lane ships dark. When enabled, a ``build``
    verdict on a capability-notepad drop produces a one-tap greenlight
    card whose approval dispatches an autonomous build to a draft PR
    (never a merge). Set GENESIS_BUILD_LANE_ENABLED=true in secrets.env
    or build_lane.enabled in ~/.genesis/config/genesis.yaml. A flag flip
    requires a server restart to take effect (the poll loop is only
    spawned when enabled).
    """
    env_val = os.environ.get("GENESIS_BUILD_LANE_ENABLED")
    if env_val is not None:
        return env_val.strip().lower() not in {"0", "false", "no", "off"}
    local_val = _local_section("build_lane").get("enabled")
    if local_val is not None:
        return _yaml_bool(local_val)
    return False


def models_md_synthesis_enabled() -> bool:
    """Whether the weekly models.md synthesis job may run. Default ON.

    The job dispatches a CC session that refreshes the LOCAL models.md overlay
    (``~/.genesis/output/models.md``) from recent model-intelligence findings —
    it no longer commits to the tracked reference doc. This is the operator
    off-switch for that autonomous behavior (a CC-cost or catalog-noise
    concern), distinct from the global ``runtime.paused`` gate. Set
    ``GENESIS_MODELS_MD_SYNTHESIS_OFF=1`` in secrets.env or
    ``models_md_synthesis.enabled: false`` in ``~/.genesis/config/genesis.yaml``.
    The runner evaluates this per weekly tick, but a change takes effect only
    after a genesis-server restart: a running process's env is static and
    ``_local_config()`` caches the YAML parse for the process lifetime (same
    restart requirement as ``build_lane_enabled``). The weekly cadence leaves
    ample time to restart before the next run. Fails toward ON (env read can't
    raise, local config swallows).
    """
    env_val = os.environ.get("GENESIS_MODELS_MD_SYNTHESIS_OFF")
    if env_val is not None:
        # The env var names the OFF state: a truthy value DISABLES the job.
        return env_val.strip().lower() not in {"1", "true", "yes", "on"}
    local_val = _local_section("models_md_synthesis").get("enabled")
    if local_val is not None:
        return _yaml_bool(local_val)
    return True


def _valid_zone(name: str) -> bool:
    """True iff ``name`` resolves as an IANA zone (guards against typos)."""
    try:
        from zoneinfo import (  # noqa: PLC0415 — lazy; zoneinfo is stdlib
            ZoneInfo,
            ZoneInfoNotFoundError,
        )

        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return False


def user_timezone() -> str:
    """User's local timezone (IANA format).

    Precedence: genesis.yaml ``timezone`` → USER_TIMEZONE env var → UTC.
    Used by tz.py and any subsystem that formats timestamps for display.

    genesis.yaml is authoritative because timezone is the one setting with a
    live, dashboard-owned mutation surface: the Configuration-tab dropdown
    writes the file and ``tz.reload()`` picks it up without a restart. The
    ``USER_TIMEZONE`` env var is a DEPRECATED fallback, consulted only when the
    file has no ``timezone`` key (e.g. a standard install that never ran
    setup-local-config). This deliberately diverges from the env-first house
    convention (``github_user`` etc.) for that reason; a one-time seed migration
    (``db/migrations/0086``) copies a real env value into the file before this
    precedence took effect, so the flip preserves behavior on existing installs.
    """
    # A valid IANA zone is always a non-empty string that ``ZoneInfo`` accepts.
    # Accept ONLY that at each layer — a blank string, a non-string YAML scalar
    # (``timezone: no`` → False, ``0`` → int), or a TYPO (e.g. ``Amrica/Chicago``
    # written by a setup-local-config free-form prompt) is treated as unset and
    # falls through, rather than being returned and crashing the CronTrigger /
    # ZoneInfo consumers that trust this function's output.
    local_val = _local_config().get("timezone")
    if isinstance(local_val, str) and local_val.strip():
        candidate = local_val.strip()
        if _valid_zone(candidate):
            return candidate
        logger.warning(
            "genesis.yaml timezone %r is not a valid IANA zone — falling back; "
            "set a valid zone via the dashboard Timezone control.",
            candidate,
        )
    env_val = (os.environ.get("USER_TIMEZONE") or "").strip()
    if env_val and _valid_zone(env_val):
        return env_val
    return "UTC"


def github_user() -> str:
    """GitHub username for this Genesis install.

    Precedence: GENESIS_GITHUB_USER env var → local config → empty string.
    """
    env_val = os.environ.get("GENESIS_GITHUB_USER")
    if env_val:
        return env_val.strip()
    local_val = _local_section("github").get("user")
    if local_val:
        return str(local_val).strip()
    return ""


def github_public_repo() -> str:
    """Public GitHub repo name (without owner prefix).

    Precedence: GENESIS_GITHUB_PUBLIC_REPO env var → local config → "GENesis-AGI".
    """
    env_val = os.environ.get("GENESIS_GITHUB_PUBLIC_REPO")
    if env_val:
        return env_val.strip()
    local_val = _local_section("github").get("public_repo")
    if local_val:
        return str(local_val).strip()
    return "GENesis-AGI"


def deepinfra_api_key() -> str | None:
    return os.environ.get("API_KEY_DEEPINFRA", "").strip() or None


def dashscope_api_key() -> str | None:
    return os.environ.get("API_KEY_QWEN", "").strip() or None


def _join_url(base: str, path: str) -> str:
    parsed = urlsplit(base)
    if not parsed.scheme:
        return base.rstrip("/") + path
    joined_path = parsed.path.rstrip("/") + path
    return urlunsplit((parsed.scheme, parsed.netloc, joined_path, "", ""))
