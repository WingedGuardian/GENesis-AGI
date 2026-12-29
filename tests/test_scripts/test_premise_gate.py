"""The issue premise gate: labels follow the answers, and devin-ready never stands without them.

``decide`` is pure (event payload in, label and comment changes out), so the rules
are tested directly. ``apply`` and ``main`` run with an injected ``gh`` runner,
so no test touches GitHub.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
import yaml

from tests.conftest import private_module

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "premise_gate.py"
gate = private_module("premise_gate_under_test", _SCRIPT)


@pytest.fixture(autouse=True)
def _six_question_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests run at the SHIPPED epoch, the rules production applies. Their
    issues are created before it, so the label job judges them by the old rule
    those issues keep (a complete six passes), while the ``devin-ready`` guard
    and ``check`` owe all nine whatever the date. The nine-item rules in detail
    are tested in ``test_premise_form.py``."""
    monkeypatch.delenv("_TEST_PREMISE_FORM_EPOCH", raising=False)
    assert gate._plan_gate.FORM_EPOCH is not None


_COMPLETE = """## Summary
Do the thing in `scripts/x.py`.

## Premise checks
1. n/a — no outside behaviour.
2. Searched scripts/ for x; nothing.
3. Scope reuses the shared reader.
4. Caller: the CI job, tracked by #42.
5. No numbers.
6. About 100 counted lines, one PR.
"""

#: A complete section in the nine-item form: what a paid build (devin-ready,
#: check) owes now that FORM_EPOCH is set, whatever the issue's date.
_NINE = """## Summary
Do the thing in `scripts/x.py`.

## Premise checks
1. Observed: the guard reports a merged migration as deleted (main at abc123); not a stale tree.
2. Intended: a migration merged after checkout is not reported. Stated: docs/x.md:40
3. Cost: every PR opened before a migration lands, counted from CI runs.
4. Searched: issues for "migration guard", main and rulings; nothing.
5. Acceptance: a merged migration passes, a deleted one is still reported. Wrong fix: pinning the base to HEAD.
6. Mechanism: compare against the merge base; the CI step passes it.
7. Alternatives: the existing base helper decides this; reused.
8. Evidence: the measured CI runs above.
9. Shape: about 40 counted lines, one PR.
"""

_FORM_EMPTY = "### Summary\n\nDo the thing.\n\n### Premise checks\n\n_No response_\n"
_NEW = "2026-11-01T00:00:00Z"
_OLD = "2026-10-01T00:00:00Z"


def _event(action: str, body: str, *, labels=(), label=None, created=_NEW, number=7) -> dict:
    ev = {
        "action": action,
        "issue": {
            "number": number,
            "body": body,
            "created_at": created,
            "labels": [{"name": n} for n in labels],
        },
    }
    if label:
        ev["label"] = {"name": label}
    return ev


# -- job 1: the premises-missing label ---------------------------------------


@pytest.mark.parametrize("action", ["opened", "edited", "reopened"])
def test_an_issue_without_answers_gets_the_label(action: str) -> None:
    plan = gate.decide(_event(action, "Just a bug report."))
    assert plan.add == ["premises-missing"] and not plan.remove and not plan.comment


def test_the_empty_issue_form_field_counts_as_missing() -> None:
    assert gate.decide(_event("opened", _FORM_EMPTY)).add == ["premises-missing"]


def test_a_complete_issue_gets_nothing() -> None:
    plan = gate.decide(_event("opened", _COMPLETE))
    assert not plan.add and not plan.remove and not plan.comment


def test_completing_the_answers_removes_the_label() -> None:
    plan = gate.decide(_event("edited", _COMPLETE, labels=["premises-missing"]))
    assert plan.remove == ["premises-missing"] and not plan.add


def test_an_already_labelled_issue_is_not_relabelled() -> None:
    plan = gate.decide(_event("edited", "still nothing", labels=["premises-missing"]))
    assert not plan.add and not plan.remove


def test_an_issue_from_before_the_gate_is_never_newly_labelled() -> None:
    plan = gate.decide(_event("edited", "old issue", created=_OLD))
    assert not plan.add


def test_a_grandfathered_issue_still_loses_the_label_once_complete() -> None:
    plan = gate.decide(_event("edited", _COMPLETE, labels=["premises-missing"], created=_OLD))
    assert plan.remove == ["premises-missing"]


def test_one_empty_answer_is_enough_to_label() -> None:
    body = _COMPLETE.replace("5. No numbers.", "5. TBD")
    assert gate.decide(_event("opened", body)).add == ["premises-missing"]


def test_other_label_events_do_nothing() -> None:
    plan = gate.decide(_event("labeled", "nothing here", label="enhancement"))
    assert not plan.add and not plan.remove and not plan.comment


def test_a_pull_request_payload_is_ignored() -> None:
    ev = _event("opened", "x")
    ev["issue"]["pull_request"] = {"url": "u"}
    assert not gate.decide(ev).add


# -- job 2: the devin-ready guard --------------------------------------------


def test_devin_ready_without_answers_is_removed_with_an_aside_comment() -> None:
    plan = gate.decide(_event("labeled", "bare spec", labels=["devin-ready"], label="devin-ready"))
    assert plan.remove == ["devin-ready"]
    assert plan.add == ["premises-missing"]
    assert plan.comment.startswith("(aside)\n")
    assert "9 of 9" in plan.comment


def test_the_comment_names_only_the_missing_answers() -> None:
    body = _NINE.replace("7. Alternatives: the existing base helper decides this; reused.", "7. Alternatives: n/a")
    plan = gate.decide(_event("labeled", body, labels=["devin-ready"], label="devin-ready"))
    assert "1 of 9" in plan.comment and "7. Alternatives" in plan.comment
    assert "1. Observed" not in plan.comment


def test_devin_ready_on_a_complete_issue_stays() -> None:
    plan = gate.decide(_event("labeled", _NINE, labels=["devin-ready"], label="devin-ready"))
    assert not plan.add and not plan.remove and not plan.comment


def test_devin_ready_on_a_complete_six_is_removed_naming_the_conversion() -> None:
    """The guard ignores the issue's date: a paid build owes the nine."""
    plan = gate.decide(_event("labeled", _COMPLETE, labels=["devin-ready"], label="devin-ready"))
    assert plan.remove == ["devin-ready"] and gate.CONVERSION_NOTE in plan.comment
    assert not plan.add  # its OWN section, the six, is complete for an issue of its date


def test_the_guard_ignores_grandfathering() -> None:
    plan = gate.decide(
        _event(
            "labeled", "old bare spec", labels=["devin-ready"], label="devin-ready", created=_OLD
        )
    )
    assert plan.remove == ["devin-ready"]


def test_the_guard_does_not_re_add_an_existing_missing_label() -> None:
    plan = gate.decide(
        _event("labeled", "x", labels=["devin-ready", "premises-missing"], label="devin-ready")
    )
    assert plan.remove == ["devin-ready"] and plan.add == []


# -- apply / main with a fake gh ----------------------------------------------


class _FakeGh:
    def __init__(self, rc: int = 0) -> None:
        self.calls: list[list[str]] = []
        self.bodies: list[str] = []
        self.rc = rc

    def __call__(self, args: list[str]) -> int:
        self.calls.append(args)
        if "--body-file" in args:
            self.bodies.append(
                Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8")
            )
        return self.rc


def _no_view(_number: int) -> None:
    """A viewer whose read fails, so main() falls back to the event snapshot and
    no test ever reaches the real GitHub API."""
    return None


class _FailOn(_FakeGh):
    """A gh that fails only the calls whose args start with ``prefix``."""

    def __init__(self, prefix: list[str]) -> None:
        super().__init__()
        self.prefix = prefix

    def __call__(self, args: list[str]) -> int:
        super().__call__(args)
        return 1 if args[: len(self.prefix)] == self.prefix else 0


def test_apply_removes_devin_ready_first_and_on_its_own() -> None:
    gh = _FakeGh()
    plan = gate.Plan(add=["premises-missing"], remove=["devin-ready"], comment="(aside)\n\nhi\n")
    assert gate.apply(plan, 9, gh) == 0
    assert gh.calls[0] == ["issue", "edit", "9", "--remove-label", "devin-ready"]
    assert gh.calls[1][:3] == ["label", "create", "premises-missing"]
    assert "--force" not in gh.calls[1]
    assert gh.calls[2] == ["issue", "edit", "9", "--add-label", "premises-missing"]
    assert gh.calls[3][:3] == ["issue", "comment", "9"]
    assert gh.bodies == ["(aside)\n\nhi\n"]


def test_a_failed_label_create_never_blocks_the_rest() -> None:
    gh = _FailOn(["label", "create"])
    plan = gate.Plan(add=["premises-missing"], remove=["devin-ready"], comment="c")
    assert gate.apply(plan, 9, gh) == 0  # create fails when the label exists: ignored
    assert [c[:2] for c in gh.calls] == [
        ["issue", "edit"],
        ["label", "create"],
        ["issue", "edit"],
        ["issue", "comment"],
    ]


def test_every_step_is_attempted_and_the_worst_exit_is_returned() -> None:
    gh = _FailOn(["issue", "edit", "9", "--remove-label", "devin-ready"])
    plan = gate.Plan(add=["premises-missing"], remove=["devin-ready"], comment="c")
    assert gate.apply(plan, 9, gh) == 1
    assert len(gh.calls) == 4


def test_a_failure_in_the_last_step_is_still_reported() -> None:
    gh = _FailOn(["issue", "comment"])
    plan = gate.Plan(add=["premises-missing"], remove=["devin-ready"], comment="c")
    assert gate.apply(plan, 9, gh) == 1


def test_main_reads_the_event_file_and_makes_no_call_when_nothing_changes(tmp_path: Path) -> None:
    ev = tmp_path / "event.json"
    ev.write_text(json.dumps(_event("opened", _COMPLETE)))
    gh = _FakeGh()
    assert gate.main([str(ev)], gh, _no_view) == 0
    assert gh.calls == []


def test_main_carries_out_the_guard(tmp_path: Path) -> None:
    ev = tmp_path / "event.json"
    ev.write_text(
        json.dumps(_event("labeled", "bare", labels=["devin-ready"], label="devin-ready"))
    )
    gh = _FakeGh()
    assert gate.main([str(ev)], gh, _no_view) == 0
    assert gh.calls[0] == ["issue", "edit", "7", "--remove-label", "devin-ready"]
    assert gh.bodies and gh.bodies[0].startswith("(aside)")


def test_main_acts_on_the_issue_as_it_is_now(tmp_path: Path) -> None:
    ev = tmp_path / "event.json"
    ev.write_text(json.dumps(_event("edited", "old bare body", labels=[])))
    gh = _FakeGh()
    current = {"body": _COMPLETE, "labels": [{"name": "premises-missing"}], "createdAt": _NEW}
    assert gate.main([str(ev)], gh, lambda n: current) == 0
    assert gh.calls == [["issue", "edit", "7", "--remove-label", "premises-missing"]]


def test_live_falls_back_to_the_snapshot_when_the_read_fails() -> None:
    ev = _event("edited", "snapshot body")
    got = gate.live(ev, _no_view)
    assert got["issue"].pop(gate.STALE) is True  # marked, so rule 4 adds nothing
    assert got == ev


def test_main_without_an_event_file_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    assert gate.main([], _FakeGh(), _no_view) == 2


def test_another_label_event_does_nothing_even_with_devin_ready_present() -> None:
    plan = gate.decide(_event("labeled", "bare", labels=["devin-ready"], label="needs-triage"))
    assert not plan.add and not plan.remove and not plan.comment


def test_the_guard_clears_a_stale_missing_label_on_a_complete_issue() -> None:
    plan = gate.decide(
        _event(
            "labeled", _NINE, labels=["devin-ready", "premises-missing"], label="devin-ready"
        )
    )
    assert plan.remove == ["premises-missing"] and not plan.comment


def test_a_hostile_body_never_reaches_argv() -> None:
    body = "$(rm -rf /); `id` --remove-label everything\n## Premise checks\n1. a"
    plan = gate.decide(_event("labeled", body, labels=["devin-ready"], label="devin-ready"))
    gh = _FakeGh()
    gate.apply(plan, 9, gh)
    assert all("rm -rf" not in arg for call in gh.calls for arg in call)


# -- the bug-report form exemption (owner ruling 2026-10-28) -------------------


def _bug_form_body(drop: str | None = None) -> str:
    headings = gate._bug_form_headings()
    return "".join(f"{h}\n\nsomething\n\n" for h in headings if h != drop)


def test_the_bug_form_headings_are_read_from_the_form_itself() -> None:
    headings = gate._bug_form_headings()
    assert "### Description" in headings and "### Steps to reproduce" in headings


def test_a_bug_form_report_is_never_labelled() -> None:
    assert gate.decide(_event("opened", _bug_form_body())).add == []


def test_a_body_missing_one_form_heading_is_not_a_form_report() -> None:
    body = _bug_form_body(drop="### Steps to reproduce")
    assert gate.decide(_event("opened", body)).add == ["premises-missing"]


def test_an_unreadable_form_exempts_nothing(tmp_path: Path) -> None:
    assert gate._bug_form_headings(tmp_path / "missing.yml") == []
    assert not gate.is_bug_form(_bug_form_body(), headings=[])


def test_the_devin_guard_still_covers_a_bug_form_report() -> None:
    plan = gate.decide(
        _event("labeled", _bug_form_body(), labels=["devin-ready"], label="devin-ready")
    )
    assert plan.remove == ["devin-ready"]


# -- bug reports answer the verification questions (owner ruling 2026-10-28) --

_VERIFIED = """The health page errors.

## Verification
1. Reproduced on a fresh main (abc123) by loading the health page.
2. GET /health returns 500 with `KeyError: 'x'` (trace below).
3. Clean config, current install, valid credentials; not a typo.
4. No open issue matches; main has no fix.
5. Expected 200 with a status body; got 500.
"""


def test_a_bug_report_without_verification_is_labelled() -> None:
    assert gate.decide(_event("opened", "It errors.", labels=["bug"])).add == ["premises-missing"]


def test_a_verified_bug_report_is_not_labelled() -> None:
    plan = gate.decide(_event("opened", _VERIFIED, labels=["bug"]))
    assert not plan.add and not plan.remove


def test_a_bug_report_cannot_pass_on_premise_answers_alone() -> None:
    assert gate.decide(_event("opened", _COMPLETE, labels=["bug"])).add == ["premises-missing"]


def test_a_work_issue_cannot_pass_on_verification_alone() -> None:
    assert gate.decide(_event("opened", _VERIFIED)).add == ["premises-missing"]


def test_verifying_a_bug_report_clears_the_label() -> None:
    plan = gate.decide(_event("edited", _VERIFIED, labels=["bug", "premises-missing"]))
    assert plan.remove == ["premises-missing"]


def test_one_empty_verification_answer_is_enough_to_label() -> None:
    body = _VERIFIED.replace("4. No open issue matches; main has no fix.", "4. TBD")
    assert gate.decide(_event("opened", body, labels=["bug"])).add == ["premises-missing"]


def test_devin_ready_on_a_verified_bug_still_needs_the_nine_premise_answers() -> None:
    plan = gate.decide(
        _event("labeled", _VERIFIED, labels=["bug", "devin-ready"], label="devin-ready")
    )
    assert plan.remove == ["devin-ready"] and "9 of 9" in plan.comment


# -- the workflow file itself ---------------------------------------------------

_ROOT = _SCRIPT.parents[1]
_WORKFLOW = _ROOT / ".github" / "workflows" / "premise-gate.yml"


def _workflow() -> dict:
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))


def _local_imports(path: Path, seen: set[Path]) -> set[Path]:
    """Repo files ``path`` needs at run time: itself plus every local module it
    imports, transitively (resolved against its own directory and scripts/hooks)."""
    if path in seen:
        return seen
    seen.add(path)
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module]
        else:
            continue
        for name in names:
            for base in (path.parent, _ROOT / "scripts" / "hooks"):
                candidate = base / (name.split(".")[0] + ".py")
                if candidate.exists():
                    _local_imports(candidate, seen)
    return seen


def test_each_job_checks_out_every_file_the_script_needs() -> None:
    needed = {str(p.relative_to(_ROOT)) for p in _local_imports(_SCRIPT, set())}
    needed.add(".github/ISSUE_TEMPLATE/bug_report.yml")
    needed.add("config/issue_labels.yaml")  # read by issue_labels.load, not imported
    for name, job in _workflow()["jobs"].items():
        checkout = next(
            s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout")
        )
        listed = set(checkout["with"]["sparse-checkout"].split())
        assert needed <= listed, (name, sorted(needed - listed))
        assert checkout["with"].get("persist-credentials") is False, name


def test_the_trigger_types() -> None:
    doc = _workflow()
    on = doc.get("on") or doc.get(True)
    assert sorted(on["issues"]["types"]) == ["edited", "labeled", "opened", "reopened", "unlabeled"]


def test_no_event_text_reaches_a_shell() -> None:
    for job in _workflow()["jobs"].values():
        for step in job["steps"]:
            assert "github.event" not in str(step.get("run", ""))
            text = json.dumps(step.get("env") or {})
            assert "github.event.issue" not in text and "github.event.comment" not in text


def test_the_guard_never_queues_and_the_label_job_is_serialized() -> None:
    doc = _workflow()
    jobs = doc["jobs"]
    assert "concurrency" not in jobs["guard"] and "concurrency" not in doc
    assert "devin-ready" in jobs["guard"]["if"] and "'labeled'" in jobs["guard"]["if"]
    assert jobs["label"]["concurrency"]["cancel-in-progress"] is False
    assert "devin-ready" not in jobs["label"]["if"]


# -- second review: one meaning for premises-missing, bug relabels, hardening ---


def test_the_guard_keeps_the_label_when_a_bug_lacks_its_verification() -> None:
    plan = gate.decide(
        _event(
            "labeled",
            _NINE,
            labels=["bug", "premises-missing", "devin-ready"],
            label="devin-ready",
        )
    )
    assert plan.remove == [] and plan.add == [] and not plan.comment


def test_the_guard_on_a_verified_bug_without_the_premise_answers_removes_devin_and_the_label() -> None:
    plan = gate.decide(
        _event(
            "labeled",
            _VERIFIED,
            labels=["bug", "premises-missing", "devin-ready"],
            label="devin-ready",
        )
    )
    assert plan.remove == ["devin-ready", "premises-missing"] and plan.comment


def test_adding_the_bug_label_rechecks_against_verification() -> None:
    plan = gate.decide(_event("labeled", _COMPLETE, labels=["bug"], label="bug"))
    assert plan.add == ["premises-missing"]


def test_removing_the_bug_label_rechecks_against_the_six() -> None:
    plan = gate.decide(_event("unlabeled", _VERIFIED, labels=["premises-missing"], label="bug"))
    assert not plan.add and not plan.remove  # still missing (the six), label already on


def test_removing_the_bug_label_clears_it_when_the_six_are_there() -> None:
    plan = gate.decide(_event("unlabeled", _COMPLETE, labels=["premises-missing"], label="bug"))
    assert plan.remove == ["premises-missing"]


def test_labels_given_as_plain_strings_are_read() -> None:
    ev = _event("opened", _VERIFIED)
    ev["issue"]["labels"] = ["bug"]
    assert not gate.decide(ev).add


def test_a_failed_devin_removal_says_so_in_the_comment() -> None:
    gh = _FailOn(["issue", "edit", "9", "--remove-label", "devin-ready"])
    plan = gate.decide(
        _event("labeled", "bare", labels=["devin-ready"], label="devin-ready", number=9)
    )
    assert gate.apply(plan, 9, gh) == 1
    assert "could NOT be removed" in gh.bodies[0] and "was removed" not in gh.bodies[0]


def test_a_signal_killed_step_counts_as_a_failure() -> None:
    def killed(args: list[str]) -> int:
        return -9 if args[:2] == ["issue", "edit"] and "devin-ready" in args else 0

    assert gate.apply(gate.Plan(remove=["devin-ready"]), 9, killed) == 9


def test_adding_a_bug_form_field_does_not_unexempt_older_reports() -> None:
    older = "### Description\n\nx\n\n### Steps to reproduce\n\ny\n\n### Environment\n\nz\n"
    assert gate.decide(_event("opened", older, labels=["bug"])).add == []


def test_the_label_queue_is_per_issue_and_both_parsers_are_installed() -> None:
    jobs = _workflow()["jobs"]
    assert "github.event.issue.number" in jobs["label"]["concurrency"]["group"]
    for name, job in jobs.items():
        install = " ".join(str(st.get("run", "")) for st in job["steps"])
        assert "pyyaml" in install and "markdown-it-py" in install, name


def test_the_label_job_runs_on_bug_relabels_but_never_on_devin_ready() -> None:
    cond = _workflow()["jobs"]["label"]["if"]
    assert "'bug'" in cond and "unlabeled" in cond and "devin-ready" not in cond


# -- round 1: one may-add rule for both jobs, and an idempotent guard ----------


def test_the_guard_never_labels_a_grandfathered_issue() -> None:
    plan = gate.decide(
        _event(
            "labeled", "old bare spec", labels=["devin-ready"], label="devin-ready", created=_OLD
        )
    )
    assert plan.remove == ["devin-ready"] and plan.add == []


def test_the_guard_never_labels_a_bug_form_report() -> None:
    plan = gate.decide(
        _event("labeled", _bug_form_body(), labels=["devin-ready"], label="devin-ready")
    )
    assert plan.remove == ["devin-ready"] and plan.add == []


def test_the_guard_does_nothing_once_devin_ready_is_gone() -> None:
    plan = gate.decide(_event("labeled", "bare", labels=[], label="devin-ready"))
    assert not plan.add and not plan.remove and not plan.comment


def test_form_headings_inside_a_code_block_do_not_exempt() -> None:
    body = "Work.\n\n```\n### Description\n### Steps to reproduce\n```\n"
    assert gate.decide(_event("opened", body)).add == ["premises-missing"]


def test_the_exemption_headings_come_from_the_form_file(tmp_path: Path) -> None:
    form = tmp_path / "bug_report.yml"
    form.write_text(
        "body:\n"
        "  - type: textarea\n    id: description\n    attributes:\n      label: What broke\n"
        "  - type: textarea\n    id: steps\n    attributes:\n      label: How to see it\n"
        "  - type: textarea\n    id: logs\n    attributes:\n      label: Logs\n",
        encoding="utf-8",
    )
    assert gate._bug_form_headings(form) == ["### What broke", "### How to see it"]


def test_an_unclosed_fence_in_a_real_form_report_keeps_its_exemption() -> None:
    headings = gate._bug_form_headings()
    body = (
        f"{headings[0]}\n\n```\nTraceback (most recent call last):\n\n{headings[1]}\n\n1. run it\n"
    )
    assert gate.decide(_event("opened", body, labels=["bug"])).add == []


def test_a_body_that_does_not_open_with_the_form_is_not_exempt() -> None:
    headings = gate._bug_form_headings()
    body = "Some context first.\n\n" + "".join(f"{h}\n\nx\n\n" for h in headings)
    assert gate.decide(_event("opened", body, labels=["bug"])).add == ["premises-missing"]


def test_a_live_read_without_a_label_list_keeps_the_event_labels() -> None:
    ev = _event("labeled", "bare", labels=["devin-ready"], label="devin-ready")
    for current in ({"body": "bare"}, {"body": "bare", "labels": None}):
        assert "devin-ready" in gate.decide(gate.live(ev, lambda n, c=current: c)).remove


# -- check: the read-only pre-label check ------------------------------------


def _issue(body: str, *labels: str) -> dict:
    return {"body": body, "labels": [{"name": n} for n in labels], "createdAt": _NEW}


@pytest.fixture
def no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    """``check`` is read-only through the injected viewer: any process it starts fails the test."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError(f"check started a process: {args!r}")

    monkeypatch.setattr(gate.subprocess, "run", refuse)


def test_check_passes_an_issue_with_the_nine(
    capsys: pytest.CaptureFixture[str], no_subprocess: None
) -> None:
    gh = _FakeGh()
    assert gate.main(["check", "7"], gh, lambda n: _issue(_NINE)) == 0
    assert "issue 7: ready for devin-ready" in capsys.readouterr().out
    assert gh.calls == []


def test_check_names_every_missing_answer(
    capsys: pytest.CaptureFixture[str], no_subprocess: None
) -> None:
    gh = _FakeGh()
    assert gate.main(["check", "#7"], gh, lambda n: _issue("bare")) == 1
    out = capsys.readouterr().out
    assert [f"missing premise answer {n}:" in out for n in range(1, 10)] == [True] * 9
    assert "NOT ready" in out and "verification" not in out
    assert gh.calls == []


def test_check_on_a_verified_bug_still_needs_the_premise_answers(capsys: pytest.CaptureFixture[str]) -> None:
    assert gate.main(["check", "7"], _FakeGh(), lambda n: _issue(_VERIFIED, "bug")) == 1
    out = capsys.readouterr().out
    assert "missing premise answer 1:" in out and "missing verification" not in out


def test_check_lists_missing_verification_on_a_bug(capsys: pytest.CaptureFixture[str]) -> None:
    assert gate.main(["check", "7"], _FakeGh(), lambda n: _issue(_NINE, "bug")) == 0
    out = capsys.readouterr().out
    assert "missing verification answer 5:" in out and "issue 7: ready for devin-ready" in out


@pytest.mark.parametrize("read", [None, [], "body"])
def test_check_reports_an_unreadable_issue(read: object) -> None:
    assert gate.main(["check", "7"], _FakeGh(), lambda n: read) == 2


def test_check_counts_a_partial_answer_set(capsys: pytest.CaptureFixture[str]) -> None:
    partial = _NINE.replace("8. Evidence: the measured CI runs above.\n", "8.\n")
    assert gate.main(["check", "7"], _FakeGh(), lambda n: _issue(partial)) == 1
    out = capsys.readouterr().out
    assert "missing premise answer 8:" in out and "(1 of 9 missing)" in out


@pytest.mark.parametrize(
    "args", [["check"], ["check", "x"], ["check", "7", "8"], ["check", "\u00b2"], ["check", "##7"]]
)
def test_check_refuses_bad_arguments(args: list[str]) -> None:
    def view(n: int) -> dict:
        raise AssertionError("no read on bad arguments")

    assert gate.main(args, _FakeGh(), view) == 2


def test_view_treats_a_missing_gh_as_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_gh(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("gh")

    monkeypatch.setattr(gate.subprocess, "run", no_gh)
    assert gate._view(7) is None


# -- the summary-missing label (owner, 2026-11-20) -----------------------------

_SUMMARY_NEW = "2026-11-29T00:00:00Z"  # created after SUMMARY_EPOCH
_LONG_SUMMARY = (
    "The guard in `scripts/x.py` compares against the wrong base, so a migration merged "
    "after checkout is reported as deleted and an unrelated PR is blocked. Fixing it "
    "means comparing against the merge base, so only a real deletion is reported.\n\n"
)
_NINE_SUMMARISED = _NINE.replace("Do the thing in `scripts/x.py`.\n", _LONG_SUMMARY)


def test_a_new_issue_without_a_summary_gets_the_label() -> None:
    plan = gate.decide(_event("opened", _NINE, created=_SUMMARY_NEW))
    assert gate.SUMMARY_LABEL in plan.add


def test_a_new_issue_with_a_summary_gets_no_summary_label() -> None:
    plan = gate.decide(_event("opened", _NINE_SUMMARISED, created=_SUMMARY_NEW))
    assert gate.SUMMARY_LABEL not in plan.add


def test_adding_a_summary_removes_the_label() -> None:
    plan = gate.decide(
        _event("edited", _NINE_SUMMARISED, labels=[gate.SUMMARY_LABEL], created=_SUMMARY_NEW)
    )
    assert gate.SUMMARY_LABEL in plan.remove


def test_an_issue_from_before_the_summary_epoch_is_never_newly_labelled() -> None:
    plan = gate.decide(_event("edited", _NINE, created=_NEW))
    assert gate.SUMMARY_LABEL not in plan.add


def test_an_old_issue_still_loses_the_label_once_it_has_a_summary() -> None:
    plan = gate.decide(
        _event("edited", _NINE_SUMMARISED, labels=[gate.SUMMARY_LABEL], created=_OLD)
    )
    assert gate.SUMMARY_LABEL in plan.remove


def test_a_bug_form_report_is_exempt_from_the_summary_label() -> None:
    headings = gate._bug_form_headings()
    body = "\n\n".join(f"{h}\n\nshort" for h in headings) + "\n"
    assert gate.is_bug_form(body)
    plan = gate.decide(_event("opened", body, created=_SUMMARY_NEW))
    assert gate.SUMMARY_LABEL not in plan.add


def test_the_summary_label_is_created_before_it_is_added() -> None:
    assert gate.SUMMARY_LABEL in gate._LABEL_DEFS


def test_summary_chars_stops_at_the_form_and_skips_headings() -> None:
    body = "## Summary\n\nOne two three.\n\n## Premise checks\n1. Observed: x\n\nLater prose."
    assert gate.summary_chars(body) == len("One two three.")
    assert gate.summary_chars("> quoted\n- item\n\n## Verification\n") == len("quoted") + len(
        "item"
    )


# -- the sections-missing label (owner, 2026-12-01) ----------------------------

_SECTIONS_NEW = "2026-12-03T00:00:00Z"  # created after SECTIONS_EPOCH
_SECTIONS = (
    "## What happens\nThe guard reports a merged migration as deleted on main at abc123.\n\n"
    "## Expected\nOnly a real deletion is reported, as docs/x.md:40 states.\n\n"
)
_NINE_FULL = _NINE_SUMMARISED.replace("## Premise checks", _SECTIONS + "## Premise checks", 1)


def test_missing_sections_names_each_absent_section_in_order() -> None:
    assert gate.missing_sections(_NINE_SUMMARISED) == ["What happens", "Expected"]
    assert gate.missing_sections(_NINE_FULL) == []
    only_one = _NINE_SUMMARISED.replace(
        "## Premise checks", "## Expected\nIt passes.\n\n## Premise checks", 1
    )
    assert gate.missing_sections(only_one) == ["What happens"]


def test_a_heading_with_nothing_under_it_does_not_count() -> None:
    empty = _NINE_SUMMARISED.replace(
        "## Premise checks", "## What happens\n\n## Expected\n\n## Premise checks", 1
    )
    assert gate.missing_sections(empty) == ["What happens", "Expected"]


def test_any_heading_depth_and_a_longer_title_count() -> None:
    """The issue form renders its fields as ### headings."""
    body = "### What happens today\nIt crashes.\n\n### Expected behaviour\nIt passes.\n"
    assert gate.missing_sections(body) == []


def test_a_quoted_or_listed_heading_does_not_count() -> None:
    body = "> ## What happens\n> It crashes.\n\n- ## Expected\n  It passes.\n"
    assert gate.missing_sections(body) == ["What happens", "Expected"]


def test_a_new_issue_without_sections_gets_the_label() -> None:
    plan = gate.decide(_event("opened", _NINE_SUMMARISED, created=_SECTIONS_NEW))
    assert gate.SECTIONS_LABEL in plan.add
    plan = gate.decide(_event("opened", _NINE_FULL, created=_SECTIONS_NEW))
    assert gate.SECTIONS_LABEL not in plan.add


def test_adding_the_sections_removes_the_label_even_on_an_old_issue() -> None:
    plan = gate.decide(_event("edited", _NINE_FULL, labels=[gate.SECTIONS_LABEL], created=_OLD))
    assert gate.SECTIONS_LABEL in plan.remove


def test_an_issue_from_before_the_sections_epoch_is_never_newly_labelled() -> None:
    plan = gate.decide(_event("edited", _NINE_SUMMARISED, created=_SUMMARY_NEW))
    assert gate.SECTIONS_LABEL not in plan.add


def test_a_bug_form_report_is_exempt_from_the_sections_label() -> None:
    headings = gate._bug_form_headings()
    body = "\n\n".join(f"{h}\n\nshort" for h in headings) + "\n"
    assert gate.missing_sections(body) == []
    plan = gate.decide(_event("opened", body, created=_SECTIONS_NEW))
    assert gate.SECTIONS_LABEL not in plan.add


def test_the_sections_label_is_created_before_it_is_added() -> None:
    assert gate.SECTIONS_LABEL in gate._LABEL_DEFS


def test_the_feature_form_asks_for_every_required_section() -> None:
    """A web-form issue renders each field as a ### heading, so the form must carry
    a required field per section or every form-filed issue is labelled."""
    import yaml

    form = yaml.safe_load(
        (gate.BUG_FORM.parent / "feature_request.yml").read_text(encoding="utf-8")
    )
    required = {
        item["attributes"]["label"]
        for item in form["body"]
        if isinstance(item, dict) and (item.get("validations") or {}).get("required")
    }
    assert set(gate.REQUIRED_SECTIONS) <= required
def test_a_section_holding_only_a_code_block_is_named_as_empty_not_absent() -> None:
    body = "## What happens\n```\n$ cmd\nTraceback\n```\n\n## Expected\nIt passes.\n"
    assert gate.missing_sections(body) == ["What happens"]
    msg = gate.sections_message(["What happens"], body)
    assert "heading is there but" in msg and "has no sentence under it" in msg
    assert "The body has no" not in msg


def test_an_absent_section_is_named_as_absent() -> None:
    msg = gate.sections_message(["What happens", "Expected"], "## Summary\nx\n")
    assert "The body has no `## What happens` and `## Expected` section." in msg
    assert "heading is there" not in msg


def test_a_deeper_subheading_stays_inside_its_section() -> None:
    body = "## What happens\n### Details\nIt crashes.\n\n## Expected\nIt passes.\n"
    assert gate.missing_sections(body) == []
    shallower = "### What happens\n## Other\nIt crashes.\n\n## Expected\nIt passes.\n"
    assert gate.missing_sections(shallower) == ["What happens"]


def test_the_issue_form_empty_placeholder_is_not_prose() -> None:
    body = "### What happens\n\n_No response_\n\n### Expected\n\nIt passes.\n"
    assert gate.missing_sections(body) == ["What happens"]


def test_the_devin_label_event_also_syncs_the_sections_label() -> None:
    plan = gate.decide(
        _event(
            "labeled",
            _NINE_SUMMARISED,
            labels=["devin-ready"],
            label="devin-ready",
            created=_SECTIONS_NEW,
        )
    )
    assert gate.SECTIONS_LABEL in plan.add
# -- round 1: nesting and the stand-alone summary (PR 5275) --------------------

_P = "It does a thing."


@pytest.mark.parametrize(
    ("body", "missing"),
    [
        # A required subheading inside the other section keeps the outer one open.
        (f"## What happens\n\n### Expected output\n\n{_P}\n\n## Expected\n\n{_P}", []),
        (f"## What happens\n\n{_P}\n\n## Expected\n\n### What happens after the fix\n\n{_P}", []),
        # One paragraph under a nested required heading fills both (a decision).
        (f"## What happens\n\n### Expected output\n\n{_P}", []),
        # A non-required sibling subheading leaves the stack intact.
        (
            f"## What happens\n\n### Details\n\n### Expected output\n\n{_P}\n\n## Expected\n\n{_P}",
            [],
        ),
        # A shallower unrelated heading closes both.
        (
            f"## What happens\n\n### Expected output\n\n## Other\n\n{_P}\n\n## Expected\n\n{_P}",
            ["What happens"],
        ),
        # The premise form never counts as narrative, at any depth.
        (
            f"## What happens\n\n{_P}\n\n## Expected\n\n### Premise checks\n\n1. Observed: x",
            ["Expected"],
        ),
        # Siblings at different depths.
        (f"### What happens\n\n{_P}\n\n## Expected\n\n{_P}", []),
        # Whole words only: "Expectedly" is not "Expected".
        (f"## Expectedly nothing\n\n{_P}\n\n## What happens\n\n{_P}", ["Expected"]),
    ],
)
def test_section_nesting_and_titles(body: str, missing: list[str]) -> None:
    assert gate.missing_sections(body) == missing


def test_the_summary_count_stops_at_the_first_narrative_section() -> None:
    """Owner 2026-12-02: the summary stands alone; What happens never pads it."""
    body = (
        "## Summary\n\nShort one.\n\n## What happens\n\n"
        + "x" * 220
        + "\n\n## Expected\n\nok\n\n## Premise checks\n\n1. a"
    )
    assert gate.summary_chars(body) == len("Short one.")
    assert gate.summary_short({"body": body})


def test_the_summary_count_stops_at_a_form_rendered_section() -> None:
    body = "### Summary\n\nShort one.\n\n### What happens\n\n" + "x" * 220
    assert gate.summary_chars(body) == len("Short one.")


def test_an_expected_subheading_inside_the_summary_ends_the_count() -> None:
    """The accepted edge of the stand-alone rule: any required-section heading,
    at any depth, ends the summary."""
    body = "## Summary\n\n" + "y" * 100 + "\n\n### Expected output\n\n" + "x" * 220
    assert gate.summary_chars(body) == 100


# -- rule 4: required kind / area / source / priority labels ----------------------

_LABELS_NEW = "2026-12-06T00:00:00Z"
_FULL = ["kind:gap", "area:memory", "source:session", "priority:normal"]
_FLAG = "labels-missing"


def _labelled(action="opened", *, labels=(), body=_COMPLETE, created=_LABELS_NEW, label=None,
              user=None, association=None):
    ev = _event(action, body, labels=labels, label=label, created=created)
    if user:
        ev["issue"]["user"] = {"type": user}
    if association:
        ev["issue"]["author_association"] = association
    return ev


def test_rule4_applies_from_the_label_epoch_only() -> None:
    assert _FLAG in gate.decide(_labelled()).add
    before = gate.decide(_labelled(created="2026-12-04T00:00:00Z"))
    assert _FLAG not in before.add and not set(before.add) & {"kind:defect", "source:contributor"}


def test_rule4_a_pre_epoch_issue_only_loses_a_stray_flag() -> None:
    plan = gate.decide(_labelled(labels=[_FLAG], created="2026-12-01T00:00:00Z"))
    assert _FLAG in plan.remove and _FLAG not in plan.add


def test_rule4_a_complete_issue_gets_no_flag_and_loses_one() -> None:
    assert _FLAG not in gate.decide(_labelled(labels=_FULL)).add
    assert _FLAG in gate.decide(_labelled("edited", labels=[*_FULL, _FLAG])).remove


def test_rule4_a_duplicate_axis_keeps_the_flag_and_derives_nothing() -> None:
    plan = gate.decide(_labelled(labels=[*_FULL, "kind:defect", "bug"]))
    assert _FLAG in plan.add and "kind:defect" not in plan.add


def test_rule4_an_invalid_value_is_flagged() -> None:
    plan = gate.decide(_labelled(labels=["kind:bug", *_FULL[1:], "bug"]))
    assert _FLAG in plan.add and "kind:defect" not in plan.add


def test_rule4_the_bug_form_and_the_bug_label_derive_defect() -> None:
    rest = ["area:memory", "source:owner", "priority:low"]
    assert "kind:defect" in gate.decide(_labelled(labels=[*rest, "bug"])).add
    plan = gate.decide(_labelled(labels=rest, body=_bug_form_body()))
    assert "kind:defect" in plan.add and _FLAG not in plan.add  # derivation completes it


def test_rule4_an_outside_user_derives_contributor_and_a_bot_never_does() -> None:
    rest = ["kind:gap", "area:memory", "priority:low"]
    ext = gate.decide(_labelled(labels=rest, user="User", association="NONE"))
    assert "source:contributor" in ext.add and _FLAG not in ext.add
    bot = gate.decide(_labelled(labels=rest, user="Bot", association="NONE"))
    assert "source:contributor" not in bot.add and _FLAG in bot.add
    owner = gate.decide(_labelled(labels=rest, user="User", association="OWNER"))
    assert "source:contributor" not in owner.add and _FLAG in owner.add


@pytest.mark.parametrize("action", ["labeled", "unlabeled"])
@pytest.mark.parametrize("name", ["kind:gap", "Area:memory", "source:owner", "priority:high"])
def test_rule4_an_axis_label_event_runs_the_sync(action, name) -> None:
    plan = gate.decide(_labelled(action, labels=["kind:gap"], label=name))
    assert _FLAG in plan.add


def test_rule4_an_unrelated_label_event_does_nothing() -> None:
    # `help wanted` was the example here until rule 5 made invitation adds a trigger.
    assert gate.decide(_labelled("labeled", labels=[], label="documentation")) == gate.Plan()


def test_rule4_the_guard_path_never_touches_the_flag() -> None:
    """The guard job is not serialized with the label job; a stale read there could
    land a wrong flag, so only the label job syncs it."""
    plan = gate.decide(_labelled("labeled", labels=["devin-ready"], label="devin-ready"))
    assert _FLAG not in plan.add and _FLAG not in plan.remove
    plan = gate.decide(_labelled("labeled", labels=["devin-ready", *_FULL, _FLAG],
                                 label="devin-ready"))
    assert _FLAG not in plan.remove


def test_rule4_a_failed_live_read_derives_nothing_but_still_flags(capsys) -> None:
    """A queued run whose re-read failed holds the event's snapshot: a ``kind:``
    added since is not in it, and ``--add-label`` never replaces, so deriving
    ``kind:defect`` there would leave two kinds. The flag still follows the
    snapshot: a label change since fired its own event, which judges it again."""
    rest = ["area:memory", "source:owner", "priority:low", "bug"]
    plan = gate.decide(gate.live(_labelled(labels=rest), _no_view))
    assert "kind:defect" not in plan.add and _FLAG in plan.add
    assert "could not be read" in capsys.readouterr().err
    complete = gate.decide(gate.live(_labelled("edited", labels=[*_FULL, _FLAG]), _no_view))
    assert _FLAG in complete.remove
    # The same event read live still derives, and the derivation completes it.
    live_plan = gate.decide(_labelled(labels=rest))
    assert "kind:defect" in live_plan.add and _FLAG not in live_plan.add
    # A read that returns no label list keeps the snapshot's labels: stale too.
    partial = gate.live(_labelled(labels=["bug"]), lambda n: {"body": "b"})
    assert partial["issue"][gate.STALE] is True


def test_rule4_an_unreadable_label_file_skips_only_this_rule(monkeypatch, capsys) -> None:
    def broken(*_a, **_k):
        raise gate._labels.LabelConfigError("config/issue_labels.yaml: gone")

    monkeypatch.setattr(gate._labels, "load", broken)
    plan = gate.decide(_labelled(labels=[_FLAG]))
    assert _FLAG not in plan.add and _FLAG not in plan.remove  # left as it was
    assert "required-label check skipped" in capsys.readouterr().err


def test_rule4_apply_creates_a_derived_label_and_the_flag_before_adding() -> None:
    gh = _FakeGh()
    assert gate.apply(gate.Plan(add=["kind:defect", _FLAG]), 9, gh) == 0
    creates = [c[2] for c in gh.calls if c[:2] == ["label", "create"]]
    assert creates == ["kind:defect", _FLAG]
    color, description = gate._labels.load().defs["kind:defect"]
    assert gh.calls[0] == ["label", "create", "kind:defect", "--color", color,
                           "--description", description]
    assert gh.calls[-1] == ["issue", "edit", "9", "--add-label", "kind:defect",
                            "--add-label", _FLAG]


def test_rule4_the_label_job_runs_on_every_axis_prefix() -> None:
    cond = _workflow()["jobs"]["label"]["if"]
    for axis in gate._labels.AXES:
        assert f"startsWith(github.event.label.name, '{axis}:')" in cond, axis


# -- rule 5: no contributor invitation on an issue that is waiting --------------


@pytest.mark.parametrize("hold", ["blocked", "needs-architecture-session", "parked"])
@pytest.mark.parametrize("invite", ["help wanted", "good first issue"])
def test_rule5_a_hold_label_removes_the_invitation_on_open(hold: str, invite: str) -> None:
    # `proposal` mirrors the body on open/edit, so it is covered by the in-run
    # proposal test below, not by a hand-set label here.
    plan = gate.decide(_event("opened", _COMPLETE, labels=[invite, hold]))
    assert invite in plan.remove


def test_rule5_both_invitations_go_together() -> None:
    plan = gate.decide(
        _event("edited", _COMPLETE, labels=["help wanted", "good first issue", "blocked"])
    )
    assert {"help wanted", "good first issue"} <= set(plan.remove)


def test_rule5_no_hold_keeps_the_invitation() -> None:
    plan = gate.decide(_event("opened", _COMPLETE, labels=["help wanted"]))
    assert "help wanted" not in plan.remove


def test_rule5_a_proposal_the_gate_adds_in_this_run_counts() -> None:
    # A label added with the workflow's token starts no new run, so the same run
    # must see its own proposal add.
    body = _NINE.replace("Stated: docs/x.md:40", "Stated: nowhere")
    plan = gate.decide(_event("opened", body, labels=["help wanted"]))
    assert "proposal" in plan.add
    assert "help wanted" in plan.remove


@pytest.mark.parametrize("changed", ["blocked", "parked", "needs-architecture-session"])
def test_rule5_adding_a_hold_label_removes_the_invitation(changed: str) -> None:
    plan = gate.decide(_event("labeled", _COMPLETE, labels=["help wanted", changed], label=changed))
    assert plan.remove == ["help wanted"] and plan.add == [] and not plan.comment


def test_rule5_adding_an_invitation_to_a_blocked_issue_removes_it() -> None:
    plan = gate.decide(
        _event(
            "labeled", _COMPLETE, labels=["good first issue", "blocked"], label="good first issue"
        )
    )
    assert plan.remove == ["good first issue"] and plan.add == []


def test_rule5_a_hold_label_event_runs_the_whole_label_job() -> None:
    # The run a hold-label add starts may be the only one that survives the
    # concurrency group, so it applies rules 1-4 too, as a bug/axis relabel does.
    plan = gate.decide(
        _event("labeled", "Just a bug report.", labels=["blocked", "help wanted"], label="blocked")
    )
    assert "premises-missing" in plan.add and "help wanted" in plan.remove


def test_rule5_a_stale_hand_set_proposal_does_not_remove_the_invitation() -> None:
    # The full job re-syncs `proposal` from the body first, so a hand-set label the
    # body does not support decides nothing (owner ruling 2026-11-15).
    plan = gate.decide(
        _event("labeled", _COMPLETE, labels=["proposal", "help wanted"], label="help wanted")
    )
    assert "proposal" in plan.remove and "help wanted" not in plan.remove


def test_rule5_a_stale_proposal_in_another_case_does_not_remove_the_invitation() -> None:
    plan = gate.decide(_event("opened", _COMPLETE, labels=["Proposal", "help wanted"]))
    assert "Proposal" in plan.remove and "help wanted" not in plan.remove
    assert "proposal" not in plan.add


def test_rule5_first_timers_only_is_an_invitation_too() -> None:
    plan = gate.decide(_event("opened", _COMPLETE, labels=["first-timers-only", "blocked"]))
    assert "first-timers-only" in plan.remove


def test_rule5_removes_nothing_when_the_current_labels_are_unreadable() -> None:
    # The hold may have been cleared since the snapshot; a failed read leaves the
    # snapshot marked STALE, and a wrong removal is never undone.
    event = gate.live(
        _event("labeled", _COMPLETE, labels=["blocked", "help wanted"], label="help wanted"),
        view=lambda _n: None,
    )
    plan = gate.decide(event)
    assert "help wanted" not in plan.remove


def test_rule5_removes_nothing_when_the_read_has_no_label_list() -> None:
    event = gate.live(
        _event("labeled", _COMPLETE, labels=["blocked", "help wanted"], label="help wanted"),
        view=lambda _n: {"body": _COMPLETE},
    )
    plan = gate.decide(event)
    assert "help wanted" not in plan.remove


def test_rule5_label_names_compare_without_case() -> None:
    plan = gate.decide(_event("opened", _COMPLETE, labels=["Help Wanted", "Blocked"]))
    assert "Help Wanted" in plan.remove


def test_rule5_the_label_job_runs_on_hold_and_invitation_label_adds() -> None:
    cond = _workflow()["jobs"]["label"]["if"]
    for name in (*gate.INVITE_LABELS, *gate.HOLD_EVENT_LABELS, gate.DESIGN_LABEL):
        assert f"github.event.label.name == '{name}'" in cond, name


# -- rule 5, 2026-12-13: waiting states, gated kinds and design-decided ----------


def test_rule5_maintainers_only_removes_the_invitation() -> None:
    plan = gate.decide(_event("edited", _COMPLETE, labels=["help wanted", "maintainers-only"]))
    assert "help wanted" in plan.remove


def test_rule5_a_standing_premises_missing_removes_the_invitation() -> None:
    labels = ["help wanted", "premises-missing"]
    plan = gate.decide(_event("edited", "Just a bug report.", labels=labels))
    assert "help wanted" in plan.remove


@pytest.mark.parametrize("spelling", ["Premises-Missing", "PREMISES-MISSING"])
def test_rule5_a_mixed_case_premises_missing_clears_and_keeps_the_invitation(spelling) -> None:
    # The writer must match the hold the way rule 5 reads it (without case), or an
    # answered issue keeps a stale hold and loses its invitation (PR #5754 round 1).
    plan = gate.decide(_event("edited", _COMPLETE, labels=["help wanted", spelling]))
    assert spelling in plan.remove and "help wanted" not in plan.remove


def test_rule5_a_mixed_case_premises_missing_still_holds_while_unanswered() -> None:
    plan = gate.decide(
        _event("edited", "Just a bug report.", labels=["help wanted", "Premises-Missing"])
    )
    assert "help wanted" in plan.remove and gate.MISSING_LABEL not in plan.add


def test_a_mixed_case_premises_missing_is_not_added_twice() -> None:
    plan = gate.decide(_event("edited", "Just a bug report.", labels=["Premises-Missing"]))
    assert gate.MISSING_LABEL not in plan.add


def test_rule5_premises_answered_in_this_run_lift_that_hold() -> None:
    # Rule 2 removes premises-missing once the body answers them; rule 5 judges the
    # labels as the run leaves them, so that hold no longer strips.
    plan = gate.decide(_event("edited", _COMPLETE, labels=["help wanted", "premises-missing"]))
    assert "premises-missing" in plan.remove and "help wanted" not in plan.remove


def test_rule5_needs_genesis_instance_is_an_invitation() -> None:
    plan = gate.decide(_event("opened", _COMPLETE, labels=["needs-genesis-instance", "blocked"]))
    assert "needs-genesis-instance" in plan.remove


def test_rule5_a_premises_missing_the_gate_adds_in_this_run_counts() -> None:
    plan = gate.decide(_event("opened", "Just a bug report.", labels=["help wanted"]))
    assert "premises-missing" in plan.add and "help wanted" in plan.remove


@pytest.mark.parametrize("kind", ["kind:gap", "kind:hardening", "kind:tracking", "Kind:Gap"])
def test_rule5_a_gated_kind_without_design_decided_loses_the_invitation(kind: str) -> None:
    plan = gate.decide(_event("edited", _COMPLETE, labels=["help wanted", kind]))
    assert "help wanted" in plan.remove


@pytest.mark.parametrize("decided", ["design-decided", "Design-Decided"])
def test_rule5_design_decided_keeps_the_invitation_on_a_gated_kind(decided: str) -> None:
    plan = gate.decide(_event("edited", _COMPLETE, labels=["help wanted", "kind:gap", decided]))
    assert "help wanted" not in plan.remove


def test_rule5_a_hold_label_beats_design_decided() -> None:
    labels = ["help wanted", "kind:gap", "design-decided", "maintainers-only"]
    plan = gate.decide(_event("edited", _COMPLETE, labels=labels))
    assert "help wanted" in plan.remove


@pytest.mark.parametrize("kind", ["kind:defect", "kind:docs"])
def test_rule5_an_ungated_kind_keeps_the_invitation(kind: str) -> None:
    plan = gate.decide(_event("edited", _COMPLETE, labels=["help wanted", kind]))
    assert "help wanted" not in plan.remove


def test_rule5_an_issue_with_no_kind_keeps_the_invitation() -> None:
    plan = gate.decide(_event("edited", _COMPLETE, labels=["help wanted", "area:memory"]))
    assert "help wanted" not in plan.remove


def test_rule5_two_kinds_with_one_gated_count_as_gated() -> None:
    labels = ["help wanted", "kind:defect", "kind:gap"]
    plan = gate.decide(_event("edited", _COMPLETE, labels=labels))
    assert "help wanted" in plan.remove


def test_rule5_removing_design_decided_runs_the_job_and_strips() -> None:
    plan = gate.decide(
        _event("unlabeled", _COMPLETE, labels=["help wanted", "kind:gap"], label="design-decided")
    )
    assert "help wanted" in plan.remove


def test_rule5_adding_design_decided_runs_the_job_and_keeps() -> None:
    # The canary: the area/source/priority axes are missing, so the label job (rule
    # 4) flags labels-missing only if this event actually ran it.
    labels = ["help wanted", "kind:gap", "design-decided"]
    plan = gate.decide(
        _labelled("labeled", labels=labels, label="design-decided", body=_NINE_FULL)
    )
    assert _FLAG in plan.add and gate.MISSING_LABEL not in plan.add
    assert "help wanted" not in plan.remove


def test_rule5_adding_maintainers_only_runs_the_whole_label_job() -> None:
    labels = ["help wanted", "maintainers-only"]
    plan = gate.decide(_event("labeled", _COMPLETE, labels=labels, label="maintainers-only"))
    assert plan.remove == ["help wanted"]


def test_rule5_the_label_job_runs_on_design_decided_removal() -> None:
    # The workflow `if:` admits `unlabeled` only for the first group; design-decided
    # must be in it, or removing the label strips nothing.
    cond = _workflow()["jobs"]["label"]["if"]
    first_group = cond.split("|| (github.event.action == 'labeled'")[0]
    assert "github.event.action == 'unlabeled'" in first_group
    assert f"github.event.label.name == '{gate.DESIGN_LABEL}'" in first_group


@pytest.mark.parametrize(
    "name",
    [*gate.INVITE_LABELS, *gate.HOLD_EVENT_LABELS, gate.DESIGN_LABEL, "bug", "kind:gap"],
)
def test_rule5_every_label_the_workflow_admits_runs_the_label_job(name: str) -> None:
    # Parity: an event the workflow runs for must not return an empty plan by
    # skipping the label job (a no-op run can displace a pending real one).
    plan = gate.decide(_event("labeled", "Just a bug report.", labels=[name], label=name))
    assert "premises-missing" in plan.add, name


# -- rule 5, 2026-12-16: area:gates is maintainers-only, always ----------------------


@pytest.mark.parametrize("invite", ["help wanted", "good first issue", "needs-genesis-instance"])
@pytest.mark.parametrize("area", ["area:gates", "Area:Gates"])
def test_rule5_an_invitation_on_a_gates_issue_is_removed_on_open(invite: str, area: str) -> None:
    plan = gate.decide(_event("opened", _COMPLETE, labels=[invite, "kind:defect", area]))
    assert invite in plan.remove


def test_rule5_design_decided_does_not_reopen_a_gates_issue() -> None:
    labels = ["help wanted", "kind:defect", "area:gates", "design-decided"]
    plan = gate.decide(_event("opened", _COMPLETE, labels=labels))
    assert "help wanted" in plan.remove


def test_rule5_moving_an_issue_into_gates_removes_its_invitation() -> None:
    labels = ["help wanted", "kind:defect", "area:gates"]
    plan = gate.decide(_event("labeled", _COMPLETE, labels=labels, label="area:gates"))
    assert "help wanted" in plan.remove


def test_rule5_adding_an_invitation_to_a_gates_issue_removes_it() -> None:
    labels = ["good first issue", "kind:docs", "area:gates"]
    plan = gate.decide(_event("labeled", _COMPLETE, labels=labels, label="good first issue"))
    assert "good first issue" in plan.remove


def test_rule5_another_area_keeps_its_invitation() -> None:
    labels = ["help wanted", "kind:defect", "area:tooling"]
    plan = gate.decide(_event("opened", _COMPLETE, labels=labels))
    assert "help wanted" not in plan.remove
