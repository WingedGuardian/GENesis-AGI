"""Remote Genesis endpoints this install collects from, and what it collected."""

# Snapshot this migration. Later canonical schema changes need their own ID.
_REMOTES = """
CREATE TABLE IF NOT EXISTS peer_remotes (
    peer_id TEXT PRIMARY KEY REFERENCES peers(peer_id),
    url TEXT NOT NULL,
    token_name TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""
_COLLECTED = """
CREATE TABLE IF NOT EXISTS peer_collected (
    peer_id TEXT NOT NULL REFERENCES peers(peer_id),
    epoch TEXT NOT NULL,
    remote_message_id TEXT NOT NULL,
    remote_context_id TEXT NOT NULL,
    local_session_id TEXT,
    local_context_id TEXT,
    state TEXT NOT NULL CHECK(state IN ('limited','admitted','reply_pending','reply_held','replied','no_reply','failed')),
    detail TEXT,
    in_text TEXT,
    out_text TEXT,
    attempt INTEGER NOT NULL DEFAULT 1 CHECK(attempt IN (1,2)),
    owner_action TEXT CHECK(owner_action IN ('release','drop')),
    collected_at TEXT NOT NULL,
    admitted_at TEXT,
    acked_at TEXT,
    finished_at TEXT,
    reply_first_attempt_at TEXT,
    reply_alerted_at TEXT,
    PRIMARY KEY(peer_id,epoch,remote_message_id)
)
"""
_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_peer_collected_context ON peer_collected(peer_id, epoch, remote_context_id, collected_at)",
    "CREATE INDEX IF NOT EXISTS idx_peer_collected_state ON peer_collected(state, peer_id)",
)


async def up(db):
    await db.execute(_REMOTES)
    await db.execute(_COLLECTED)
    for ddl in _INDEXES:
        await db.execute(ddl)
