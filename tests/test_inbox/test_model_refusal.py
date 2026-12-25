"""A model refusal on an inbox evaluation is not a thin success.

The batch must not be baselined (the item was never evaluated), the item
fails for the retry lane with the refusal named, and the session row records
the ``refused`` outcome instead of an unreported clean exit.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest

from genesis.cc.types import CCOutput
from genesis.db.crud import inbox_items
from genesis.db.schema import create_all_tables
from genesis.inbox import batch_runner


@pytest.fixture
async def db():
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    await create_all_tables(conn)
    yield conn
    await conn.close()


async def _item(db):
    await inbox_items.create(
        db,
        id="item-1",
        file_path="/inbox/a.md",
        content_hash="h",
        status="pending",
        created_at="2026-10-02T00:00:00+00:00",
        batch_items=inbox_items.serialize_batch_items(["https://example.com/a"]),
    )
    return SimpleNamespace(
        id="item-1", file_path="/inbox/a.md", content="see https://example.com/a"
    )


def _output(text: str, stop_reason: str) -> CCOutput:
    return CCOutput(
        session_id="cc-1",
        text=text,
        model_used="sonnet",
        cost_usd=0.0,
        input_tokens=1,
        output_tokens=1,
        duration_ms=10,
        exit_code=0,
        stop_reason=stop_reason,
    )


@pytest.mark.parametrize(
    "text",
    ["I cannot help evaluate this content.", ""],
    ids=["refusal-text", "empty-refusal"],
)
@pytest.mark.asyncio
async def test_a_refused_batch_is_failed_not_baselined(db, monkeypatch, text):
    item = await _item(db)
    run = AsyncMock(return_value=_output(text, "refusal"))
    monkeypatch.setattr(batch_runner, "run_with_overload_retry", run)
    manager = SimpleNamespace(
        create_background=AsyncMock(return_value={"id": "sess-1"}),
        complete=AsyncMock(),
        fail=AsyncMock(),
    )
    monitor = SimpleNamespace(
        _db=db,
        _session_manager=manager,
        _invoker=object(),
        _build_prompt=MagicMock(return_value="synthetic input"),
        _build_invocation=MagicMock(return_value=object()),
        _event_bus=None,
    )
    errors = []
    completed = await batch_runner.run_one_batch(
        monitor,
        item,
        model="synthetic",
        effort="low",
        system_prompt=None,
        now_iso="now",
        errors=errors,
    )

    assert completed is False
    row = await inbox_items.get_by_id(db, "item-1")
    assert row["status"] == "failed"
    assert row["error_message"].startswith("model_refusal")
    # The failed evaluation spends retry budget like any other failure.
    assert row["retry_count"] == 1
    # Never baselined: the item's content was not evaluated.
    assert row["evaluated_content"] is None
    manager.complete.assert_awaited_once_with(
        "sess-1", outcome="refused", outcome_reason="model_refusal"
    )
    manager.fail.assert_not_awaited()
    assert any("model_refusal" in e for e in errors)
