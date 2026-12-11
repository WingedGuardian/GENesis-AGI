"""The owner hears when the steering rules near their session part's room (#2862)."""

from __future__ import annotations

from pathlib import Path

import aiosqlite
import pytest

from genesis.db.schema import create_all_tables
from genesis.identity import steering_size

FIRST, STEP, ROOM = steering_size.FIRST_STEP, steering_size.STEP, steering_size.STEERING_ROOM


def test_the_first_step_is_four_fifths_of_the_room():
    assert round(0.8 * ROOM) == FIRST
    assert STEP == 1_000


@pytest.mark.parametrize(
    ("n", "step"),
    [
        (0, None),
        (FIRST - 1, None),
        (FIRST, FIRST),
        (FIRST + STEP - 1, FIRST),
        (FIRST + STEP, FIRST + STEP),
        (ROOM - 1, FIRST + STEP),  # still the last step under the room
        (ROOM, ROOM),  # the room is a step of its own
        (ROOM + STEP - 1, ROOM),
        (ROOM + STEP, ROOM + STEP),
    ],
)
def test_step_for(n, step):
    assert steering_size.step_for(n) == step


def test_size_is_counted_in_utf16_units():
    assert steering_size.size("a\U0001f600") == 3
    assert steering_size.size(None) == 0


def test_assess_below_the_first_step_is_quiet(tmp_path):
    assert steering_size.assess("x" * (FIRST - 1), tmp_path / "L") is None
    assert steering_size.assess(None, tmp_path / "L") is None


def test_assess_names_the_share_and_the_local_file(tmp_path):
    alert = steering_size.assess("x" * (FIRST + 5), tmp_path / "STEERING.local.md")
    assert alert.step == FIRST and alert.priority == "high"
    local = tmp_path / "STEERING.local.md"
    assert alert.message.startswith(f"Trim {local}: steering is 80% of its session room. ")
    assert "Past 100%" in alert.message and "the file keeps them all" in alert.message


@pytest.mark.parametrize("n", [ROOM, ROOM + 139, ROOM + STEP])
def test_assess_at_or_over_the_room_is_critical(tmp_path, n):
    alert = steering_size.assess("x" * n, tmp_path / "L")
    assert alert.step >= ROOM and alert.priority == "critical"
    assert "Sessions now miss some rules" in alert.message


@pytest.mark.parametrize("dirlen", [118, 159])
def test_the_delivered_200_characters_keep_the_whole_path(dirlen):
    """The morning report and the critical sweep both keep 200 characters."""
    local = Path("/" + "p" * dirlen) / "STEERING.local.md"
    for n in (FIRST, ROOM):
        assert str(local) in steering_size.assess("x" * n, local).message[:200]


# ── the awareness check, against a real observations table ──────────────


@pytest.fixture
async def db():
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    await create_all_tables(conn)
    yield conn
    await conn.close()


def _ident(tmp_path: Path, local_chars: int) -> Path:
    ident = tmp_path / "identity"
    ident.mkdir(exist_ok=True)
    (ident / "STEERING.md").write_text("# Steering\n")
    (ident / "STEERING.local.md").write_text("---\n\n" + "r" * local_chars + "\n")
    return ident


async def _open(db):
    cursor = await db.execute(
        "SELECT id, content, priority, expires_at, surfaced_at FROM observations "
        "WHERE source = ? AND resolved = 0",
        (steering_size.SOURCE,),
    )
    return [dict(r) for r in await cursor.fetchall()]


async def _surface(db):
    await db.execute(
        "UPDATE observations SET surfaced_at = '2026-12-03T00:00:00+00:00', surfaced_count = 1 "
        "WHERE source = ? AND resolved = 0",
        (steering_size.SOURCE,),
    )
    await db.commit()


@pytest.mark.asyncio
async def test_the_check_raises_moves_and_resolves_one_alert(db, tmp_path):
    ident = _ident(tmp_path, FIRST - 100)
    await steering_size.check_steering_size(db, ident)
    assert await _open(db) == []

    _ident(tmp_path, FIRST + 10)
    await steering_size.check_steering_size(db, ident)
    await steering_size.check_steering_size(db, ident)  # the same step: no second row
    [row] = await _open(db)
    assert "steering is 80%" in row["content"] and row["priority"] == "high"
    assert row["expires_at"] > "2030"  # open until the check resolves it

    _ident(tmp_path, FIRST + STEP + 10)  # the next step replaces it
    await steering_size.check_steering_size(db, ident)
    [row] = await _open(db)
    assert "steering is 91%" in row["content"]

    _ident(tmp_path, ROOM + 10)  # the room: critical
    await steering_size.check_steering_size(db, ident)
    [row] = await _open(db)
    assert row["priority"] == "critical"

    _ident(tmp_path, FIRST + 10)  # a shrink to a lower step replaces it too
    await steering_size.check_steering_size(db, ident)
    [row] = await _open(db)
    assert "steering is 80%" in row["content"]

    _ident(tmp_path, 10)  # back under 80%: resolved
    await steering_size.check_steering_size(db, ident)
    assert await _open(db) == []


@pytest.mark.asyncio
async def test_a_step_up_is_news_and_a_step_down_is_not(db, tmp_path):
    ident = _ident(tmp_path, FIRST + STEP + 10)
    await steering_size.check_steering_size(db, ident)
    await _surface(db)  # the owner has seen the 91% alert
    _ident(tmp_path, FIRST + 10)
    await steering_size.check_steering_size(db, ident)
    [row] = await _open(db)
    assert row["surfaced_at"] is not None  # a shrink is not announced again
    _ident(tmp_path, FIRST + STEP + 10)
    await steering_size.check_steering_size(db, ident)
    [row] = await _open(db)
    assert row["surfaced_at"] is None  # growth past a step is


@pytest.mark.asyncio
async def test_a_failure_after_the_new_row_leaves_the_old_alert_open(db, tmp_path, monkeypatch):
    """The new row is written before the old one is retired, so a failure in
    between never leaves no alert open (which would announce it again)."""
    from genesis.db.crud import observations

    ident = _ident(tmp_path, FIRST + 10)
    await steering_size.check_steering_size(db, ident)

    async def fail(*a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(observations, "supersede_except_hash", fail)
    _ident(tmp_path, FIRST + STEP + 10)
    await steering_size.check_steering_size(db, ident)
    assert len(await _open(db)) == 2  # both open; the next tick retires the old one


@pytest.mark.asyncio
async def test_an_unreadable_steering_neither_alerts_nor_resolves(db, tmp_path):
    ident = _ident(tmp_path, FIRST + 10)
    await steering_size.check_steering_size(db, ident)
    assert len(await _open(db)) == 1
    (ident / "STEERING.local.md").write_bytes(b"---\n\n\xff\xfe bad utf-8\n")
    await steering_size.check_steering_size(db, ident)
    assert len(await _open(db)) == 1


@pytest.mark.asyncio
async def test_no_db_and_a_failing_db_never_raise(tmp_path):
    ident = _ident(tmp_path, FIRST + 10)
    await steering_size.check_steering_size(None, ident)

    class _Broken:
        async def execute(self, *a, **k):
            raise RuntimeError("db gone")

    await steering_size.check_steering_size(_Broken(), ident)


def test_the_awareness_tick_runs_the_check():
    import inspect

    from genesis.awareness import loop

    assert "await check_steering_size(self._db)" in inspect.getsource(loop)


@pytest.mark.asyncio
async def test_a_crossing_to_critical_pages_even_after_a_failed_supersede(
    db, tmp_path, monkeypatch
):
    """With two rows open (a supersede failed), the step compared is the newest
    row's, the one carry_surfacing copies from: a crossing up to critical is
    never marked as already surfaced."""
    from genesis.db.crud import observations

    ident = _ident(tmp_path, ROOM + STEP + 10)
    await steering_size.check_steering_size(db, ident)
    await _surface(db)  # the critical page went out
    real = observations.supersede_except_hash

    async def fail(*a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(observations, "supersede_except_hash", fail)
    _ident(tmp_path, FIRST + STEP + 10)  # shrink to a high step; the supersede fails
    await steering_size.check_steering_size(db, ident)
    monkeypatch.setattr(observations, "supersede_except_hash", real)
    _ident(tmp_path, ROOM + 10)  # back over the room
    await steering_size.check_steering_size(db, ident)
    [row] = await _open(db)
    assert row["priority"] == "critical" and row["surfaced_at"] is None


@pytest.mark.asyncio
async def test_a_shrink_between_critical_steps_does_not_page_again(db, tmp_path):
    ident = _ident(tmp_path, ROOM + STEP + 10)
    await steering_size.check_steering_size(db, ident)
    await _surface(db)
    _ident(tmp_path, ROOM + 10)
    await steering_size.check_steering_size(db, ident)
    [row] = await _open(db)
    assert row["priority"] == "critical" and row["surfaced_at"] is not None


@pytest.mark.asyncio
async def test_regrowth_to_the_same_critical_step_after_a_failed_supersede_pages(
    db, tmp_path, monkeypatch
):
    """The surfaced critical row a failed supersede left open is not reused:
    growing back to its step writes a fresh, unsurfaced critical row, as it
    does when the supersede worked."""
    from genesis.db.crud import observations

    ident = _ident(tmp_path, ROOM + 10)
    await steering_size.check_steering_size(db, ident)
    await _surface(db)  # the critical page went out
    real = observations.supersede_except_hash

    async def fail(*a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(observations, "supersede_except_hash", fail)
    _ident(tmp_path, FIRST + STEP + 10)  # shrink to a high step; the supersede fails
    await steering_size.check_steering_size(db, ident)
    assert len(await _open(db)) == 2
    monkeypatch.setattr(observations, "supersede_except_hash", real)
    _ident(tmp_path, ROOM + 10)  # back to the same critical step
    await steering_size.check_steering_size(db, ident)
    [row] = await _open(db)
    assert row["priority"] == "critical" and row["surfaced_at"] is None


@pytest.mark.asyncio
async def test_a_shrink_of_any_size_is_not_announced_again(db, tmp_path):
    """How far below its old step the text shrank does not matter."""
    ident = _ident(tmp_path, ROOM + 101 * STEP + 10)
    await steering_size.check_steering_size(db, ident)
    await _surface(db)
    _ident(tmp_path, ROOM + 10)
    await steering_size.check_steering_size(db, ident)
    [row] = await _open(db)
    assert row["priority"] == "critical" and row["surfaced_at"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("old_key", ["steering_size:10100", "0f3a" * 16])
async def test_growth_from_a_step_off_todays_grid_is_announced(db, tmp_path, old_key):
    """A row from another step grid (a retuned room, an older key) is never
    taken for a shrink: growth past it pages."""
    from genesis.db.crud import observations

    await observations.create(
        db,
        id="old",
        source=steering_size.SOURCE,
        type="infrastructure_alert",
        content="old",
        priority="critical",
        created_at="2026-12-01T00:00:00+00:00",
        content_hash=old_key,
    )
    await _surface(db)
    ident = _ident(tmp_path, ROOM + 3 * STEP + 10)
    await steering_size.check_steering_size(db, ident)
    [row] = await _open(db)
    assert row["priority"] == "critical" and row["surfaced_at"] is None


@pytest.mark.asyncio
async def test_a_failed_create_after_a_step_change_leaves_the_old_alert_open(
    db, tmp_path, monkeypatch
):
    from genesis.db.crud import observations

    ident = _ident(tmp_path, FIRST + 10)
    await steering_size.check_steering_size(db, ident)

    async def fail(*a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(observations, "create", fail)
    _ident(tmp_path, FIRST + STEP + 10)
    await steering_size.check_steering_size(db, ident)
    [row] = await _open(db)
    assert "steering is 80%" in row["content"]
