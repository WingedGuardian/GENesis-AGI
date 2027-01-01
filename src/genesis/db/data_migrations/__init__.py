"""Data-migration framework (WS-C).

Once-per-install backfills/transforms of NON-schema state — Qdrant payloads,
entity graphs — that schema migrations (``db/migrations/``) can't express.
Each module is named ``d`` + a UTC timestamp — ``dYYYYMMDDHHMMSS_desc.py``,
from ``date -u +%Y%m%d%H%M%S`` (the legacy ``d0001``-``d0011`` ids are frozen;
see ``db/migrations/runner.py`` for why new ids are timestamps). Each exposes:

    requires_operator: bool = False   # optional; True => auto-runner skips it
    def migrate() -> dict:  ...        # sync or async, idempotent; returns a summary
    def verify() -> bool:   ...        # sync or async; True iff the goal is now satisfied

The runner (``runner.py``) claims each migration's ledger row atomically,
runs ``migrate()`` then ``verify()``, offloading synchronous functions, and records
completed/failed. Idempotency is each migration's own contract — a re-run on
an already-migrated install must be a clean no-op (this is how a lagging peer
install self-heals on its next pull+restart, with no control plane).

Migrations run POST-boot on their own sync connection, CONCURRENTLY with the
live server. SQLite (WAL) has a single writer, and the server waits only 5s for
the write lock — so a bulk migration that loops over many rows in ONE
transaction starves every server write for the loop's duration (regression:
d0006 held it ~13s, #1179). **A migration that writes more than a handful of
rows in a loop MUST drive its writes through ``_util.commit_in_batches`` (commits
per batch, releasing the lock between them) rather than a single trailing
``commit()``.** Do any slow per-row work (disk/network I/O) BEFORE opening the
write connection (see d0005/d0006 for the read-first-then-batched-write shape).
"""
