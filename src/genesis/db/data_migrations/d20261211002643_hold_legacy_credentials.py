"""Convert pre-holdout credentials and retire their original searchable memories."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager

from genesis.db.connection import get_db
from genesis.db.crud import knowledge
from genesis.db.data_migrations._util import MigrationDependencyUnavailable
from genesis.db.request_database import settle_resource_task
from genesis.env import genesis_db_path
from genesis.memory import legacy_credentials
from genesis.memory.embeddings import EmbeddingProvider
from genesis.memory.knowledge_ingest import UnknownEntryKey, migrate_inline_credential
from genesis.memory.store import MemoryStore
from genesis.qdrant.collections import get_client


@asynccontextmanager
async def _database():
    db = await get_db(genesis_db_path(), existing_only=True, reconnect=False)
    try:
        yield db
    finally:
        await settle_resource_task(asyncio.create_task(db.close()))


@asynccontextmanager
async def _memory_store(db, *, embed: bool):
    resources = AsyncExitStack()

    async def open_client():
        client = await asyncio.to_thread(get_client)
        resources.push_async_callback(asyncio.to_thread, client.close)
        return client

    try:
        client = await settle_resource_task(asyncio.create_task(open_client()))

        def own_backend(backend):
            resources.push_async_callback(backend.aclose)

        backends = EmbeddingProvider.build_chain(on_backend_created=own_backend) if embed else []
        provider = EmbeddingProvider(backends=backends, cache_dir=None)
        yield MemoryStore(embedding_provider=provider, qdrant_client=client, db=db)
    finally:
        await settle_resource_task(asyncio.create_task(resources.aclose()))


async def migrate() -> dict[str, int]:
    async with _database() as db:
        unit_ids = await legacy_credentials.legacy_unit_ids(db)
        old_ids = await legacy_credentials.retirement_ids(db)
        summary = {"converted": 0, "retired": 0}
        if unit_ids or old_ids:
            async with _memory_store(db, embed=bool(unit_ids)) as store:
                for unit_id in unit_ids:
                    row = await knowledge.get(db, unit_id)
                    if row is None or row["secret_ref"] is not None:
                        continue
                    try:
                        await settle_resource_task(asyncio.create_task(
                            migrate_inline_credential(store=store, db=db, row=row)
                        ))
                    except (knowledge.CredentialKeyChanged, UnknownEntryKey):
                        # A live writer won. Completion checks the current row.
                        continue
                    except ValueError:
                        # Some old bodies cannot be converted losslessly.
                        # The aggregate unresolved count is sufficient here.
                        continue
                    summary["converted"] += 1
                # Discover again after conversion so a crash immediately after
                # publication has the same cleanup path as a successful sweep.
                for old_id in await legacy_credentials.retirement_ids(db):
                    if await legacy_credentials.retire(db, store, old_id):
                        summary["retired"] += 1
        inline, outstanding = await legacy_credentials.remaining(db)
    if inline or outstanding:
        raise MigrationDependencyUnavailable(
            f"legacy credential work remains: inline={inline}, retirement={outstanding}"
        )
    return summary


async def verify() -> bool:
    async with _database() as db:
        return await legacy_credentials.remaining(db) == (0, 0)
