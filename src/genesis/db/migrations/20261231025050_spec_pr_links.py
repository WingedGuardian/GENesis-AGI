"""Add ``spec_pr_links``: which pull requests name which spec.

A spec is a file in the specs folder and is its own record; the only stored
data about it is this table of links, so the spec list can tell a spec no pull
request has named from one being built, merged, or started and abandoned.

The repo-pulse worker is the only writer. Each run reads every pull request
whose body carries a ``Spec:`` line with one GitHub search and, only when that
read is complete, replaces every row in one transaction, stamping each with the
read's id. Nothing else writes here, and nothing is appended over time.

New-Store Gate: ``pr_verifications`` holds merged pull requests only, has no
spec name, and its rows' lifecycle belongs to validators; ``repo_pulse_runs``
is run telemetry pruned at 45 days; the open-PR cache file holds open pull
requests only, capped and with no body; a follow-up row per spec was ruled out
by the owner. Retention: the table is replaced whole on every complete read,
so it holds as many rows as there are pull requests with a ``Spec:`` line, and
no prune is needed. Backed up with genesis.db.

Additive and idempotent; the DDL is the canonical one in ``schema/_tables.py``,
read from there so the two build paths cannot drift.
"""

from __future__ import annotations

import aiosqlite

from genesis.db.schema._tables import TABLES


async def up(db: aiosqlite.Connection) -> None:
    await db.execute(TABLES["spec_pr_links"])


async def down(db: aiosqlite.Connection) -> None:
    """Destructive (dev/test affordance, not a production rollback path)."""
    await db.execute("DROP TABLE IF EXISTS spec_pr_links")
