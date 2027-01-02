from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import pr_queue_sweep as sweep  # noqa: E402

from genesis.session_awareness import repo_pulse_gh  # noqa: E402

NOW = datetime(2026, 11, 13, 12, tzinfo=UTC)
SHA = "a" * 40


def _pr(
    number, *, labels=(), draft=False, mergeable="MERGEABLE", head=None, updated=None,
    base="main",
):
    labels = [{"name": label} for label in labels]
    return {
        "number": number,
        "title": f"Queue | PR {number}",
        "url": f"https://github.com/o/r/pull/{number}",
        "isDraft": draft,
        "mergeable": mergeable,
        "updatedAt": updated or "2026-11-10T00:00:00Z",
        "createdAt": "2026-11-01T00:00:00Z",
        "headRefOid": head or f"{number:040x}",
        "baseRefName": base,
        "labels": {
            "totalCount": len(labels),
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": labels,
        },
        "commits": {"nodes": [{"commit": {"committedDate": "2026-11-09T00:00:00Z"}}]},
    }


def _listing(prs, repo_url="https://github.com/o/r"):
    payload = {"data": {"repository": {
        "url": repo_url,
        "defaultBranchRef": {"name": "main"},
        "pullRequests": {
            "totalCount": len(prs),
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": prs,
        },
    }}}
    return json.dumps(payload)


def _comments(comments):
    return json.dumps({"data": {"repository": {"pullRequest": {
        "comments": {
            "totalCount": len(comments),
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": comments,
        },
    }}}})


def _runner(
    prs, *, comments=None, mergeability=None, fail_listing=False,
    repo_name="o/r", repo_url="https://github.com/o/r", comment_error=(),
    identity_reads=None,
):
    calls = []
    comments = comments or {}
    mergeability = mergeability or {}
    identity_reads = identity_reads or {}
    identity_positions = {}

    async def run(argv):
        calls.append(argv)
        if argv[1] == "repo":
            return 0, repo_name + "\n", ""
        if argv[1] == "pr":
            number = int(argv[3])
            fields = argv[argv.index("--json") + 1]
            if fields == "headRefOid,updatedAt":
                snapshots = identity_reads.get(number)
                if snapshots is None:
                    row = next(pr for pr in prs if pr["number"] == number)
                    snapshots = [{
                        "head_sha": row["headRefOid"],
                        "updated_at": row["updatedAt"],
                    }]
                index = identity_positions.get(number, 0)
                identity_positions[number] = index + 1
                snapshot = snapshots[min(index, len(snapshots) - 1)]
                if "error" in snapshot:
                    return 1, "", snapshot["error"]
                return 0, json.dumps({
                    "headRefOid": snapshot["head_sha"],
                    "updatedAt": snapshot["updated_at"],
                }), ""
            return 0, mergeability.get(number, "UNKNOWN") + "\n", ""
        if argv[1] == "api":
            query = next(arg for arg in argv if arg.startswith("query="))
            if "pullRequests(states:OPEN" in query:
                if fail_listing:
                    return 1, "", "API unavailable"
                return 0, _listing(prs, repo_url), ""
            if "comments(first:100" in query:
                number = int(next(arg.split("=", 1)[1] for arg in argv if arg.startswith("number=")))
                if number in comment_error:
                    return 1, "", "comment API unavailable"
                return 0, _comments(comments.get(number, [])), ""
            raise AssertionError(f"unexpected GraphQL query: {query[:80]}")
        raise AssertionError(argv)

    return run, calls


UNREADABLE_ROW = (
    "review-body    : BLOCK — could not read review-body comments — "
    "review status UNREADABLE (retry), not clean."
)


def _install_fake_gate(
    tmp_path, monkeypatch, *, fail=(), blocked=(), pins=None, moved=(), unreadable=(),
):
    script = tmp_path / "fake-gate.py"
    calls = tmp_path / "gate-calls"
    pins = pins or {}
    ok = [
        "mergeable      : MERGEABLE", "ci             : green",
        "base-branch    : ok (default)", "pin-receipts   : ok (current)",
        "e2e-plan       : advisory — evidence declared", "codex-at-head  : ok (at head)",
        "rounds         : 1/5", "scheduled-claude: ok (at head)",
        "review-body    : ok", "inline-findings: ok (P2s: 0, P3s: 0)",
        "main-reverts   : advisory — clean", "rework         : ok (current)",
        "merge-with     : __PIN__",
    ]
    blocked_rows = [row for row in ok if not row.startswith("merge-with")]
    blocked_rows[8] = "review-body    : BLOCK — unanswered"
    blocked_rows[9] = "inline-findings: BLOCK — score 1.0"
    unreadable_rows = list(blocked_rows)
    unreadable_rows[8] = UNREADABLE_ROW
    def emit(rows, verdict):
        output = []
        for row in rows:
            if row.startswith("merge-with"):
                output.append(
                    "pin = pins.get(n, format(n, '040x'))\n"
                    "if isinstance(pin, list):\n"
                    " index = pin_indexes.get(n, 0)\n"
                    " pin_indexes[n] = index + 1\n"
                    " pin = pin[min(index, len(pin) - 1)]\n"
                    "print('merge-with     : --match-head-commit ' + pin)"
                )
            elif row.startswith("codex-at-head"):
                output.append(
                    f"print('codex-at-head  : ok; HEAD MOVED after gate verification' "
                    f"if n in moved else {row!r})"
                )
            else:
                output.append(f"print({row!r})")
        return output + [f"print({verdict!r})"]
    lines = [
        "from pathlib import Path", "import sys",
        "n = int(sys.argv[sys.argv.index('--check-pr') + 1])",
        f"pins = {dict(pins)!r}",
        "pin_indexes = {}",
        f"moved = {set(moved)!r}",
        f"Path({str(calls)!r}).open('a').write(str(n) + '\\n')",
        f"if n in {set(fail)!r}:", " print('verdict        : malformed')", " sys.exit(2)",
        f"if n in {set(blocked)!r}:",
        *[f" {line}" for line in emit(blocked_rows, "verdict        : 2 gate(s) would block")],
        " print('  indented detail: not a gate row')", " sys.exit(1)",
        f"if n in {set(unreadable)!r}:",
        *[f" {line}" for line in emit(unreadable_rows, "verdict        : 2 gate(s) would block")],
        " sys.exit(1)",
        *emit(ok, "verdict        : MERGEABLE (all gates pass)"),
    ]
    script.write_text("\n".join(lines) + "\n")
    monkeypatch.setattr(sweep, "GUARD_PATH", script)
    return calls


def _load(root):
    return json.loads((root / "worklist.json").read_text(encoding="utf-8"))


def _canonical(monkeypatch):
    monkeypatch.setattr(sweep.guard, "_canonical_public_repo", lambda: "o/r")
    monkeypatch.setattr(sweep, "UNKNOWN_REREAD_DELAY", 0)


@pytest.mark.asyncio
async def test_gate_report_for_moved_head_is_preserved_but_untrusted(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    old = _pr(1)
    new_head = "b" * 40
    _install_fake_gate(tmp_path, monkeypatch, pins={1: new_head})
    runner, _ = _runner([old], identity_reads={1: [
        {"head_sha": old["headRefOid"], "updated_at": old["updatedAt"]},
        {"head_sha": new_head, "updated_at": "2026-11-11T00:00:00Z"},
    ]})

    assert await sweep._sweep(tmp_path / "state", runner=runner, now=NOW) == 0

    pr = _load(tmp_path / "state")["prs"][0]
    assert pr["report_attempt"]["reported_head_sha"] == new_head
    assert pr["report_attempt"]["read_at"] == sweep._stamp(NOW)
    assert "merge-with" in pr["report_attempt"]["stdout"]
    assert pr["report_status"] == "error"
    assert pr["readiness_status"] == "unknown"
    assert pr["state"] == "blocked"
    assert pr["gate"] is None


@pytest.mark.asyncio
async def test_gate_head_moved_row_is_untrusted_even_when_verdict_passes(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch, moved={1})
    runner, _ = _runner([_pr(1)])

    assert await sweep._sweep(tmp_path / "state", runner=runner, now=NOW) == 0

    pr = _load(tmp_path / "state")["prs"][0]
    assert "HEAD MOVED" in pr["report_attempt"]["stdout"]
    assert pr["report_attempt"]["verdict_kind"] == "MERGEABLE"
    assert pr["report_status"] == "error"
    assert pr["readiness_status"] == "unknown"


@pytest.mark.asyncio
async def test_gate_identity_read_failure_never_marks_pr_ready(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch)
    listed = _pr(1)
    runner, _ = _runner([listed], identity_reads={1: [
        {"error": "identity API unavailable"},
        {"head_sha": listed["headRefOid"], "updated_at": listed["updatedAt"]},
    ]})

    assert await sweep._sweep(tmp_path / "state", runner=runner, now=NOW) == 0

    pr = _load(tmp_path / "state")["prs"][0]
    assert "identity API unavailable" in pr["report_error"]
    assert pr["report_status"] == "error"
    assert pr["readiness_status"] == "unknown"
    assert pr["state"] == "blocked"


@pytest.mark.asyncio
async def test_identity_runner_timeout_is_published_as_per_pr_error(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch)
    listed = _pr(1)
    base_runner, _ = _runner([listed])

    async def runner(argv):
        if argv[1] == "pr" and argv[argv.index("--json") + 1] == "headRefOid,updatedAt":
            raise TimeoutError("identity command timed out")
        return await base_runner(argv)

    assert await sweep._sweep(tmp_path / "state", runner=runner, now=NOW) == 0

    pr = _load(tmp_path / "state")["prs"][0]
    assert "identity command timed out" in pr["report_error"]
    assert pr["readiness_status"] == "unknown"
    assert pr["state"] == "blocked"


def test_clean_gate_without_a_complete_pin_is_untrusted():
    updated = "2026-11-10T00:00:00Z"
    report, error = sweep._gate_report(
        SHA, updated, sweep._stamp(NOW),
        (0, "mergeable : MERGEABLE\nverdict : MERGEABLE (all gates pass)\n", "", None),
    )
    identity = {"head_sha": SHA, "updated_at": updated}

    assert error is None
    assert "pin" in sweep._gate_identity_error(report, SHA, updated, identity, identity)


@pytest.mark.asyncio
async def test_gate_exit_one_with_blocking_verdict_preserves_only_top_level_rows(
    tmp_path, monkeypatch
):
    calls = _install_fake_gate(tmp_path, monkeypatch, blocked={7})
    result = await sweep._run_gate(7, "o/r")
    report, error = sweep._gate_report(SHA, "now", sweep._stamp(NOW), result)

    assert error is None
    assert report["verdict_kind"] == "BLOCKED"
    assert report["rows"]["inline-findings"] == "BLOCK — score 1.0"
    assert all("indented" not in row["name"] for row in report["raw_rows"])
    assert len(report["raw_rows"]) == 13
    assert sweep._finding_only({"gate": report})
    assert calls.read_text().strip() == "7"


@pytest.mark.asyncio
async def test_budget_carries_unread_prs_then_reuses_unchanged_reports(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    calls = _install_fake_gate(tmp_path, monkeypatch)
    prs = [_pr(n) for n in range(1, 18)]
    runner, _ = _runner(prs)
    root = tmp_path / "state"

    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    first = _load(root)
    assert sum(pr["gate"] is not None for pr in first["prs"]) == 15
    pending = [pr for pr in first["prs"] if pr["gate"] is None]
    assert [pr["number"] for pr in pending] == [16, 17]
    assert all(pr["report_status"] == "unread" and pr["report_pending"] for pr in pending)
    assert len(calls.read_text().splitlines()) == 15

    assert await sweep._sweep(root, runner=runner, now=NOW + timedelta(hours=1)) == 0
    second = _load(root)
    assert len(calls.read_text().splitlines()) == 17
    assert all(pr["gate"] is not None for pr in second["prs"])
    assert [p["gate"]["read_at"] for p in second["prs"][:15]] == [
        p["gate"]["read_at"] for p in first["prs"][:15]
    ]


def test_report_order_is_never_attempted_then_oldest_read_or_attempt():
    never = {"number": 1, "gate": None, "report_attempted_at": None}
    failed = {"number": 2, "gate": None, "report_attempted_at": sweep._stamp(NOW)}
    newer = {"number": 3, "gate": {"read_at": sweep._stamp(NOW - timedelta(hours=2))}}
    older = {"number": 4, "gate": {"read_at": sweep._stamp(NOW - timedelta(hours=25))}}

    assert [p["number"] for p in sorted([newer, failed, older, never], key=sweep._candidate_key)] == [
        1, 4, 3, 2,
    ]


@pytest.mark.asyncio
async def test_changed_head_invalidates_report_and_pr_refresh_preserves_queue(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    old_head = _pr(2)["headRefOid"]
    calls = _install_fake_gate(
        tmp_path, monkeypatch,
        pins={2: old_head},
    )
    prs = [_pr(1), _pr(2)]
    runner, _ = _runner(prs)
    root = tmp_path / "state"
    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    old = _load(root)
    prs[1] = _pr(2, head="b" * 40)
    fake_gate = Path(sweep.GUARD_PATH)
    fake_gate.write_text(fake_gate.read_text().replace(old_head, "b" * 40))

    assert await sweep._sweep(
        root, runner=runner, forced_pr=2, now=NOW + timedelta(hours=1)
    ) == 0
    current = _load(root)
    assert [p["number"] for p in current["prs"]] == [1, 2]
    assert current["prs"][0]["gate"]["read_at"] == old["prs"][0]["gate"]["read_at"]
    assert current["prs"][1]["gate"]["reported_head_sha"] == "b" * 40
    assert calls.read_text().splitlines() == ["1", "2", "2"]


@pytest.mark.asyncio
async def test_failed_listing_does_not_publish_and_reports_partial_count(tmp_path, monkeypatch, capsys):
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch)
    good, _ = _runner([_pr(1)])
    root = tmp_path / "state"
    assert await sweep._sweep(root, runner=good, now=NOW) == 0
    before = [(root / "worklist.json").read_text(), (root / "worklist.md").read_text()]
    failed, _ = _runner([_pr(1)], fail_listing=True)

    assert await sweep._sweep(root, runner=failed, now=NOW + timedelta(hours=1)) == 1
    assert [(root / "worklist.json").read_text(), (root / "worklist.md").read_text()] == before
    assert "limit_hit=true read=0 open_total=0" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_scope_mismatch_skips_listing_and_state_creation(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    runner, calls = _runner([], repo_name="fork/r", fail_listing=True)
    root = tmp_path / "out-of-scope"

    assert await sweep._sweep(root, runner=runner) == 0

    assert [argv[1] for argv in calls] == ["repo"]
    assert not root.exists()


def test_missing_canonical_repo_skips_before_resolving_state_root(monkeypatch):
    monkeypatch.setattr(sweep.guard, "_canonical_public_repo", lambda: None)
    monkeypatch.setattr(sweep, "genesis_home", lambda: (_ for _ in ()).throw(AssertionError()))

    assert sweep.main([]) == 0


@pytest.mark.asyncio
async def test_unknown_mergeability_is_reread_once_and_gate_errors_are_published(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch, fail={2})
    prs = [_pr(1, mergeable="UNKNOWN"), _pr(2)]
    runner, calls = _runner(prs, mergeability={1: "UNKNOWN"})
    root = tmp_path / "state"

    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    out = _load(root)
    assert sum(
        argv[1] == "pr" and argv[argv.index("--json") + 1] == "mergeable"
        for argv in calls
    ) == 1
    assert out["prs"][0]["mergeable"] == "UNKNOWN"
    assert out["prs"][0]["conflict_files"] == []
    assert out["prs"][0]["state"] == "blocked"
    assert out["prs"][0]["readiness_status"] == "unknown"
    assert out["prs"][0]["gate"]["verdict"] == "MERGEABLE (all gates pass)"
    assert out["prs"][1]["gate"] is None
    assert out["prs"][1]["report_status"] == "error"
    assert "Could not read" in (root / "worklist.md").read_text()

    _install_fake_gate(tmp_path, monkeypatch)
    assert await sweep._sweep(root, runner=runner, now=NOW + timedelta(hours=1)) == 0
    recovered = _load(root)
    by_number = {pr["number"]: pr for pr in recovered["prs"]}
    assert by_number[2]["report_status"] == "fresh"
    assert by_number[2]["report_error"] is None
    assert by_number[1]["state"] == "blocked"
    assert by_number[1]["readiness_status"] == "unknown"


@pytest.mark.asyncio
async def test_comments_and_conflict_fetch_errors_publish_without_ready_state(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch)
    prs = [_pr(1, labels=("parked",)), _pr(2, labels=("parked",), mergeable="CONFLICTING")]
    runner, _ = _runner(
        prs, comment_error={1}, repo_url="file:///missing-pr-queue-test-remote.git"
    )
    root = tmp_path / "state"

    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    out = _load(root)
    by_number = {pr["number"]: pr for pr in out["prs"]}
    assert by_number[1]["readiness_status"] == "unknown"
    assert "comment read failed" in by_number[1]["error"]
    assert by_number[2]["readiness_status"] == "unknown"
    assert "scratch fetch failed" in by_number[2]["error"]
    assert all(pr["state"] != "ready" for pr in out["prs"])
    markdown = (root / "worklist.md").read_text()
    conflict = next(line for line in markdown.splitlines() if "#2" in line)
    assert "parked comment missing" in conflict
    assert "gate read" in conflict
    groups = [markdown.index(f"## {title}") for title in (
        "Ready for the maintainer's yes", "Blocked only by unanswered findings", "Conflicting",
        "Drafts with no named state", "Untouched for more than 3 days", "Could not read",
        "Other states",
    )]
    assert groups == sorted(groups)


@pytest.mark.asyncio
async def test_stale_full_budget_oldest_first_carries_remainder_and_invalidates_updated_at(
    tmp_path, monkeypatch
):
    _canonical(monkeypatch)
    calls = _install_fake_gate(tmp_path, monkeypatch)
    prs = [_pr(n) for n in range(1, 18)]
    runner, _ = _runner(prs)
    root = tmp_path / "state"
    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    seeded = _load(root)
    seeded["generated_at"] = sweep._stamp(NOW - timedelta(hours=25))
    for row in seeded["prs"]:
        if row["number"] <= 15:
            age = 25 + (16 - row["number"])
            row["gate"]["read_at"] = sweep._stamp(NOW - timedelta(hours=age))
            row["report_attempted_at"] = row["gate"]["read_at"]
    sweep._publish(root, seeded, NOW - timedelta(hours=25))

    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    assert calls.read_text().splitlines()[15:] == ["16", "17", *map(str, range(1, 14))]
    second = _load(root)
    by_number = {pr["number"]: pr for pr in second["prs"]}
    assert by_number[14]["report_status"] == by_number[15]["report_status"] == "stale"

    assert await sweep._sweep(root, runner=runner, now=NOW + timedelta(hours=1)) == 0
    assert calls.read_text().splitlines()[-2:] == ["14", "15"]
    prs[4] = _pr(5, head=prs[4]["headRefOid"], updated="2026-11-11T00:00:00Z")
    assert await sweep._sweep(root, runner=runner, now=NOW + timedelta(hours=2)) == 0
    updated = {pr["number"]: pr for pr in _load(root)["prs"]}[5]
    assert updated["gate"]["reported_head_sha"] == updated["head_sha"]
    assert updated["gate"]["reported_updated_at"] == "2026-11-11T00:00:00Z"
    assert calls.read_text().splitlines()[-1] == "5"


@pytest.mark.asyncio
async def test_cache_for_other_repo_is_ignored(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    calls = _install_fake_gate(tmp_path, monkeypatch)
    root = tmp_path / "state"
    seed = {"schema": 1, "generated_at": sweep._stamp(NOW), "repo": "fork/r",
            "open_total": 0, "read": 0, "limit_hit": False, "prs": [], "errors": []}
    sweep._publish(root, seed, NOW)
    runner, _ = _runner([_pr(1)])

    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    assert calls.read_text().splitlines() == ["1"]
    assert _load(root)["repo"] == "o/r"


@pytest.mark.asyncio
async def test_cache_and_publication_failures_keep_previous_pair_and_return_zero(
    tmp_path, monkeypatch, capsys
):
    _canonical(monkeypatch)
    calls = _install_fake_gate(tmp_path, monkeypatch)
    runner, _ = _runner([_pr(1)])
    root = tmp_path / "state"
    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    old_link = (root / "current").readlink()
    (root / "current" / "worklist.json").write_text("broken cache", encoding="utf-8")
    monkeypatch.setattr(sweep, "_switch_current", lambda *_: (_ for _ in ()).throw(OSError("switch failed")))

    assert await sweep._sweep(root, runner=runner, now=NOW + timedelta(hours=1)) == 0
    assert (root / "current").readlink() == old_link
    assert (root / "current" / "worklist.json").read_text() == "broken cache"
    assert calls.read_text().splitlines() == ["1", "1"]
    err = capsys.readouterr().err
    assert "ignoring unreadable cache" in err
    assert "publication failed; prior generation retained" in err


def test_generation_retention_keeps_current_previous_and_prunes_abandoned(tmp_path):
    root = tmp_path / "state"
    data = {"schema": 1, "generated_at": sweep._stamp(NOW), "repo": "o/r",
            "open_total": 0, "read": 0, "limit_hit": False, "prs": [], "errors": []}
    sweep._publish(root, data, NOW)
    first = sweep._current_generation(root)
    abandoned = root / "generations" / "abandoned"
    abandoned.mkdir()
    sweep._publish(root, data, NOW + timedelta(minutes=1))
    second = sweep._current_generation(root)
    assert set(path.name for path in (root / "generations").iterdir()) == {first, second}
    assert abandoned.exists() is False

    sweep._publish(root, data, NOW + timedelta(minutes=2))
    third = sweep._current_generation(root)
    assert set(path.name for path in (root / "generations").iterdir()) == {second, third}
    (root / "current" / "worklist.json").write_text("corrupt", encoding="utf-8")
    sweep._publish(root, data, NOW + timedelta(minutes=3))
    fourth = sweep._current_generation(root)
    assert set(path.name for path in (root / "generations").iterdir()) == {second, fourth}


@pytest.mark.asyncio
async def test_production_timestamps_are_recorded_on_completion(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    gate_calls = _install_fake_gate(tmp_path, monkeypatch)
    run_gate = sweep._run_gate

    async def delayed_gate(number, repo):
        await __import__("asyncio").sleep(1.1)
        return await run_gate(number, repo)

    monkeypatch.setattr(sweep, "_run_gate", delayed_gate)
    runner, _ = _runner([_pr(1), _pr(2)])
    root = tmp_path / "state"
    assert await sweep._sweep(root, runner=runner) == 0
    out = _load(root)
    read_at = sweep._parse_time(out["prs"][0]["gate"]["read_at"])
    generated_at = sweep._parse_time(out["generated_at"])
    assert generated_at > read_at
    assert gate_calls.read_text().splitlines() == ["1", "2"]


@pytest.mark.asyncio
async def test_named_labels_comments_and_parked_warning(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch)
    prs = [
        _pr(1, labels=("needs-rework", "parked")),
        _pr(2, labels=("parked",)),
        _pr(3, labels=("needs-architecture-session",)),
    ]
    comments = {
        1: [
            {"authorAssociation": "OWNER", "body": "## Rework spec\nDo it", "createdAt": "2026-11-12T00:00:00Z"},
            {"authorAssociation": "MEMBER", "body": "## Parked\nWait", "createdAt": "2026-11-11T00:00:00Z"},
            {"authorAssociation": "NONE", "body": "## Rework spec\nIgnore", "createdAt": "2026-11-13T00:00:00Z"},
        ],
    }
    runner, calls = _runner(prs, comments=comments)
    root = tmp_path / "state"

    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    out = _load(root)
    by_number = {pr["number"]: pr for pr in out["prs"]}
    assert by_number[1]["state"] == "rework-specced"
    assert by_number[1]["parked_comment_age"] == "2d 12h"
    assert by_number[2]["state"] == "parked"
    assert "no maintainer ## Parked comment" in by_number[2]["warnings"][0]
    assert by_number[3]["state"] == "architecture"
    comment_calls = [
        argv for argv in calls
        if argv[1] == "api" and any("comments(first:100" in arg for arg in argv)
    ]
    assert len(comment_calls) == 3
    markdown = (root / "worklist.md").read_text()
    assert "parked comment age" in markdown and "no maintainer" in markdown


@pytest.mark.asyncio
async def test_parked_comment_with_aside_is_recognized(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch)
    runner, _ = _runner(
        [_pr(1, labels=("parked",))],
        comments={1: [{
            "authorAssociation": "OWNER",
            "body": "(aside)\n\n## Parked\nWait",
            "createdAt": "2026-11-11T00:00:00Z",
        }]},
    )
    root = tmp_path / "state"

    assert await sweep._sweep(root, runner=runner, now=NOW) == 0

    pr = _load(root)["prs"][0]
    assert pr["state"] == "parked"
    assert pr["parked_comment_age"] == "2d 12h"
    assert not any("no maintainer ## Parked comment" in warning for warning in pr["warnings"])


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("(aside)\n\n## Rework spec\nDo it", "rework-specced"),
        ("## Rework spec: v2\nDo it", "rework-specced"),
        ("## Rework spec draft\nDo it", "rework-unspecced"),
        # #6074: a greeting before the heading is read, the same as the gate reads it.
        ("Thanks for this.\n\n## Rework spec\nDo it", "rework-specced"),
        ("- see below\n\n## Rework spec\nDo it", "rework-unspecced"),
    ],
)
@pytest.mark.asyncio
async def test_rework_comment_classification_uses_gate_parser(
    body, expected, tmp_path, monkeypatch
):
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch)
    runner, _ = _runner(
        [_pr(1, labels=("needs-rework",))],
        comments={1: [{
            "authorAssociation": "OWNER",
            "body": body,
            "createdAt": "2026-11-12T00:00:00Z",
        }]},
    )

    assert await sweep._sweep(tmp_path / "state", runner=runner, now=NOW) == 0

    assert _load(tmp_path / "state")["prs"][0]["state"] == expected


@pytest.mark.asyncio
async def test_unreadable_rework_comment_parser_is_a_per_pr_error(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch)

    def unreadable(*args, **kwargs):
        raise sweep.guard._ReworkUnreadable("fixture parser failure")

    monkeypatch.setattr(sweep.guard, "_rework_heading_comment", unreadable)
    runner, _ = _runner(
        [_pr(1, labels=("needs-rework",))],
        comments={1: [{
            "authorAssociation": "OWNER",
            "body": "## Rework spec\nDo it",
            "createdAt": "2026-11-12T00:00:00Z",
        }]},
    )

    assert await sweep._sweep(tmp_path / "state", runner=runner, now=NOW) == 0

    pr = _load(tmp_path / "state")["prs"][0]
    assert "fixture parser failure" in pr["comment_read_error"]
    assert pr["readiness_status"] == "unknown"


def test_show_prints_cached_age_without_reading_github(tmp_path, monkeypatch, capsys):
    root = tmp_path / "pr_queue"
    data = {
        "schema": 1, "generated_at": sweep._stamp(NOW), "repo": "o/r",
        "open_total": 0, "read": 0, "limit_hit": False, "prs": [], "errors": [],
    }
    sweep._publish(root, data, NOW)
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
    monkeypatch.setattr(
        sweep.repo_pulse_gh, "list_queue_prs",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("--show read GitHub")),
    )

    assert sweep.main(["--show"]) == 0
    shown = capsys.readouterr().out
    assert "Cached worklist age:" in shown
    assert data["generated_at"] in shown


def test_show_without_cache_does_not_create_state_or_read_github(tmp_path, monkeypatch, capsys):
    root = tmp_path / "pr_queue"
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
    monkeypatch.setattr(
        sweep.repo_pulse_gh, "resolve_repo",
        lambda: (_ for _ in ()).throw(AssertionError("--show resolved GitHub repo")),
    )
    monkeypatch.setattr(
        sweep.repo_pulse_gh, "list_queue_prs",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("--show read GitHub")),
    )

    assert sweep.main(["--show"]) == 0
    assert "No cached PR queue worklist." in capsys.readouterr().out
    assert not root.exists()


def test_show_waits_for_writer_and_reads_one_complete_generation(tmp_path, monkeypatch, capsys):
    root = tmp_path / "pr_queue"

    def worklist(repo):
        return {
            "schema": 1, "generated_at": sweep._stamp(NOW), "repo": repo,
            "open_total": 0, "read": 0, "limit_hit": False, "prs": [], "errors": [],
        }

    sweep._publish(root, worklist("generation-one"), NOW)
    first = sweep._current_generation(root)
    sweep._publish(root, worklist("generation-two"), NOW + timedelta(seconds=1))
    second = sweep._current_generation(root)
    assert first and second and first != second
    sweep._switch_current(root, first)

    original_lock = sweep._queue_lock
    attempting = threading.Event()
    finished = threading.Event()
    result = {}

    @contextlib.contextmanager
    def observed_lock(lock_root, *, shared=False):
        attempting.set()
        with original_lock(lock_root, shared=shared):
            yield

    def show():
        try:
            result["status"] = sweep._show(root)
        except BaseException as exc:
            result["error"] = exc
        finally:
            finished.set()

    monkeypatch.setattr(sweep, "_queue_lock", observed_lock)
    with original_lock(root):
        thread = threading.Thread(target=show)
        thread.start()
        assert attempting.wait(2), "--show did not acquire the shared publication lock"
        assert not finished.wait(0.05), "--show did not wait for the writer lock"
        sweep._switch_current(root, second)
        shutil.rmtree(root / "generations" / first)
    assert finished.wait(2)
    thread.join()

    assert "error" not in result, result.get("error")
    assert result.get("status") == 0
    shown = capsys.readouterr().out
    assert "generation-two" in shown
    assert "generation-one" not in shown


@pytest.mark.asyncio
async def test_default_runner_uses_fake_gh_on_path(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "gh"
    payload = _listing([])
    fake.write_text(
        "#!/usr/bin/env python3\nimport sys\n"
        "if sys.argv[1:3] == ['repo', 'view']:\n print('o/r')\n"
        f"else:\n print({payload!r})\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")

    out = await repo_pulse_gh.list_queue_prs()

    assert out["repo"] == "o/r" and out["read"] == 0 and out["open_total"] == 0


def test_conflict_paths_use_real_bare_fetch_and_merge_tree_for_rename_unicode(tmp_path):
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "--initial-branch=main", str(work)], check=True, capture_output=True)

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(work), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("config", "user.email", "queue-test@example.test")
    git("config", "user.name", "Queue Test")
    (work / "conflict-é.txt").write_text("base\n")
    (work / "rename-旧.txt").write_text("base\n")
    git("add", ".")
    git("commit", "-m", "base")
    git("remote", "add", "origin", remote.as_uri())
    git("push", "origin", "main:main")
    git("checkout", "-b", "pr")
    git("mv", "rename-旧.txt", "renamed-名.txt")
    (work / "renamed-名.txt").write_text("pr rename\n")
    (work / "conflict-é.txt").write_text("pr\n")
    git("commit", "-am", "PR changes")
    head = git("rev-parse", "HEAD")
    git("push", "origin", "HEAD:refs/pull/17/head")
    git("checkout", "main")
    (work / "rename-旧.txt").write_text("base changed\n")
    (work / "conflict-é.txt").write_text("base changed\n")
    git("commit", "-am", "base changes")
    git("push", "origin", "main:main")

    paths = __import__("asyncio").run(sweep._conflict_paths(
        tmp_path / "state", remote.as_uri(), "main", {"number": 17, "head_sha": head}
    ))
    raw = subprocess.run(
        ["git", "-C", str(tmp_path / "state" / "scratch.git"), "merge-tree",
         "--write-tree", "--name-only", "-z", "refs/pr_queue/base", head],
        capture_output=True, check=False,
    )
    assert raw.returncode == 1
    assert set(paths) == {"conflict-é.txt", "rename-旧.txt"}, repr(raw.stdout)
    with pytest.raises(ValueError, match="head moved"):
        __import__("asyncio").run(sweep._conflict_paths(
            tmp_path / "state", remote.as_uri(), "main", {"number": 17, "head_sha": "0" * 40}
        ))


def test_kill_mid_publication_keeps_previous_generation_readable(tmp_path):
    root = tmp_path / "pr_queue"
    old = {
        "schema": 1, "generated_at": sweep._stamp(NOW), "repo": "o/r",
        "open_total": 0, "read": 0, "limit_hit": False, "prs": [], "errors": [],
    }
    sweep._publish(root, old, NOW)
    script_dir = ROOT / "scripts"
    code = """import json, os, signal, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import pr_queue_sweep as q
replace = os.replace
def interrupt(src, dst):
    if Path(dst).name == 'current':
        os.kill(os.getpid(), signal.SIGKILL)
    return replace(src, dst)
os.replace = interrupt
q._publish(Path(sys.argv[2]), json.loads(sys.argv[3]), q.datetime.now(q.UTC))
"""
    child = subprocess.run(
        [sys.executable, "-c", code, str(script_dir), str(root), json.dumps({**old, "read": 1})],
        capture_output=True,
        timeout=30,
    )

    assert child.returncode == -9
    assert _load(root) == old
    assert "Read: 0 of 0 open PRs" in (root / "worklist.md").read_text()


def test_replace_link_cleans_temp_symlink_when_replace_fails(tmp_path, monkeypatch):
    link = tmp_path / "current"
    link.symlink_to("old-generation")

    def fail_replace(source, destination):
        raise OSError("replace failed")

    monkeypatch.setattr(sweep.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        sweep._replace_link(link, "new-generation")

    assert os.readlink(link) == "old-generation"
    assert not list(tmp_path.glob(".current.*.tmp"))


def test_timer_is_hourly_persistent_and_uses_project_timeout():
    systemd = ROOT / "scripts" / "systemd"
    timer = (systemd / "genesis-pr-queue-sweep.timer.template").read_text()
    service = (systemd / "genesis-pr-queue-sweep.service.template").read_text()
    assert "OnCalendar=hourly" in timer and "Persistent=true" in timer
    assert "TimeoutStartSec=7200" in service
    assert "scripts/pr_queue_sweep.py" in service


def _section(markdown, title):
    start = markdown.index(f"## {title}\n")
    end = markdown.find("\n## ", start + 1)
    return markdown[start:end if end != -1 else None]


def _fresh_pr(raw, stdout, code=1):
    pr = sweep._api_pr(raw, None)
    report, error = sweep._gate_report(
        pr["head_sha"], pr["updated_at"], sweep._stamp(NOW), (code, stdout, "", None)
    )
    assert error is None
    pr["gate"] = report
    sweep._state(pr, NOW)
    return pr


def _render(prs):
    return sweep._render_markdown({
        "repo": "o/r", "generated_at": sweep._stamp(NOW), "read": len(prs),
        "open_total": len(prs), "limit_hit": False, "prs": prs, "errors": [],
    }, NOW)


def _git_world(tmp_path):
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "--initial-branch=main", str(work)], check=True, capture_output=True)

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(work), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("config", "user.email", "queue-test@example.test")
    git("config", "user.name", "Queue Test")
    git("remote", "add", "origin", remote.as_uri())
    return remote, work, git


def test_failed_attempt_rotates_behind_an_older_successful_read():
    retried = {
        "number": 1,
        "gate": {"read_at": sweep._stamp(NOW - timedelta(hours=30))},
        "report_attempted_at": sweep._stamp(NOW - timedelta(minutes=5)),
    }
    older = {
        "number": 2,
        "gate": {"read_at": sweep._stamp(NOW - timedelta(hours=26))},
        "report_attempted_at": sweep._stamp(NOW - timedelta(hours=26)),
    }

    assert [p["number"] for p in sorted([retried, older], key=sweep._candidate_key)] == [2, 1]


@pytest.mark.asyncio
async def test_always_failing_unread_prs_do_not_starve_an_expired_report(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    failing = set(range(1, sweep.REPORT_BUDGET + 1))
    calls = _install_fake_gate(tmp_path, monkeypatch, fail=failing)
    expired = sweep.REPORT_BUDGET + 1
    prs = [_pr(expired)]
    runner, _ = _runner(prs)
    root = tmp_path / "state"
    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    prs[:0] = [_pr(n) for n in sorted(failing)]

    refreshed = []
    for hours in (25, 26, 27):
        before = len(calls.read_text().splitlines())
        assert await sweep._sweep(root, runner=runner, now=NOW + timedelta(hours=hours)) == 0
        refreshed.append(str(expired) in calls.read_text().splitlines()[before:])

    assert refreshed == [False, True, False]
    by_number = {pr["number"]: pr for pr in _load(root)["prs"]}
    assert by_number[expired]["report_status"] == "fresh"


@pytest.mark.asyncio
async def test_stacked_pr_conflicts_are_read_against_its_own_base(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    remote, work, git = _git_world(tmp_path)
    (work / "x.txt").write_text("base\n")
    git("add", ".")
    git("commit", "-m", "base")
    git("push", "origin", "main:main")
    git("checkout", "-b", "stack")
    (work / "x.txt").write_text("stack\n")
    git("commit", "-am", "stack base")
    git("push", "origin", "stack:stack")
    git("checkout", "-b", "pr", "main")
    (work / "x.txt").write_text("pr\n")
    git("commit", "-am", "PR change")
    head = git("rev-parse", "HEAD")
    git("push", "origin", "HEAD:refs/pull/5/head")
    _install_fake_gate(tmp_path, monkeypatch, pins={5: head})
    runner, _ = _runner(
        [_pr(5, mergeable="CONFLICTING", head=head, base="stack")], repo_url=remote.as_uri()
    )

    assert await sweep._sweep(tmp_path / "state", runner=runner, now=NOW) == 0

    pr = _load(tmp_path / "state")["prs"][0]
    assert pr["error"] is None
    assert pr["conflict_files"] == ["x.txt"]


@pytest.mark.asyncio
async def test_missing_base_records_the_conflict_read_as_unreadable(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch)
    runner, _ = _runner(
        [_pr(6, mergeable="CONFLICTING", base=None)],
        repo_url="file:///missing-pr-queue-test-remote.git",
    )
    root = tmp_path / "state"

    assert await sweep._sweep(root, runner=runner, now=NOW) == 0

    pr = _load(root)["prs"][0]
    assert pr["conflict_files"] == []
    assert "conflict files could not be read: PR base branch is missing" in pr["error"]
    assert "scratch fetch failed" not in pr["error"]
    assert "#6" in _section((root / "worklist.md").read_text(), "Could not read")


@pytest.mark.parametrize(
    ("comments", "expected"),
    [
        ([{"authorAssociation": "OWNER", "body": "## Rework spec\nBuild the split",
           "createdAt": "2026-11-12T00:00:00Z"}], "rework-specced"),
        ([{"authorAssociation": "OWNER", "body": "Still deciding the design",
           "createdAt": "2026-11-12T00:00:00Z"}], "architecture"),
    ],
)
@pytest.mark.asyncio
async def test_architecture_pr_with_a_posted_rework_spec_is_rework_specced(
    comments, expected, tmp_path, monkeypatch
):
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch)
    runner, _ = _runner(
        [_pr(1, labels=("needs-architecture-session",))], comments={1: comments}
    )

    assert await sweep._sweep(tmp_path / "state", runner=runner, now=NOW) == 0

    assert _load(tmp_path / "state")["prs"][0]["state"] == expected


@pytest.mark.asyncio
async def test_undecodable_conflict_filename_publishes_an_escaped_worklist(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch)
    remote, work, git = _git_world(tmp_path)
    bad = work / os.fsdecode(b"bad-\xff.txt")
    under = work / "under_score.txt"
    bad.write_text("base\n")
    under.write_text("base\n")
    git("add", ".")
    git("commit", "-m", "base")
    git("push", "origin", "main:main")
    git("checkout", "-b", "pr")
    bad.write_text("pr\n")
    under.write_text("pr\n")
    git("commit", "-am", "PR change")
    head = git("rev-parse", "HEAD")
    git("push", "origin", "HEAD:refs/pull/8/head")
    git("checkout", "main")
    bad.write_text("main\n")
    under.write_text("main\n")
    git("commit", "-am", "main change")
    git("push", "origin", "main:main")
    runner, _ = _runner([_pr(8, mergeable="CONFLICTING", head=head)], repo_url=remote.as_uri())
    root = tmp_path / "state"

    assert await sweep._sweep(root, runner=runner, now=NOW) == 0

    assert _load(root)["prs"][0]["conflict_files"] == ["bad-\udcff.txt", "under_score.txt"]
    conflicting = _section((root / "worklist.md").read_text(encoding="utf-8"), "Conflicting")
    assert "`bad-\\udcff.txt`, `under_score.txt`" in conflicting
    assert "- `under_score.txt` — 1 PR(s)" in conflicting
    assert "\\_" not in conflicting.split("Conflict-file tally:")[1]


def _row(name, message):
    # The gate prints a failing row as "<name>: BLOCK — <first line of message>".
    return f"{name}: BLOCK — {message.splitlines()[0]}"


def _rework_row(monkeypatch, raised):
    def inner(pr_num, repo, head, ctx):
        ctx["declared"], ctx["reading"] = True, "the sent-back PR list"
        raise raised

    monkeypatch.setattr(sweep.guard, "_check_rework_inner", inner)
    monkeypatch.setattr(sweep.guard, "_rework_deadline_passed", lambda: False)
    state, message = sweep.guard._check_rework("7", repo="o/r", head=SHA)
    assert state == sweep.guard.REWORK_BLOCK
    return _row("rework", message)


def _gate_rows_for(case, monkeypatch):
    # Each row is built by the gate's own code where a helper builds it, so a
    # wording change in the gate fails here instead of silently passing.
    g = sweep.guard
    if case == "review-body scan":
        return _row("review-body", g._scan_unreadable("review-body comments")[1])
    if case == "inline-findings incomplete scan":
        return _row("inline-findings", g._scan_unreadable("inline review comments (incomplete read)")[1])
    if case == "hook tree broken":
        monkeypatch.setattr(g, "_REVIEW_FINDINGS_ERROR", "No module named 'review_findings'")
        return _row("review-body", g._enforced_logins_or_block()[1])
    if case == "codex head unread":
        monkeypatch.setattr(g, "_pr_head_sha", lambda *a, **k: None)
        return _row("codex-at-head", g._check_codex_reviewed_head_core("7", repo="o/r")[1])
    if case == "scheduled head unread":
        monkeypatch.setattr(g, "_scheduled_gate_applies", lambda repo: True)
        monkeypatch.setattr(g, "_pr_head_sha", lambda *a, **k: None)
        return _row("scheduled-claude", g._check_scheduled_claude_reviewed_head("7", None, "o/r"))
    if case == "scheduled scan unread":
        monkeypatch.setattr(g, "_scheduled_gate_applies", lambda repo: True)
        monkeypatch.setattr(g, "_scheduled_review_marker_scan", lambda *a, **k: None)
        return _row("scheduled-claude", g._check_scheduled_claude_reviewed_head("7", SHA, "o/r"))
    if case == "base unread":
        monkeypatch.setattr(g, "_pr_base_ref", lambda *a, **k: None)
        monkeypatch.setattr(g, "_repo_default_branch", lambda *a, **k: "main")
        return _row("base-branch", g._check_base_is_default("7", repo="o/r")[1])
    if case == "budget unread":
        blocked, message = g._check_past_terminal(
            "7", "o/r", SHA, budget={"status": "unreadable", "errors": ["gh timed out"]}
        )
        assert blocked
        return _row("terminal-head", g._sanitize_gate_text(message))
    if case == "rework deadline":
        return _rework_row(monkeypatch, RuntimeError("deadline"))
    if case == "rework raised":
        return _rework_row(monkeypatch, ValueError("bad page"))
    if case == "rework read failed":
        return _row("rework", "could not verify — " + g._rework_unreadable("PR #12's timeline"))
    # No gate helper builds these two; the text is copied from git_push_guard.py
    # (the mergeable row ~19383, the edit-history block ~4198-4203).
    if case == "mergeable unread":
        return "mergeable      : unreadable"
    if case == "edit history cut":
        return (
            "inline-findings: BLOCK — edit history not read before the merge deadline for 2 "
            "reviewer comment(s), so the gate cannot tell whether a finding was edited after "
            "it was posted; retry."
        )
    if case == "edit history unread":
        return (
            "inline-findings: BLOCK — edit history unreadable for 1 reviewer comment(s), so the "
            "gate cannot tell whether a finding was edited after it was posted; retry."
        )
    raise AssertionError(case)


@pytest.mark.parametrize(
    "case",
    [
        "review-body scan", "inline-findings incomplete scan", "hook tree broken",
        "codex head unread", "scheduled head unread", "scheduled scan unread", "base unread",
        "budget unread", "rework deadline", "rework raised", "rework read failed",
        "mergeable unread", "edit history cut", "edit history unread",
    ],
)
def test_every_gate_unreadable_wording_makes_the_report_a_failed_read(case, monkeypatch):
    row = _gate_rows_for(case, monkeypatch)
    stdout = f"{row}\ninline-findings: BLOCK — score 1.0\nverdict        : 2 gate(s) would block\n"

    report, error = sweep._gate_report(SHA, "now", sweep._stamp(NOW), (1, stdout, "", None))

    assert report["unreadable"] == [row]
    assert error.startswith("gate could not complete a check: ")


@pytest.mark.parametrize(
    "row",
    [
        "inline-findings: BLOCK — score 1.0",
        # CI job names are author-controlled; a job can be named after a gate wording.
        "ci             : red (BLOCK could not be read)",
        "ci             : red (BLOCK — the hook tree is broken: lint, BLOCK — the review budget "
        "is unreadable (x))",
        "rework         : BLOCK — could not verify — the body declares 9 replaced PRs; at most 5 "
        "are checked (owner override for more)",
    ],
)
def test_rows_that_are_not_gate_read_failures_are_not_unreadable(row):
    stdout = f"{row}\nverdict        : 1 gate(s) would block\n"

    report, error = sweep._gate_report(SHA, "now", sweep._stamp(NOW), (1, stdout, "", None))

    assert report["unreadable"] == [] and error is None


@pytest.mark.asyncio
async def test_a_cached_unreadable_report_without_the_field_is_rederived(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    calls = _install_fake_gate(tmp_path, monkeypatch, blocked={1})
    runner, _ = _runner([_pr(1)])
    root = tmp_path / "state"
    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    seeded = _load(root)
    record = seeded["prs"][0]
    assert sweep._finding_only(record)
    # A generation written before the field existed: no `unreadable` key anywhere,
    # and the stored rows carry a scan the gate could not read.
    for row in record["gate"]["raw_rows"]:
        if row["name"] == "review-body":
            row["value"] = UNREADABLE_ROW.split(": ", 1)[1]
            row["line"] = UNREADABLE_ROW
    del record["unreadable"], record["gate"]["unreadable"]
    sweep._publish(root, seeded, NOW)

    pr = sweep._api_pr(_pr(1), _load(root)["prs"][0])

    assert pr["unreadable"] == [UNREADABLE_ROW]
    assert not sweep._report_fresh(pr, NOW)
    assert not sweep._finding_only(pr)
    sweep._state(pr, NOW)
    assert pr["report_status"] == "error" and pr["readiness_status"] == "unknown"
    assert "gate could not complete a check" in pr["error"]
    assert "#1" in _section(_render([pr]), "Could not read")
    assert await sweep._sweep(root, runner=runner, now=NOW + timedelta(minutes=5)) == 0
    assert calls.read_text().splitlines() == ["1", "1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "corrupt",
    [
        {"unreadable": [None]},
        {"unreadable": [1]},
        {"gate_unreadable": [None]},
        {"line": 5},
    ],
)
async def test_a_corrupt_cached_unreadable_value_is_rederived_not_fatal(
    tmp_path, monkeypatch, corrupt
):
    # Drafts are never re-targeted, so a bad cached value would be re-read every sweep.
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch, blocked={1})
    runner, _ = _runner([_pr(1)])
    root = tmp_path / "state"
    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    seeded = _load(root)
    record = seeded["prs"][0]
    for row in record["gate"]["raw_rows"]:
        if row["name"] == "review-body":
            row["value"] = UNREADABLE_ROW.split(": ", 1)[1]
            row["line"] = corrupt.get("line", UNREADABLE_ROW)
    if "unreadable" in corrupt:
        record["unreadable"] = corrupt["unreadable"]
    else:
        del record["unreadable"]  # an older generation: only the gate carries a value
    record["gate"]["unreadable"] = corrupt.get("gate_unreadable")
    sweep._publish(root, seeded, NOW)

    pr = sweep._api_pr(_pr(1, draft=True), _load(root)["prs"][0])
    sweep._state(pr, NOW)

    assert all(isinstance(line, str) for line in pr["unreadable"])
    assert pr["unreadable"]
    assert "gate could not complete a check" in pr["error"]
    draft_runner, _ = _runner([_pr(1, draft=True)])
    assert await sweep._sweep(root, runner=draft_runner, now=NOW + timedelta(minutes=5)) == 0
    assert _load(root)["generated_at"] != seeded["generated_at"]


async def _unreadable_sweep(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    calls = _install_fake_gate(tmp_path, monkeypatch, unreadable={1})
    runner, _ = _runner([_pr(1), _pr(2)])
    root = tmp_path / "state"
    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    return root, runner, calls


@pytest.mark.asyncio
async def test_a_report_with_an_unreadable_row_is_not_fresh_and_is_retargeted(
    tmp_path, monkeypatch
):
    root, runner, calls = await _unreadable_sweep(tmp_path, monkeypatch)

    assert await sweep._sweep(root, runner=runner, now=NOW + timedelta(hours=1)) == 0

    assert calls.read_text().splitlines() == ["1", "2", "1"]
    pr = _load(root)["prs"][0]
    assert not sweep._report_fresh(pr, NOW + timedelta(hours=1))
    assert pr["report_attempted_at"] == sweep._stamp(NOW + timedelta(hours=1))
    clean = _load(root)["prs"][1]
    assert sweep._report_fresh(clean, NOW + timedelta(hours=1))
    clean["gate"]["unreadable"] = [UNREADABLE_ROW]
    assert not sweep._report_fresh(clean, NOW + timedelta(hours=1))


@pytest.mark.asyncio
async def test_the_json_record_carries_the_unreadable_read_as_a_failed_read(
    tmp_path, monkeypatch
):
    root, _, _ = await _unreadable_sweep(tmp_path, monkeypatch)

    pr = _load(root)["prs"][0]
    assert pr["unreadable"] == [UNREADABLE_ROW]
    assert pr["gate"] is None and pr["report_attempt"]["unreadable"] == [UNREADABLE_ROW]
    assert pr["report_status"] == "error"
    assert pr["readiness_status"] == "unknown"
    assert pr["readiness_reason"] == "gate could not complete a check; readiness is unknown"
    assert "gate could not complete a check" in pr["error"]
    assert _load(root)["prs"][1]["unreadable"] == []


@pytest.mark.asyncio
async def test_markdown_lists_an_unreadable_read_under_could_not_read(tmp_path, monkeypatch):
    root, _, _ = await _unreadable_sweep(tmp_path, monkeypatch)

    markdown = (root / "worklist.md").read_text(encoding="utf-8")
    pr = _load(root)["prs"][0]

    assert not sweep._finding_only(pr)
    assert "#1" not in _section(markdown, "Blocked only by unanswered findings")
    unreadable = _section(markdown, "Could not read")
    assert "#1" in unreadable and "UNREADABLE" in unreadable
    assert "#2" not in unreadable


def test_future_stamps_neither_stay_fresh_nor_sort_last():
    future = sweep._stamp(NOW + timedelta(days=10))
    corrupt = {
        "number": 1, "head_sha": SHA, "updated_at": "2026-11-10T00:00:00Z",
        "report_attempted_at": future,
        "gate": {"read_at": future, "reported_head_sha": SHA,
                 "reported_updated_at": "2026-11-10T00:00:00Z"},
    }
    expired = {
        "number": 2,
        "gate": {"read_at": sweep._stamp(NOW - timedelta(hours=26))},
        "report_attempted_at": sweep._stamp(NOW - timedelta(hours=26)),
    }

    assert not sweep._report_fresh(corrupt, NOW)
    assert [p["number"] for p in sorted(
        [expired, corrupt], key=lambda p: sweep._candidate_key(p, NOW)
    )] == [1, 2]


@pytest.mark.parametrize(
    ("path", "rendered"),
    [
        ("pr_queue.py", "`pr_queue.py`"),
        ("bad-\udcff.txt", "`bad-\\udcff.txt`"),
        ("a`b.txt", "``a`b.txt``"),
        ("`edge", "`` `edge ``"),
    ],
)
def test_code_spans_carry_no_markdown_escaping_and_a_safe_fence(path, rendered):
    assert sweep._code(path) == rendered


@pytest.mark.parametrize("mergeable", ["CONFLICTING", "UNKNOWN"])
def test_findings_only_section_requires_blocked_readiness(mergeable):
    stdout = (
        "review-body    : BLOCK — unanswered\n"
        "inline-findings: BLOCK — score 1.0\n"
        "verdict        : 2 gate(s) would block\n"
    )
    pr = _fresh_pr(_pr(2, mergeable=mergeable), stdout)
    assert pr["state"] == "blocked" and pr["readiness_status"] == "unknown"
    assert sweep._finding_only(pr)

    assert "#2" not in _section(_render([pr]), "Blocked only by unanswered findings")


# Codex review state at each PR's head (#5271).
HEAD = "b" * 40
ANCHOR = "2026-11-13T10:00:00Z"
CODEX_BOT = {"login": "chatgpt-codex-connector", "__typename": "Bot"}
HUMAN = {"login": "maintainer", "__typename": "User"}


def _summary(status, sha=HEAD, updated="2026-11-13T10:30:00Z", state=None):
    state = state or json.dumps({"code_review": {"commit_sha": sha, "status": status}})
    # Codex edits its summary in place: `lastEditedAt` is the edit's time (the gate's
    # shared classifier reads it, not `updatedAt`); GitHub reports them equal there.
    return {
        "author": CODEX_BOT,
        "createdAt": "2026-11-13T10:01:00Z",
        "updatedAt": updated,
        "lastEditedAt": updated,
        "body": f"<!-- codex-pull-request-review-summary -->\n"
        f"<!-- codex-review-state:v1 {state} -->\nCodex Review Summary",
    }


def _ask(at, eyes=(), author=HUMAN, body="@codex review"):
    return {
        "author": author,
        "body": body,
        "createdAt": at,
        "updatedAt": at,
        "reactions": {"nodes": [{"user": {"login": login}} for login in eyes]},
    }


def _bounce(at, body="You have reached your Codex usage limits for code reviews."):
    return {"author": CODEX_BOT, "body": body, "createdAt": at, "updatedAt": at}


CODEX_CASES = {
    "completed-at-head": (
        [_summary("completed")],
        "codex completed at head 2026-11-13T10:30:00Z (1h 30m)",
    ),
    "running-at-head": (
        [_summary("running")],
        "codex running at head, last update 2026-11-13T10:30:00Z (1h 30m)",
    ),
    "failed-then-request": (
        [_summary("failed"), _ask("2026-11-13T11:00:00Z")],
        "codex requested 2026-11-13T11:00:00Z (1h 0m), no reaction; previous: failed at head",
    ),
    "running-then-bounce": (
        [_summary("running"), _bounce("2026-11-13T11:00:00Z")],
        "codex bounced: usage limits 2026-11-13T11:00:00Z (1h 0m); previous: running at head",
    ),
    "error-bounce": (
        [
            _ask("2026-11-13T10:40:00Z"),
            _bounce("2026-11-13T11:00:00Z", "Codex Review: Something went wrong. Try again."),
        ],
        "codex bounced: error 2026-11-13T11:00:00Z (1h 0m); previous: no state",
    ),
    "mention-answered-as-a-task": (
        [_summary("completed"),
         _ask("2026-11-13T11:00:00Z", body="Status. After the fixes, comment `@codex review`."),
         _bounce("2026-11-13T11:00:12Z",
                 "To use Codex here, [create an environment for this repo](https://example.com).")],
        "codex completed at head 2026-11-13T10:30:00Z (1h 30m); "
        "last mention read as a task, not a review request"),
    "task-reply-keeps-an-earlier-real-request": (
        [_ask("2026-11-13T10:05:00Z"),
         _ask("2026-11-13T10:06:00Z", body="Status: comment `@codex review` after fixes."),
         _bounce("2026-11-13T10:06:12Z", "To use Codex here, [create an environment](x).")],
        "codex requested 2026-11-13T10:05:00Z (1h 55m), no reaction; previous: no state; "
        "last mention read as a task, not a review request"),
    "receipt-after-a-stale-state-line": (
        [_summary("running", sha="c" * 40), _ask("2026-11-13T10:40:00Z", eyes=[
            "chatgpt-codex-connector[bot]"]),
         _bounce("2026-11-13T10:50:00Z", "<!-- codex-review-receipt:v1 -->\n\nCodex Review: "
                 "Didn't find any major issues.\n\n**Reviewed commit:** `bbbbbbbbbb`")],
        "codex completed at head 2026-11-13T10:50:00Z (1h 10m)"),
    "receipt-for-an-older-commit": (
        [_bounce("2026-11-13T10:50:00Z", "<!-- codex-review-receipt:v1 -->\n"
                 "Codex Review: Didn't find any major issues.\n\n"
                 "**Reviewed commit:** `cccccccccc`")],
        "codex: no comment request at head; last: completed at ccccccc"),
    # Only the clean wording says clean (#5028b-2, the gate's classifier): a receipt
    # marker without it is no completed state.
    # The summary is timed by its last body edit, not by `updatedAt`, which other
    # updates to the object can move.
    "summary-timed-by-its-last-edit": (
        [{**_summary("completed"), "updatedAt": "2026-11-13T10:45:00Z"}],
        "codex completed at head 2026-11-13T10:30:00Z (1h 30m)"),
    # #5787: a completed state whose summary carries its own Code Review row is
    # timed by that row's datetime, not by an edit that may belong to another row.
    "state-timed-by-its-own-row": (
        [{**_summary("completed"), "body": _summary("completed")["body"]
          + '\n| 📝 **Code Review** | ✅ **Completed** <relative-time datetime="'
          '2026-11-13T10:20:00Z">x</relative-time> | `bbbbbbb` | PR opened |\n'}],
        "codex completed at head 2026-11-13T10:20:00Z (1h 40m)"),
    "receipt-marker-without-clean-wording": (
        [_bounce("2026-11-13T10:50:00Z", "<!-- codex-review-receipt:v1 -->\n"
                 "**Reviewed commit:** `cccccccccc`")],
        "codex: no comment request at head"),
    "null-state-fields-are-unparsed": (
        [_summary("x", state='{"code_review": {"commit_sha": null, "status": null}}')],
        "codex state unparsed; codex: no comment request at head"),
    "bot-receipt-is-not-a-request": (
        [
            _summary("completed"),
            _ask(
                "2026-11-13T11:00:00Z",
                author=CODEX_BOT,
                body='Started a review for "@codex review"',
            ),
            _ask("2026-11-13T11:05:00Z", author={"login": "coderabbitai", "__typename": "Bot"}),
        ],
        "codex completed at head 2026-11-13T10:30:00Z (1h 30m)",
    ),
    "newest-summary-wins": (
        [_summary("failed"), _summary("completed", updated="2026-11-13T10:45:00Z")],
        "codex completed at head 2026-11-13T10:45:00Z (1h 15m)",
    ),
    "eyes-from-codex": (
        [_ask("2026-11-13T11:00:00Z", eyes=["chatgpt-codex-connector[bot]"])],
        "codex requested 2026-11-13T11:00:00Z (1h 0m), eyes; previous: no state",
    ),
    "eyes-from-someone-else": (
        [_ask("2026-11-13T11:00:00Z", eyes=["maintainer"])],
        "codex requested 2026-11-13T11:00:00Z (1h 0m), no reaction; previous: no state",
    ),
    "request-before-head": ([_ask("2026-11-13T09:00:00Z")], "codex: no comment request at head"),
    "state-for-an-older-sha": (
        [_summary("completed", sha="c" * 40)],
        "codex: no comment request at head; last: completed at ccccccc",
    ),
    "unknown-status-is-rendered": (
        [_summary("queued")],
        "codex state 'queued' at head 2026-11-13T10:30:00Z (1h 30m)",
    ),
    "bounce-before-a-later-request": (
        [_bounce("2026-11-13T10:50:00Z"), _ask("2026-11-13T11:00:00Z")],
        "codex requested 2026-11-13T11:00:00Z (1h 0m), no reaction; previous: no state",
    ),
    "bounce-before-the-head": (
        [_summary("completed"), _bounce("2026-11-13T09:00:00Z")],
        "codex completed at head 2026-11-13T10:30:00Z (1h 30m)",
    ),
    "unparsed-state-line": (
        [_summary("x", state="{not json}")],
        "codex state unparsed; codex: no comment request at head",
    ),
}


@pytest.mark.parametrize("case", sorted(CODEX_CASES))
def test_codex_state_reads_the_newest_event_at_the_head(case):
    comments, text = CODEX_CASES[case]
    assert sweep._codex_state(comments, HEAD, ANCHOR, NOW)["text"] == text


def test_the_head_anchor_is_the_first_check_suite_else_the_commit_time():
    raw = _pr(1)
    raw["commits"]["nodes"][0]["commit"]["checkSuites"] = {
        "nodes": [
            {"createdAt": "2026-11-09T00:05:00Z"},
            {"createdAt": "2026-11-09T00:00:18Z"},
        ]
    }
    # The first suite, less the grace a suite lags the push by.
    assert sweep._api_pr(raw, None)["head_anchor_at"] == "2026-11-08T23:58:18Z"


def test_a_request_posted_before_the_first_check_suite_still_counts():
    """Push 10:00:00, request 10:00:05, first suite 10:00:18: the request is for
    this head (review finding: suite time as a hard bound dropped it)."""
    raw = _pr(1, head=HEAD)
    raw["commits"]["nodes"][0]["commit"]["checkSuites"] = {
        "nodes": [{"createdAt": "2026-11-13T10:00:18Z"}]
    }
    anchor = sweep._api_pr(raw, None)["head_anchor_at"]
    text = sweep._codex_state([_ask("2026-11-13T10:00:05Z")], HEAD, anchor, NOW)["text"]
    assert text.startswith("codex requested 2026-11-13T10:00:05Z"), text
    old = sweep._codex_state([_ask("2026-11-13T09:50:00Z")], HEAD, anchor, NOW)["text"]
    assert old == "codex: no comment request at head"
    assert sweep._api_pr(_pr(1), None)["head_anchor_at"] == "2026-11-09T00:00:00Z"


@pytest.mark.asyncio
async def test_a_failed_codex_read_never_changes_readiness(tmp_path, monkeypatch):
    """An unlabelled MERGEABLE PR whose comment read fails stays ready: the Codex
    field is advisory and never writes errors, warnings or readiness."""
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch)
    runner, _ = _runner([_pr(1)], comment_error={1})
    root = tmp_path / "state"

    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    (pr,) = _load(root)["prs"]
    assert pr["state"] == "ready" and pr["readiness_status"] == "ready"
    assert pr["error"] is None and pr["warnings"] == []
    assert pr["codex"]["text"].startswith("codex state unreadable: ")
    assert "codex state unreadable" in _section(
        (root / "worklist.md").read_text(), "Ready for the maintainer's yes"
    )


@pytest.mark.asyncio
async def test_the_codex_clause_reaches_the_worklist_and_drafts_are_not_read(tmp_path, monkeypatch):
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch)
    head = format(1, "040x")
    state = json.dumps({"code_review": {"commit_sha": head, "status": "completed"}})
    comments = {
        1: [
            {
                "author": CODEX_BOT,
                "createdAt": "2026-11-13T10:00:00Z",
                "updatedAt": "2026-11-13T11:00:00Z",
                "lastEditedAt": "2026-11-13T11:00:00Z",
                "body": f"<!-- codex-review-state:v1 {state} -->",
            }
        ]
    }
    runner, calls = _runner([_pr(1), _pr(2, draft=True)], comments=comments)
    root = tmp_path / "state"

    assert await sweep._sweep(root, runner=runner, now=NOW) == 0
    by_number = {pr["number"]: pr for pr in _load(root)["prs"]}
    assert by_number[1]["codex"]["state_status"] == "completed"
    assert "codex" not in by_number[2]
    clause = sweep._escape("codex completed at head 2026-11-13T11:00:00Z (1h 0m)")
    assert clause in (root / "worklist.md").read_text()
    read = [arg for argv in calls if argv[1] == "api" for arg in argv if arg.startswith("number=")]
    assert read == ["number=1"]


def test_an_unknown_head_time_says_so_rather_than_no_request():
    text = sweep._codex_state([_ask("2026-11-13T11:00:00Z")], HEAD, None, NOW)["text"]
    assert text == "codex: head time unknown, requests not read"


@pytest.mark.asyncio
async def test_a_comment_read_raising_an_empty_message_is_a_per_pr_error(tmp_path, monkeypatch):
    """str(TimeoutError()) is empty; an empty error once read as success and the
    missing comments crashed the whole sweep instead of one row."""
    _canonical(monkeypatch)
    _install_fake_gate(tmp_path, monkeypatch)
    runner, _ = _runner([_pr(1, labels=("parked",)), _pr(2)])

    async def raising(argv):
        if argv[1] == "api" and any("comments(first:100" in arg for arg in argv):
            raise TimeoutError()
        return await runner(argv)

    root = tmp_path / "state"
    assert await sweep._sweep(root, runner=raising, now=NOW) == 0
    by_number = {pr["number"]: pr for pr in _load(root)["prs"]}
    assert "comment read failed: TimeoutError" in by_number[1]["error"]
    assert by_number[2]["codex"]["text"] == "codex state unreadable: TimeoutError"
    assert by_number[2]["state"] == "ready"
