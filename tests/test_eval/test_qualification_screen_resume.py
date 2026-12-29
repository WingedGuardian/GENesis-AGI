"""Admission rejects impossible predecessor order before preparing egress."""

from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from genesis.eval.qualification import (
    screen_interrupted,
    screen_plan,
    screen_progress,
    screen_resume,
)
from genesis.eval.qualification.evidence import Incomplete


@pytest.mark.asyncio
async def test_resume_refuses_unopened_earlier_arm(monkeypatch):
    archive = SimpleNamespace(quarantine=("bad", "id"), dispatched={"first": (), "bad": ("id",)},
                              states={"bad": SimpleNamespace(attempts={"id": {"spec": {"contract": "j9"}}})})
    monkeypatch.setattr(screen_plan, "CANDIDATES", {"first": "", "bad": ""})
    monkeypatch.setattr(screen_interrupted, "read", lambda *_: archive)
    monkeypatch.setattr(screen_resume, "_validate", lambda *_: None)

    async def progress(*_):
        return SimpleNamespace(result=lambda: {"outcome": "pending"})

    monkeypatch.setattr(screen_resume, "_progress", progress)
    manifests = {"first": {"binding": {"admission": {"plan": {}}}, "attempts": []}}
    with ExitStack() as stack, pytest.raises(Incomplete, match="unfinished predecessor"):
        await screen_resume.prepare({"interrupted_screen": {}}, (), manifests, {}, [], None, {}, set(), stack)


def test_quarantine_leaves_archived_prefix_incomplete():
    rows = [SimpleNamespace(contract="j9", label=False), SimpleNamespace(contract="j9", label=True)]
    progress = screen_progress.ArmProgress(rows, [False, True], independent=True)
    progress.record(0, False)
    progress.skip_acquired((0,))
    assert not progress.pending(0) and progress.pending(1)
    progress.quarantine("j9")
    assert not progress.pending(1)
    assert progress.result()["outcome"] == "incomplete"
    negative, _ = progress.result()["contracts"]["j9"]["classes"]
    assert negative["observed"] == negative["correct"] == 1


@pytest.mark.asyncio
async def test_resume_derives_cap_and_quarantines_only_one_contract(monkeypatch, tmp_path):
    aliases = ("finished", "interrupted", "unopened")
    monkeypatch.setattr(screen_plan, "CANDIDATES", dict.fromkeys(aliases))
    coordinates = tuple(SimpleNamespace(contract=contract, label=label)
                        for contract in ("j9", "reflection") for label in (False, True))
    labels = [case.label for case in coordinates]
    schedules = {alias: {"binding": {"transports": {}}, "attempts": [
        {"id": str(index), "max_charge": "0.001"} for index in range(len(coordinates))
    ]} for alias in aliases}
    predecessor = dict.fromkeys(("sample_sha256", "holdout_offset", "baseline_owner_plan_sha256", "histories",
                                 "expense_evidence", "prior_screen", "receipt_evidence", "probe_authority"))
    predecessor["manifests"] = schedules
    plan = {**predecessor, "root": str(tmp_path / "successor"), "max_new_attempts": 5, "interrupted_screen": {}}
    archive = SimpleNamespace(plan=predecessor, successor_root=tmp_path / "successor",
                              quarantine=("interrupted", "2"), check=lambda **_: None,
                              dispatched={"finished": ("0", "1", "2", "3"),
                                          "interrupted": ("0", "2"), "unopened": ()},
                              states={"interrupted": SimpleNamespace(
                                  attempts={"2": {"spec": {"contract": "reflection"}}})})
    monkeypatch.setattr(screen_interrupted, "read", lambda *_: archive)

    async def regrade(_archive, alias, *_):
        progress = screen_progress.ArmProgress(coordinates, labels, independent=True)
        count = {"finished": 4, "interrupted": 1, "unopened": 0}[alias]
        for index, label in enumerate(labels[:count]):
            progress.record(index, label)
        return progress

    monkeypatch.setattr(screen_resume, "_progress", regrade)
    materialized = {alias: {**s, "binding": {"admission": {"plan": {}}}} for alias, s in schedules.items()}
    with ExitStack() as stack:
        resume, _ = await screen_resume.prepare(plan, coordinates, materialized, {}, labels, None, {}, set(), stack)
        assert [len(resume.schedule[alias]) for alias in aliases] == [0, 1, 4]
        assert resume.schedule["interrupted"][0]["id"] == "1"
        assert resume.fresh("interrupted").result()["contracts"]["reflection"]["outcome"] == "incomplete"
        assert resume.evidence()["retained_verified_attempts"] == {"finished": 4, "interrupted": 1, "unopened": 0}
        for changes, problem in (({"max_new_attempts": 6}, "attempt count"),
                                 ({"root": str(tmp_path)}, "successor root")):
            with pytest.raises(Incomplete, match=problem):
                await screen_resume.prepare({**plan, **changes}, coordinates, materialized,
                                            {}, labels, None, {}, set(), stack)
