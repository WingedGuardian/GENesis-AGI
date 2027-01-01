"""The dead-letter expiry job, and the absence of a replay job (#6119).

Expiry is the only way a dead-letter row leaves ``pending``, so its
registration is pinned here: a dropped ``add_job`` would leave rows pending
forever with every other test still green. The same job then deletes finished
rows past their retention (#6157); its ordering and failure isolation are
pinned here too. Uses a real AsyncIOScheduler and a
stub runtime; no full runtime init.
"""

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

import genesis
from genesis.db.crud import dead_letter as dl_crud
from genesis.routing.dead_letter import DeadLetterQueue
from genesis.runtime.init.learning import _wire_dead_letter_expiry_job


class _StubRT:
    def __init__(self, dead_letter_queue=None):
        self._dead_letter_queue = dead_letter_queue
        self.successes: list[str] = []
        self.failures: list[str] = []
        self.errors: list[str | None] = []

    def record_job_success(self, name, *_a):
        self.successes.append(name)

    def record_job_failure(self, name, error=None, **_kw):
        self.failures.append(name)
        self.errors.append(error)


def _wired(rt) -> AsyncIOScheduler:
    sched = AsyncIOScheduler()
    _wire_dead_letter_expiry_job(sched, rt)
    sched.start(paused=True)  # flush pending jobs into the jobstore without firing them
    return sched


@pytest.mark.asyncio
async def test_the_expiry_job_is_registered_to_run_every_hour():
    sched = _wired(_StubRT())
    try:
        job = sched.get_job("dead_letter_expiry")
        assert job is not None
        assert isinstance(job.trigger, CronTrigger)
        start = datetime(2026, 3, 4, 0, 0, tzinfo=job.trigger.timezone)
        fires = []
        previous = None
        moment = start
        for _ in range(5):
            previous = job.trigger.get_next_fire_time(previous, moment)
            fires.append(previous)
            moment = previous + timedelta(seconds=1)
        gaps = {b - a for a, b in zip(fires, fires[1:], strict=False)}
        assert gaps == {timedelta(hours=1)}
    finally:
        sched.shutdown(wait=False)


@pytest.mark.asyncio
async def test_the_job_expires_rows_past_their_ttl_and_records_success(db):
    written_at = datetime.now(UTC) - timedelta(hours=7)
    old = DeadLetterQueue(db, clock=lambda: written_at)
    stale = await old.enqueue(
        "chain_exhausted:site_a",
        {"call_site_id": "site_a", "messages": []},
        "all",
        "All providers exhausted",
    )
    queue = DeadLetterQueue(db)
    fresh = await queue.enqueue(
        "chain_exhausted:site_b",
        {"call_site_id": "site_b", "messages": []},
        "all",
        "All providers exhausted",
    )
    rt = _StubRT(queue)
    sched = _wired(rt)
    try:
        await sched.get_job("dead_letter_expiry").func()
    finally:
        sched.shutdown(wait=False)

    assert (await dl_crud.get_by_id(db, stale))["status"] == "expired"
    assert (await dl_crud.get_by_id(db, fresh))["status"] == "pending"
    assert rt.successes == ["dead_letter_expiry"] and rt.failures == []


@pytest.mark.asyncio
async def test_a_failing_expiry_is_recorded_as_a_job_failure():
    class _Broken:
        async def expire_old(self, **_kw):
            raise RuntimeError("db is gone")

        async def prune_finished(self):
            return dl_crud.PruneResult(0, 1, 0.0)

    rt = _StubRT(_Broken())
    sched = _wired(rt)
    try:
        await sched.get_job("dead_letter_expiry").func()
    finally:
        sched.shutdown(wait=False)

    assert rt.failures == ["dead_letter_expiry"] and rt.successes == []


async def _run_job(rt) -> None:
    sched = _wired(rt)
    try:
        await sched.get_job("dead_letter_expiry").func()
    finally:
        sched.shutdown(wait=False)


@pytest.mark.asyncio
async def test_the_job_expires_then_prunes_in_one_run(db):
    """A pending row eight days old is expired and then deleted by the same run
    (#6157). Run the other way round, the row would survive as expired."""
    eight_days_ago = datetime.now(UTC) - timedelta(days=8)
    old = DeadLetterQueue(db, clock=lambda: eight_days_ago)
    stale = await old.enqueue("chain_exhausted:site_a", "{}", "all", "exhausted")
    queue = DeadLetterQueue(db)
    fresh = await queue.enqueue("chain_exhausted:site_b", "{}", "all", "exhausted")
    rt = _StubRT(queue)

    await _run_job(rt)

    assert await dl_crud.get_by_id(db, stale) is None
    assert (await dl_crud.get_by_id(db, fresh))["status"] == "pending"
    assert rt.successes == ["dead_letter_expiry"] and rt.failures == []


class _HalfBroken:
    """A queue whose expiry or prune raises; records which steps ran."""

    def __init__(self, *, broken: str):
        self.broken = broken
        self.ran: list[str] = []

    async def expire_old(self, **_kw):
        self.ran.append("expire")
        if self.broken in ("expire", "both"):
            raise RuntimeError("db is gone")
        return 0

    async def prune_finished(self):
        self.ran.append("prune")
        if self.broken in ("prune", "both"):
            raise RuntimeError("disk I/O error")
        return dl_crud.PruneResult(0, 1, 0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("broken", "message"),
    [
        ("expire", "expiry failed"),
        ("prune", "prune failed"),
        # One run is one failed run for job health, however many steps failed.
        ("both", "expiry failed; prune failed"),
    ],
)
async def test_one_failing_step_does_not_skip_the_other(broken, message):
    queue = _HalfBroken(broken=broken)
    rt = _StubRT(queue)

    await _run_job(rt)

    assert queue.ran == ["expire", "prune"]
    assert rt.failures == ["dead_letter_expiry"] and rt.errors == [message]
    assert rt.successes == []


def _add_job_ids(source: str) -> set[str]:
    """The literal ``id=`` of every ``add_job(...)`` call in a module's source."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_job":
            for keyword in node.keywords:
                if keyword.arg == "id" and isinstance(keyword.value, ast.Constant):
                    found.add(keyword.value.value)
    return found


def test_no_code_registers_a_dead_letter_replay_job():
    """No ``add_job`` call in the package registers the replay job's id. (A
    later clean-up that merely names the retired job, as a data migration
    purging its old health row would, is not a registration.)"""
    package = Path(genesis.__file__).resolve().parent
    files = sorted(package.rglob("*.py"))
    assert len(files) > 500  # the scan really covered the package
    registered: set[str] = set()
    for path in files:
        registered |= _add_job_ids(path.read_text(encoding="utf-8"))
    assert "dead_letter_expiry" in registered  # the scan can see a registration
    assert "dead_letter_redispatch" not in registered
