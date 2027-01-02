"""The owned-write primitive, moved from the board CRUD to ``genesis.db.owned_write``.

Board's own tests (``test_board_crud.py``) cover the behaviour and run
unchanged against the moved code. These pin that board still exposes the
very same objects (callers reach them as ``board_crud.<name>``, and a test
monkeypatches ``board_crud.owned_connection``), and the one entry the move
adds: a unit opened from a database file path, which must never create a
database that is not there.
"""

from __future__ import annotations

import aiosqlite
import pytest

from genesis.db import owned_write
from genesis.db.crud import board


def test_board_exposes_the_moved_objects_themselves():
    assert board.WriteBusy is owned_write.WriteBusy
    assert board.owned_connection is owned_write.owned_connection
    assert board._write_unit is owned_write._write_unit


async def test_a_unit_on_a_path_writes_to_that_file(tmp_path):
    path = tmp_path / "owned.db"
    async with aiosqlite.connect(str(path)) as setup:
        await setup.execute("CREATE TABLE t (x INTEGER)")
        await setup.commit()

    async with (
        owned_write.owned_connection_at(path) as own,
        owned_write._write_unit(own, "a test write"),
    ):
        await own.execute("INSERT INTO t VALUES (7)")

    async with aiosqlite.connect(str(path)) as check:
        rows = await (await check.execute("SELECT x FROM t")).fetchall()
    assert [r[0] for r in rows] == [7]


async def test_a_path_with_no_database_is_refused_and_not_created(tmp_path):
    path = tmp_path / "absent" / "genesis.db"
    with pytest.raises(Exception):  # noqa: B017 - sqlite's "unable to open" error
        async with owned_write.owned_connection_at(path):
            pass
    assert not path.exists()
    assert not path.parent.exists()


async def test_a_unit_on_a_path_rolls_back_on_error(tmp_path):
    path = tmp_path / "owned.db"
    async with aiosqlite.connect(str(path)) as setup:
        await setup.execute("CREATE TABLE t (x INTEGER)")
        await setup.commit()

    with pytest.raises(RuntimeError):
        async with (
            owned_write.owned_connection_at(path) as own,
            owned_write._write_unit(own, "a test write"),
        ):
            await own.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("boom")

    async with aiosqlite.connect(str(path)) as check:
        rows = await (await check.execute("SELECT COUNT(*) FROM t")).fetchall()
    assert rows[0][0] == 0
