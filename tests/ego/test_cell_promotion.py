"""Tests for cell_promotion (WS-8 PR-D): the shared resolution hook that promotes
an email capability cell ASK→GRANTED on the owner's approval, plus guards that
the hook is wired into every resolution entry point and excluded from the
approved-proposal dispatch sweep."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiosqlite
import pytest

import genesis
from genesis.autonomy.capabilities import InvalidTransition
from genesis.autonomy.types import CellEvent, CellState
from genesis.db.crud import capability_grants as cg
from genesis.db.crud import ego as ego_crud
from genesis.db.schema import create_all_tables
from genesis.ego.cell_promotion import _parse_cell, handle_cell_promotion_resolution

_TS = "2026-06-21T00:00:00"
_CELL = {"domain": "email", "verb": "send", "risk_class": "standard"}


@pytest.fixture
async def db():
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    await create_all_tables(conn)
    yield conn
    await conn.close()


async def _promotable_cell(db, successes=5):
    """An ASK cell with enough approved successes to be promotable."""
    await cg.apply_event(
        db, origin_class="first_party", event=CellEvent.CLASSIFY, updated_at=_TS, **_CELL
    )
    for _ in range(successes):
        await cg.record_success(db, origin_class="first_party", updated_at=_TS, **_CELL)


async def _make_proposal(
    db, *, status="approved", action_type="cell_promotion", cell=("email", "send", "standard")
):
    pid = "cp1"
    await ego_crud.create_proposal(
        db,
        id=pid,
        action_type=action_type,
        action_category=":".join(cell),
        content="promote",
        status="pending",
        created_at="2026-06-20T00:00:00+00:00",
        expected_outputs=json.dumps({"cell": list(cell)}),
    )
    await ego_crud.resolve_proposal(db, pid, status=status)
    return await ego_crud.get_proposal(db, pid)


# ── _parse_cell ───────────────────────────────────────────────────────────


def test_parse_cell():
    assert _parse_cell('{"cell": ["email", "send", "standard"]}') == ("email", "send", "standard")
    assert _parse_cell({"cell": ["email", "send", "bulk"]}) == ("email", "send", "bulk")
    assert _parse_cell("not json") is None
    assert _parse_cell({"cell": ["only", "two"]}) is None
    assert _parse_cell(None) is None


# ── handle_cell_promotion_resolution ──────────────────────────────────────


async def test_approved_promotes_ask_cell(db):
    await _promotable_cell(db)
    prop = await _make_proposal(db, status="approved")

    ok = await handle_cell_promotion_resolution(db, prop, "approved")

    assert ok is True
    assert (await cg.get_cell(db, **_CELL))["state"] == CellState.GRANTED.value
    assert (await ego_crud.get_proposal(db, prop["id"]))["status"] == "executed"


@pytest.mark.parametrize("cancel_first", [True, False])
async def test_cancel_competes_with_cell_promotion(db, monkeypatch, cancel_first):
    await _promotable_cell(db)
    proposal = await _make_proposal(db)
    pid = proposal["id"]
    original = cg.apply_event
    revokes = []

    async def apply(*args, **kwargs):
        revokes.append(await ego_crud.revoke_proposal(db, pid))
        return await original(*args, **kwargs)

    monkeypatch.setattr(cg, "apply_event", apply)
    if cancel_first:
        assert await ego_crud.revoke_proposal(db, pid)
    assert await handle_cell_promotion_resolution(db, proposal, "approved") is not cancel_first
    assert await handle_cell_promotion_resolution(db, proposal, "approved") is False
    assert revokes == ([] if cancel_first else [False])
    assert (await cg.get_cell(db, **_CELL))["state"] == (
        CellState.ASK.value if cancel_first else CellState.GRANTED.value
    )
    assert (await ego_crud.get_proposal(db, pid))["status"] == ("rejected" if cancel_first else "executed")


async def test_evidence_read_failure_finishes_the_claim(db, monkeypatch):
    await _promotable_cell(db)
    proposal = await _make_proposal(db)
    original = cg.get_cell

    async def fail(*args, **kwargs):
        raise OSError("fixture read failure")

    monkeypatch.setattr(cg, "get_cell", fail)
    with pytest.raises(OSError, match="fixture read failure"):
        await handle_cell_promotion_resolution(db, proposal, "approved")
    stored = await ego_crud.get_proposal(db, proposal["id"])
    assert stored["status"] == "failed"
    assert "current evidence" in stored["user_response"]
    assert (await original(db, **_CELL))["state"] == CellState.ASK.value


async def test_rejected_sets_cooldown_no_promote(db):
    await _promotable_cell(db)
    prop = await _make_proposal(db, status="rejected")

    ok = await handle_cell_promotion_resolution(db, prop, "rejected")

    assert ok is False
    assert (await cg.get_cell(db, **_CELL))["state"] == CellState.ASK.value
    assert (
        await ego_crud.get_state(
            db,
            "cell_promotion_reject:email:send:standard",
        )
        is not None
    )


async def test_non_cell_proposal_is_noop(db):
    await _promotable_cell(db)
    prop = await _make_proposal(db, status="approved", action_type="autonomy_earnback")

    ok = await handle_cell_promotion_resolution(db, prop, "approved")

    assert ok is False
    assert (await cg.get_cell(db, **_CELL))["state"] == CellState.ASK.value


async def test_approve_skips_when_evidence_changed(db):
    # Too few successes → not promotable → approval must NOT promote (the
    # staleness guard: a correction may have landed since the proposal was shown).
    await _promotable_cell(db, successes=2)
    prop = await _make_proposal(db, status="approved")

    ok = await handle_cell_promotion_resolution(db, prop, "approved")

    assert ok is False
    assert (await cg.get_cell(db, **_CELL))["state"] == CellState.ASK.value
    # still marked executed so it doesn't linger / get dispatched
    assert (await ego_crud.get_proposal(db, prop["id"]))["status"] == "executed"


# ── Wiring guards (built ≠ wired) ─────────────────────────────────────────


def test_handler_wired_into_all_resolution_paths():
    """Every proposal-resolution entry point MUST call the cell-promotion hook,
    or an approval there silently no-ops."""
    root = Path(genesis.__file__).parent
    entry_points = [
        root / "ego" / "proposals.py",
        root / "mcp" / "health" / "ego_tools.py",
        root / "dashboard" / "routes" / "ego.py",
        root / "dashboard" / "routes" / "comms.py",
    ]
    for path in entry_points:
        src = path.read_text()
        assert "handle_proposal_resolution" in src, (
            f"{path} is missing the shared resolution hook — "
            "a resolution there would silently skip side effects"
        )
    shared = (root / "ego" / "resolution.py").read_text()
    assert "handle_cell_promotion_resolution" in shared, (
        "ego/resolution.py no longer runs handle_cell_promotion_resolution — "
        "that action would silently no-op on every entry point"
    )


def test_excluded_from_approved_proposal_sweep():
    """P1-A: cell_promotion must be in the sweep exclusion list, else an approved
    promotion gets dispatched as a CC session."""
    root = Path(genesis.__file__).parent
    src = (root / "ego" / "session.py").read_text()
    assert '"cell_promotion"' in src


# ── promotable-domain allowlist ───────────────────────────────────────────
# A cell outside PROMOTABLE_DOMAINS must never reach GRANTED. The candidate
# scan already refuses to propose one, so a proposal here is the case that
# scan cannot cover: one created BEFORE the domain left the allowlist, or by
# any future path that builds a proposal without going through the scan.

_WIDGET = {"domain": "widget", "verb": "poke", "risk_class": "standard"}


async def test_approved_proposal_for_non_promotable_domain_does_not_promote(db):
    await cg.apply_event(
        db, origin_class="first_party", event=CellEvent.CLASSIFY, updated_at=_TS, **_WIDGET
    )
    for _ in range(cg.MIN_PROMOTE_N):
        await cg.record_success(db, origin_class="first_party", updated_at=_TS, **_WIDGET)
    prop = await _make_proposal(db, status="approved", cell=("widget", "poke", "standard"))

    ok = await handle_cell_promotion_resolution(db, prop, "approved")

    assert ok is False
    assert (await cg.get_cell(db, **_WIDGET))["state"] == CellState.ASK.value
    resolved = await ego_crud.get_proposal(db, prop["id"])
    # The message the OWNER sees must name the real reason. The staleness guard
    # below it would say "evidence changed", which is false here and would send
    # the owner off waiting for evidence that can never matter.
    assert resolved["status"] == "executed"
    response = resolved["user_response"] or ""
    assert "refused" in response
    assert "standing" in response
    assert "evidence changed" not in response


async def test_approved_proposal_for_allowlisted_domain_still_promotes(db):
    """Control: the allowlist must not break the domain it exists to permit."""
    await _promotable_cell(db)
    prop = await _make_proposal(db, status="approved")

    assert await handle_cell_promotion_resolution(db, prop, "approved") is True
    assert (await cg.get_cell(db, **_CELL))["state"] == CellState.GRANTED.value


async def test_refusal_without_a_raise_is_not_reported_as_promoted(db, monkeypatch):
    """apply_event has non-raising refusal exits too — the gate-3 immunity path
    returns the cell's UNCHANGED state rather than transitioning. The caller
    must read that outcome: reporting a refusal as "promoted to GRANTED" is the
    gate lying about what it did.

    Uses an allowlisted domain on purpose, so what is under test is the
    caller's handling of the returned state, not the domain allowlist.
    """
    await _promotable_cell(db)
    prop = await _make_proposal(db, status="approved")

    async def _refuse_without_raising(*_a, **_kw):
        return CellState.ASK

    monkeypatch.setattr(cg, "apply_event", _refuse_without_raising)

    ok = await handle_cell_promotion_resolution(db, prop, "approved")

    assert ok is False
    assert (await cg.get_cell(db, **_CELL))["state"] == CellState.ASK.value
    assert "failed" in ((await ego_crud.get_proposal(db, prop["id"]))["user_response"] or "")


async def test_apply_event_raising_is_reported_as_a_failure(db, monkeypatch):
    """The other exit: a raise (which is how the promotable-domain backstop
    refuses) must also surface as a failure, never a silent success."""
    await _promotable_cell(db)
    prop = await _make_proposal(db, status="approved")

    async def _raise(*_a, **_kw):
        raise InvalidTransition("refused")

    monkeypatch.setattr(cg, "apply_event", _raise)

    assert await handle_cell_promotion_resolution(db, prop, "approved") is False
    assert (await cg.get_cell(db, **_CELL))["state"] == CellState.ASK.value
    assert "failed" in ((await ego_crud.get_proposal(db, prop["id"]))["user_response"] or "")


async def test_promotion_cancellation_finishes_the_claim(db, monkeypatch):
    await _promotable_cell(db)
    proposal = await _make_proposal(db)

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(cg, "apply_event", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await handle_cell_promotion_resolution(db, proposal, "approved")
    stored = await ego_crud.get_proposal(db, proposal["id"])
    assert stored["status"] == "failed"
    assert stored["user_response"] == "cell promotion interrupted; it may have applied"
