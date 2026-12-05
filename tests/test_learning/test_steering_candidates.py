"""Steering-rule proposals: propose, dedup, cap, and the approve handler (#2862 P3c)."""

from __future__ import annotations

import pytest

from genesis.db.crud import ego as ego_crud
from genesis.ego.proposals import ProposalWorkflow
from genesis.identity.loader import IdentityLoader
from genesis.learning import steering_candidates as sc
from genesis.learning import steering_candidates_config as cfg

SHIPPED = "# Steering Rules\n\nPreamble.\n\n---\n\n## Shipped\n\nBe honest.\n\n---\n\nNever lie."


@pytest.fixture
def identity_dir(tmp_path):
    d = tmp_path / "identity"
    d.mkdir()
    (d / "STEERING.md").write_text(SHIPPED)
    return d


@pytest.fixture
def loader(identity_dir):
    return IdentityLoader(identity_dir)


@pytest.fixture
def lever(monkeypatch):
    state = {"mode": "propose_only", "max_per_day": 5}
    monkeypatch.setattr(cfg, "load_config", lambda: dict(state))
    return state


class _Workflow(ProposalWorkflow):
    def __init__(self, db):
        super().__init__(db=db)
        self.sent: list[str] = []

    async def send_digest(self, batch_id, *, validation_warnings=None, ego_source=None):
        self.sent.append(batch_id)
        return "msg"


async def _propose(db, wf, loader, rule="Never send a reminder after 10 PM.", words=None):
    return await sc.propose(
        db,
        rule=rule,
        original_words=words or f"please, {rule.lower()} ok?",
        source="claude_code",
        session_id="s1",
        workflow=wf,
        loader=loader,
    )


async def test_proposes_and_sends(db, loader, lever):
    wf = _Workflow(db)
    pid = await _propose(db, wf, loader)
    assert pid and wf.sent
    row = await ego_crud.get_proposal(db, pid)
    assert row["action_type"] == "steering_rule" and row["status"] == "pending"
    assert "Never send a reminder after 10 PM." in row["content"]
    assert "Claude Code session" in row["rationale"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"source": "web"},  # unknown source
        {"rule": ""},
        {"rule": "x" * 381},  # longer than the digest shows
        {"rule": "## Never do this"},  # a heading: the writer refuses it
        {"rule": "Never lie."},  # already in force (shipped)
        {"rule": "Use token ghp_" + "a" * 36 + " for pushes."},  # a credential
    ],
)
async def test_proposes_nothing(db, loader, lever, kwargs):
    wf = _Workflow(db)
    args = {"rule": "Never send a reminder after 10 PM.", "source": "claude_code"} | kwargs
    pid = await sc.propose(db, original_words="words", workflow=wf, loader=loader, **args)
    assert pid is None and not wf.sent


async def test_lever_off_proposes_nothing(db, loader, lever):
    lever["mode"] = "off"
    assert await _propose(db, _Workflow(db), loader) is None


async def test_no_workflow_proposes_nothing(db, loader, lever, monkeypatch):
    monkeypatch.setattr(sc, "_workflow", lambda: None)
    assert (
        await sc.propose(
            db, rule="Never x.", original_words="never x", source="claude_code", loader=loader
        )
        is None
    )


@pytest.mark.parametrize("status", ["pending", "approved", "rejected"])
async def test_same_rule_or_words_not_proposed_again(db, loader, lever, status):
    wf = _Workflow(db)
    pid = await _propose(db, wf, loader, words="first words")
    if status != "pending":
        await ego_crud.resolve_proposal(db, pid, status=status)
    # Same rule, other words; then other rule, same words.
    assert await _propose(db, wf, loader, words="other words") is None
    assert (
        await _propose(db, wf, loader, rule="Never page me on Sunday.", words="first words") is None
    )


async def test_tabled_proposal_may_come_back(db, loader, lever):
    wf = _Workflow(db)
    pid = await _propose(db, wf, loader)
    await ego_crud.table_proposal(db, pid)
    assert await _propose(db, wf, loader) not in (None, pid)


async def test_daily_cap(db, loader, lever):
    lever["max_per_day"] = 2
    wf = _Workflow(db)
    assert await _propose(db, wf, loader, rule="Never a.")
    assert await _propose(db, wf, loader, rule="Never b.")
    assert await _propose(db, wf, loader, rule="Never c.") is None


async def test_errors_never_raise(db, loader, lever, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("db gone")

    monkeypatch.setattr(ego_crud, "list_proposals_by_action_type", boom)
    assert await _propose(db, _Workflow(db), loader) is None


# --- the approve handler -------------------------------------------------


async def _approved(db, loader, lever, rule="Never send a reminder after 10 PM."):
    pid = await _propose(db, _Workflow(db), loader, rule=rule)
    await ego_crud.resolve_proposal(db, pid, status="approved")
    return await ego_crud.get_proposal(db, pid)


async def test_approve_writes_the_rule(db, loader, lever, identity_dir, monkeypatch):
    monkeypatch.setattr(sc, "_loader", lambda: loader)
    proposal = await _approved(db, loader, lever)
    assert await sc.handle_steering_rule_resolution(db, proposal, "approved")
    assert "Never send a reminder after 10 PM." in (identity_dir / "STEERING.local.md").read_text()
    row = await ego_crud.get_proposal(db, proposal["id"])
    assert row["status"] == "executed"


async def test_approve_of_a_rule_now_in_force_is_executed(db, loader, lever, monkeypatch):
    monkeypatch.setattr(sc, "_loader", lambda: loader)
    proposal = await _approved(db, loader, lever)
    loader.add_steering_rule("Never send a reminder after 10 PM.")
    assert await sc.handle_steering_rule_resolution(db, proposal, "approved")
    row = await ego_crud.get_proposal(db, proposal["id"])
    assert row["status"] == "executed" and "already in force" in row["user_response"]


async def test_approve_of_a_refused_rule_is_failed(db, loader, lever, identity_dir, monkeypatch):
    monkeypatch.setattr(sc, "_loader", lambda: loader)
    proposal = await _approved(db, loader, lever)
    proposal = dict(
        proposal,
        content="Add a steering rule: ## heading",
        expected_outputs='{"rule": "## heading"}',
    )
    assert await sc.handle_steering_rule_resolution(db, proposal, "approved")
    row = await ego_crud.get_proposal(db, proposal["id"])
    assert row["status"] == "failed" and "refused" in row["user_response"]
    assert not (identity_dir / "STEERING.local.md").exists()


async def test_reject_and_other_types_do_nothing(db, loader, lever, identity_dir, monkeypatch):
    monkeypatch.setattr(sc, "_loader", lambda: loader)
    proposal = await _approved(db, loader, lever)
    assert not await sc.handle_steering_rule_resolution(db, proposal, "rejected")
    assert not await sc.handle_steering_rule_resolution(
        db, dict(proposal, action_type="cell_promotion"), "approved"
    )
    assert not (identity_dir / "STEERING.local.md").exists()


async def test_bulk_approve_skips_steering_rules(db, loader, lever):
    wf = _Workflow(db)
    pid = await _propose(db, wf, loader)
    await wf.resolve_all_pending_proposals(status="approved")
    assert (await ego_crud.get_proposal(db, pid))["status"] == "pending"


# --- the lever -----------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "mode", "cap"),
    [
        ({"mode": "propose_only", "max_per_day": 3}, "propose_only", 3),
        ({"mode": False, "max_per_day": 0}, "off", 0),
        ({"mode": "on", "max_per_day": 99}, "off", 2),
        ({"mode": "off", "max_per_day": True}, "off", 2),
    ],
)
def test_lever_reads_and_degrades(monkeypatch, raw, mode, cap):
    monkeypatch.setattr(cfg, "load_config", lambda: dict(raw))
    assert cfg.mode() == mode and cfg.max_per_day() == cap


def test_settings_validator():
    from genesis.mcp.health.settings import _DOMAIN_VALIDATORS

    validate = _DOMAIN_VALIDATORS["steering_candidates"]
    assert validate({"mode": "off", "max_per_day": 2}) == []
    assert validate({"mode": "live"}) and validate({"max_per_day": 21}) and validate({"x": 1})
    assert validate({"max_per_day": True})


async def test_a_longest_rule_fits_the_digest_whole(db, loader, lever):
    rule = "Never " + "x" * (sc._RULE_MAX - len("Never ") - 1) + "."
    assert len(rule) == sc._RULE_MAX
    pid = await _propose(db, _Workflow(db), loader, rule=rule, words="never x, ever")
    row = await ego_crud.get_proposal(db, pid)
    assert len(row["content"]) <= 400 and row["content"].endswith(rule)
    assert row["ego_source"] == "steering_candidates"


async def test_approve_after_the_text_changed_writes_nothing(
    db, loader, lever, identity_dir, monkeypatch
):
    monkeypatch.setattr(sc, "_loader", lambda: loader)
    proposal = await _approved(db, loader, lever)
    proposal = dict(proposal, content="Add a steering rule: something else")
    assert await sc.handle_steering_rule_resolution(db, proposal, "approved")
    row = await ego_crud.get_proposal(db, proposal["id"])
    assert row["status"] == "failed" and "text changed" in row["user_response"]
    assert not (identity_dir / "STEERING.local.md").exists()


def test_every_bulk_path_reads_one_exclusion():
    from genesis.ego.types import BULK_EXCLUDED_ACTION_TYPES

    assert sc.ACTION_TYPE in BULK_EXCLUDED_ACTION_TYPES


async def test_concurrent_proposes_respect_the_cap(db, loader, lever):
    import asyncio

    lever["max_per_day"] = 1
    wf = _Workflow(db)
    results = await asyncio.gather(
        _propose(db, wf, loader, rule="Never a.", words="never a"),
        _propose(db, wf, loader, rule="Never b.", words="never b"),
    )
    assert sum(1 for r in results if r) == 1


def _p(action_type):
    return {"action_type": action_type}


@pytest.mark.parametrize("status", ["approved", "rejected"])
def test_batch_wide_decisions_skip_steering_rules(status):
    from genesis.ego.proposals import batch_wide_decisions

    batch = [_p("investigate"), _p("steering_rule"), _p("outreach")]
    assert batch_wide_decisions(batch, status, None) == {1: (status, None), 3: (status, None)}
    # Replying "all" to a mixed digest still leaves the rule out.
    assert 2 not in batch_wide_decisions(batch, status, None, replied_to_digest=True)


def test_reply_to_a_one_rule_digest_answers_that_rule():
    from genesis.ego.proposals import batch_wide_decisions

    only = [_p("steering_rule")]
    assert batch_wide_decisions(only, "approved", None, replied_to_digest=True) == {
        1: ("approved", None)
    }
    assert batch_wide_decisions(only, "approved", None) == {}
    assert batch_wide_decisions(only, "cancelled", None) == {1: ("cancelled", None)}


def test_telegram_batch_expansions_use_the_shared_helper():
    """Both "all in batch" paths in the Telegram handler expand through
    batch_wide_decisions, never an inline every-proposal comprehension."""
    from pathlib import Path

    import genesis.channels.telegram._handler_messages as handler

    src = Path(handler.__file__).read_text()
    assert src.count("batch_wide_decisions(") == 2
    assert "for i in range(len(" not in src


async def test_approve_all_pending_skips_a_rule_in_a_mixed_batch(db):
    wf = _Workflow(db)
    _, ids, _ = await wf.create_batch(
        [
            {"action_type": "investigate", "content": "look into x", "confidence": 0.5},
            {
                "action_type": "steering_rule",
                "content": "Add a steering rule: Never y.",
                "confidence": 0.5,
            },
        ],
        ego_source="user_ego_cycle",
    )
    await wf.resolve_all_pending_proposals(status="approved")
    statuses = [(await ego_crud.get_proposal(db, pid))["status"] for pid in ids]
    assert statuses == ["approved", "pending"]


# --- round 2: cancel race, case, separate sets ---------------------------


async def test_a_cancel_before_the_write_writes_nothing(
    db, loader, lever, identity_dir, monkeypatch
):
    monkeypatch.setattr(sc, "_loader", lambda: loader)
    proposal = await _approved(db, loader, lever)
    assert await ego_crud.revoke_proposal(db, proposal["id"])
    assert await sc.handle_steering_rule_resolution(db, proposal, "approved")
    assert not (identity_dir / "STEERING.local.md").exists()
    assert (await ego_crud.get_proposal(db, proposal["id"]))["status"] == "rejected"


async def test_a_cancel_during_the_write_cannot_revoke(
    db, loader, lever, identity_dir, monkeypatch
):
    """The claim lands before the write, so a cancel arriving mid-write finds no
    approved row: the file and the stored status agree."""
    proposal = await _approved(db, loader, lever)
    revoked = []

    class _Racing:
        def add_steering_rule(self, rule):
            import asyncio as _a

            revoked.append(
                _a.run_coroutine_threadsafe(
                    ego_crud.revoke_proposal(db, proposal["id"]), loop
                ).result()
            )
            return loader.add_steering_rule(rule)

        def steering_rule_verdict(self, rule):
            return loader.steering_rule_verdict(rule)

    import asyncio

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(sc, "_loader", lambda: _Racing())
    assert await sc.handle_steering_rule_resolution(db, proposal, "approved")
    assert revoked == [False]
    assert "Never send a reminder" in (identity_dir / "STEERING.local.md").read_text()
    assert (await ego_crud.get_proposal(db, proposal["id"]))["status"] == "executed"


async def test_rules_differing_only_in_case_are_distinct(db, loader, lever):
    wf = _Workflow(db)
    assert await _propose(db, wf, loader, rule="Never pass -S to grep.", words="no -S")
    assert await _propose(db, wf, loader, rule="Never pass -s to grep.", words="no -s")


async def test_a_rule_matching_older_owner_words_is_still_proposed(db, loader, lever):
    wf = _Workflow(db)
    assert await _propose(
        db, wf, loader, rule="Never send unsolicited emails.", words="Never send emails."
    )
    assert await _propose(
        db, wf, loader, rule="Never send emails.", words="stop emailing people at all"
    )
