"""The remediation registry's owner notice goes to the alert queue (#6030).

The registry's outreach route used to drop every severity but ``critical``,
so nothing told the owner about a disk sitting at 85-90%. A ``notice`` is
queued as an owner alert, once per episode key; a ``notice-after-start`` (an
episode the registry first saw at server start) is also held back when a disk
notice was already queued in the last 24 hours, because a restart forgets
that one was sent.
"""

from __future__ import annotations

import html
import sys
import time
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.autonomy.remediation import RemediationAction, RemediationRegistry
from genesis.content.egress import gate
from genesis.db.crud import pending_outreach
from genesis.observability.types import ProbeResult, ProbeStatus
from genesis.runtime.init import autonomy as autonomy_init

BODY = (
    "Since 13:05 JST, disk is at 87.3%. Automatic cleanup ran and it is still above 85%.\n"
    "REPORT: 6.00 GB /home/u/a<b>"
)
KEY = "disk_cleanup:2026-10-26T04:05:00+00:00"
OTHER_KEY = "disk_cleanup:2026-10-26T09:30:00+00:00"


@pytest.fixture(autouse=True)
def _telegram_channel(monkeypatch):
    monkeypatch.setattr("genesis.cc.managed_session._owner_alert_channel", lambda: "telegram")


async def _route(db, pipeline):
    """The route the real init builds. Init runs without a database so that it
    builds nothing else; the route reads ``rt._db`` when it is called."""
    rt = types.SimpleNamespace(
        _db=None,
        _event_bus=None,
        _cc_invoker=None,
        _outreach_pipeline=pipeline,
        _awareness_loop=None,
    )
    await autonomy_init.init(rt)
    rt._db = db
    return rt._remediation_registry._outreach_fn


def _pipeline():
    pipeline = MagicMock()
    pipeline.submit = AsyncMock()
    return pipeline


async def _rows(db):
    cursor = await db.execute(
        "SELECT id, message, category, channel, email_subject FROM pending_outreach ORDER BY rowid"
    )
    return [dict(r) for r in await cursor.fetchall()]


async def _age_rows(db, hours):
    stamp = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    await db.execute("UPDATE pending_outreach SET created_at = ?", (stamp,))
    await db.commit()


async def test_a_notice_is_queued_once_per_episode_as_an_owner_alert(db):
    pipeline = _pipeline()
    notify = await _route(db, pipeline)
    await notify("notice", KEY, BODY)
    (row,) = await _rows(db)
    assert row["category"] == "alert" and row["channel"] == "telegram"
    assert row["email_subject"] == "Genesis disk cleanup"
    assert row["message"] == html.escape(BODY, quote=False) != BODY
    # The same episode again writes nothing; another episode the same day does.
    await notify("notice", KEY, BODY)
    assert len(await _rows(db)) == 1
    await notify("notice", OTHER_KEY, BODY)
    assert len(await _rows(db)) == 2
    pipeline.submit.assert_not_called()


async def test_an_email_alert_is_not_html_escaped(db, monkeypatch):
    monkeypatch.setattr("genesis.cc.managed_session._owner_alert_channel", lambda: "email")
    notify = await _route(db, _pipeline())
    await notify("notice", KEY, BODY)
    (row,) = await _rows(db)
    assert (row["channel"], row["message"]) == ("email", BODY)


@pytest.mark.parametrize("preference", ["discord", "announcements", "voice"])
async def test_the_notice_never_leaves_for_a_channel_that_is_not_the_owners(
    db, monkeypatch, preference
):
    # It names directories in the owner's home; Discord is a community webhook.
    monkeypatch.setattr("genesis.cc.managed_session._owner_alert_channel", lambda: preference)
    notify = await _route(db, _pipeline())
    await notify("notice", KEY, BODY)
    (row,) = await _rows(db)
    assert row["channel"] == "telegram"
    assert row["message"] == html.escape(BODY, quote=False)


async def test_a_notice_after_a_restart_is_held_back_for_a_day(db):
    notify = await _route(db, _pipeline())
    assert await notify("notice-after-start", KEY, BODY) is True
    assert len(await _rows(db)) == 1  # nothing was queued before: it goes
    # Held back, the route says so (False), so the registry tries again later.
    assert await notify("notice-after-start", OTHER_KEY, BODY) is False
    assert len(await _rows(db)) == 1  # a disk notice is younger than 24 h
    await _age_rows(db, hours=23)
    assert await notify("notice-after-start", OTHER_KEY, BODY) is False
    assert len(await _rows(db)) == 1
    await _age_rows(db, hours=25)
    assert await notify("notice-after-start", OTHER_KEY, BODY) is True
    assert len(await _rows(db)) == 2
    # A notice already queued counts as queued.
    assert await notify("notice-after-start", OTHER_KEY, BODY) is True


async def test_only_a_disk_notice_holds_one_back(db):
    notify = await _route(db, _pipeline())
    await pending_outreach.enqueue(
        db, message="another alert", category="alert", email_subject="Genesis peer collection"
    )
    await notify("notice-after-start", KEY, BODY)
    assert len(await _rows(db)) == 2


async def test_the_other_severities_keep_their_routes(db):
    pipeline = _pipeline()
    notify = await _route(db, pipeline)
    await notify("warning", "Health alert: x", "body")
    await notify("error", "Remediation proposed: x", "body")
    assert await _rows(db) == []
    pipeline.submit.assert_not_called()
    await notify("critical", "Remediation exhausted: x", "body")
    assert await _rows(db) == []
    pipeline.submit.assert_awaited_once()


async def test_a_notice_that_cannot_be_queued_raises_to_the_registry(db, monkeypatch):
    notify = await _route(db, _pipeline())
    monkeypatch.setattr(pending_outreach, "enqueue", AsyncMock(side_effect=RuntimeError("locked")))
    with pytest.raises(RuntimeError, match="locked"):
        await notify("notice", KEY, BODY)


async def test_without_a_pipeline_the_registry_has_no_route(db):
    assert await _route(db, None) is None


async def test_a_stuck_disk_ends_as_one_queued_alert_with_the_real_listing(
    db, tmp_path, monkeypatch
):
    """The whole chain with nothing stubbed between its parts: the registry's
    back-off, the real ``disk_reclaim.py --report-largest`` as a subprocess,
    the route the real init builds, and the alert queue the drain reads."""
    home = tmp_path / "home"
    for rel, size in (("a/big", 400_000), ("b/mid", 200_000), (".cache/uv", 100_000)):
        (home / rel).mkdir(parents=True)
        (home / rel / "f.bin").write_bytes(b"x" * size)
    monkeypatch.setenv("HOME", str(home))  # the listing subprocess lists its HOME
    script = Path(__file__).resolve().parents[2] / "scripts" / "disk_reclaim.py"
    # The real script, with only its disk reading pinned: it measures the
    # machine's real disk after the cleanup, and the notice states that reading
    # (87.6 here, not the probe's 87.3) or drops itself below 85%.
    pinned_reading = (
        "import runpy, sys\n"
        "path = sys.argv[1]\n"
        "sys.argv = [path, '--report-largest']\n"
        "main = runpy.run_path(path, run_name='disk_reclaim')['main']\n"
        "main.__globals__['_disk_pct'] = lambda *a, **k: 87.6\n"
        "sys.exit(main())\n"
    )
    registry = RemediationRegistry(outreach_fn=await _route(db, _pipeline()))
    registry.register(
        RemediationAction(
            name="disk_cleanup",
            probe_name="disk",
            condition="Disk above the warning level",
            command=[sys.executable, "-c", "pass"],
            governance_level=2,
            cooldown_s=1800,
            backoff_when_ineffective=True,
            report_command=[sys.executable, "-c", pinned_reading, str(script)],
        )
    )
    degraded = ProbeResult(
        name="disk", status=ProbeStatus.DEGRADED, latency_ms=1.0, details={"pct_used": 87.3}
    )
    await registry.check_and_remediate({"disk": degraded})
    assert await _rows(db) == []  # the first run of an episode notifies nobody
    registry._last_run["disk_cleanup"] = time.monotonic() - 1801
    await registry.check_and_remediate({"disk": degraded})
    await registry._notice_tasks["disk_cleanup"]

    (row,) = await _rows(db)
    lines = row["message"].splitlines()
    assert lines[0].startswith("Since ") and "disk is at 87.6%" in lines[0]
    assert "home directory" in lines[1]
    assert [ln.split(" ")[-1] for ln in lines[2:4]] == ["a/big", "b/mid"]
    assert lines[-1].startswith("UVCACHE: ") and lines[-1].endswith(" .cache/uv")
    # No absolute path reaches the alert, so the outbound content scan passes it
    # on every channel. The control line proves the scan would have caught one.
    assert str(home) not in row["message"] and str(tmp_path) not in row["message"]
    for channel in ("telegram", "email", "discord"):
        assert not gate(row["message"], channel=channel, category="alert").quarantined
    leaky = row["message"] + "\nREPORT: 6.00 GB /home/someone/a/big"
    assert gate(leaky, channel="email", category="alert").quarantined
    assert registry._backoff["disk_cleanup"] == 3600
    # It is a row the outreach drain will pick up, and only once.
    drained = await pending_outreach.drain(db, now=datetime.now(UTC).isoformat())
    assert [r["id"] for r in drained] == [row["id"]]
    registry._last_run["disk_cleanup"] = time.monotonic() - 3601
    await registry.check_and_remediate({"disk": degraded})
    assert not registry._notice_tasks and len(await _rows(db)) == 1
