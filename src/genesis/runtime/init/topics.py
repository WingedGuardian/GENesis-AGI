"""Start kick: reconcile configuration topics with install configuration (topic spec D-4).

Runs in the background at every runtime bootstrap (the server, the bridge and
any other process that bootstraps), so a peer, roster model or agent peer
configured since the last start gets its topic and a removed one retires. It
opens its own read-write connection: the reconcile decides from what it reads,
so it runs as one ``BEGIN IMMEDIATE`` transaction, which the shared connection
cannot hold. It never fails or delays a start: any error is logged and the next
start retries.
"""

from __future__ import annotations

import logging

from genesis.db.connection import MIGRATION_BUSY_TIMEOUT_MS, connect_aiosqlite_rw
from genesis.env import genesis_db_path
from genesis.memory import topic_config

logger = logging.getLogger(__name__)


async def reconcile_config_topics() -> None:
    """Run the configuration-topic reconciler on a connection of its own. Never raises."""
    try:
        async with connect_aiosqlite_rw(genesis_db_path(), existing_only=True) as db:
            # Background work: wait out the server's writers rather than fail.
            await db.execute(f"PRAGMA busy_timeout = {MIGRATION_BUSY_TIMEOUT_MS}")
            counts = await topic_config.ensure_config_topics(db)
    except Exception as exc:
        logger.warning("Configuration topics not reconciled this start: %s", exc, exc_info=True)
        return
    logger.info("Configuration topics reconciled: %s", counts)
