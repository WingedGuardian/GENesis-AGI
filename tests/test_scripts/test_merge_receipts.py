"""The merge-receipt reader (#5027): Gate-* trailers on main, tabulated."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "scripts" / "hooks"))
import merge_receipts  # noqa: E402
from gh_merge import compose_receipt, compose_squash_body, with_receipt  # noqa: E402

HEAD40 = "a" * 40


def _receipt(**fields) -> str:
    base = {
        "Gate-verdict": "PASSED",
        "Gate-rows": "mergeable=ok ci=ok",
        "Gate-sigils": "none",
        "Gate-session": "0123abcd",
        "Gate-install": "89abcdef",
    }
    base.update(fields)
    return compose_receipt({k: v for k, v in base.items() if v != "-"})


def _message(subject: str, receipt: str | None, *, squashed: bool = True) -> str:
    if not squashed:
        return f"{subject}\n\nA body with no trailers.\n"
    body = compose_squash_body("A PR body.", HEAD40, [])
    return f"{subject}\n\n" + (with_receipt(body, receipt) if receipt else body)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    monkeypatch.chdir(root)

    def commit(message: str, when: str | None = None) -> str:
        msg = tmp_path / "msg.txt"
        msg.write_text(message)
        env = None
        if when:
            env = {**os.environ, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when}
        subprocess.run(
            [*git, "commit", "-q", "--allow-empty", "--cleanup=verbatim", "-F", str(msg)],
            check=True,
            env=env,
        )
        return subprocess.run(
            [*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()

    return commit


def _by_pr(merges):
    return {m["pr"]: m for m in merges}


def test_each_merge_lands_in_exactly_one_class(repo):
    repo(_message("feat: plain pass (#1)", _receipt()))
    repo(
        _message(
            "fix: overridden (#2)",
            _receipt(
                **{
                    "Gate-verdict": "OVERRIDDEN",
                    "Gate-sigils": "ci-override=waived",
                    "Gate-rows": "mergeable=ok ci=waived",
                }
            ),
        )
    )
    repo(_message("docs: body file, no receipt (#3)", None))
    repo(_message("chore: no gate record (#4)", None, squashed=False))
    repo(_message("ci: malformed (#5)", "Gate-verdict: MAYBE\nGate-rows: ci=ok"))
    repo(_message("test: verdict missing (#6)", "Gate-rows: ci=ok"))
    merges = merge_receipts.read_log("HEAD", None, None)
    got = {pr: m["cls"] for pr, m in _by_pr(merges).items()}
    assert got == {
        1: merge_receipts.RECEIPT,
        2: merge_receipts.RECEIPT,
        3: merge_receipts.BODY_NO_RECEIPT,
        4: merge_receipts.NO_RECORD,
        5: merge_receipts.MALFORMED,
        6: merge_receipts.MALFORMED,
    }
    assert "Gate-verdict fails its grammar" in _by_pr(merges)[5]["problems"]
    assert "Gate-verdict missing and not named in Gate-incomplete" in _by_pr(merges)[6]["problems"]


def test_a_repeated_key_is_malformed(repo):
    repo(_message("x (#7)", _receipt() + "\nGate-verdict: PASSED"))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert m["cls"] == merge_receipts.MALFORMED and "Gate-verdict repeated" in m["problems"]


def test_the_tables_count_verdicts_sigils_stand_ins_and_rows(repo):
    repo(_message("a (#1)", _receipt()))
    repo(
        _message(
            "b (#2)",
            _receipt(
                **{
                    "Gate-verdict": "OVERRIDDEN",
                    "Gate-rows": "mergeable=ok codex-at-head=waived ci=unverified",
                    "Gate-sigils": "substitute-review=waived,ci-override=unread",
                    "Gate-stand-in": "coderabbitai[bot],devin-ai-integration[bot]@" + "a" * 12,
                }
            ),
        )
    )
    repo(_message("c (#3)", _receipt(**{"Gate-session": "NOT-HEX"})))
    repo(_message("d (#4)", _receipt(**{"Gate-verdict": None, "Gate-rows": None})))
    summary = merge_receipts.tabulate(merge_receipts.read_log("HEAD", None, None))
    assert summary["verdicts"] == {"PASSED": 2, "OVERRIDDEN": 1, "unknown": 1}
    assert summary["sigils"] == {"substitute-review": 1, "ci-override": 1}
    assert summary["stand_ins"] == {"coderabbitai[bot]": 1, "devin-ai-integration[bot]": 1}
    assert summary["rows_waived_or_unverified"] == {"codex-at-head=waived": 1, "ci=unverified": 1}
    assert summary["incomplete"] == {"Gate-session": 1, "Gate-verdict": 1, "Gate-rows": 1}


def test_a_cli_stand_in_with_its_evidence_hash_is_a_clean_receipt(repo):
    """#5028: a `# cli-review=` merge writes `cli-<reviewer>@<head12>` plus
    Gate-stand-in-evidence; the reader takes both through the shared grammar."""
    repo(
        _message(
            "e (#5)",
            _receipt(
                **{
                    "Gate-verdict": "OVERRIDDEN",
                    "Gate-rows": "mergeable=ok codex-at-head=waived",
                    "Gate-sigils": "cli-review=codex-freshness:cli:kimi-k3",
                    "Gate-stand-in": "cli-kimi-k3@" + "a" * 12,
                    "Gate-stand-in-evidence": "sha256:0123456789ab",
                }
            ),
        )
    )
    merges = merge_receipts.read_log("HEAD", None, None)
    (m,) = merges
    assert m["cls"] == merge_receipts.RECEIPT, m["problems"]
    assert m["gate"]["Gate-stand-in-evidence"] == "sha256:0123456789ab"
    summary = merge_receipts.tabulate(merges)
    assert summary["stand_ins"] == {"cli-kimi-k3": 1}
    assert summary["sigils"] == {"cli-review": 1}


def test_the_window_is_the_committer_date_window(repo):
    repo(_message("old (#1)", _receipt()), "2026-11-01T12:00:00+00:00")
    repo(_message("mid (#2)", _receipt()), "2026-11-15T12:00:00+00:00")
    repo(_message("new (#3)", _receipt()), "2026-12-01T12:00:00+00:00")
    iso = merge_receipts._iso
    got = merge_receipts.read_log("HEAD", iso("2026-11-10"), iso("2026-11-20"))
    assert [m["pr"] for m in got] == [2]


def test_an_older_date_does_not_hide_newer_merges_behind_it(repo):
    """git's --since stops the walk at the first older commit (review round 1:
    15 Nov -> 1 Nov -> 20 Nov lost 15 Nov); the reader walks it all."""
    repo(_message("a (#1)", _receipt()), "2026-11-15T12:00:00+00:00")
    repo(_message("skewed (#2)", _receipt()), "2026-11-01T12:00:00+00:00")
    repo(_message("c (#3)", _receipt()), "2026-11-20T12:00:00+00:00")
    got = merge_receipts.read_log("HEAD", merge_receipts._iso("2026-11-10"), None)
    assert sorted(m["pr"] for m in got) == [1, 3]


def test_a_shallow_clone_is_refused_not_read_as_the_whole_window(repo, tmp_path, monkeypatch):
    repo(_message("a (#1)", _receipt()))
    repo(_message("b (#2)", _receipt()))
    shallow = tmp_path / "shallow"
    src = (tmp_path / "repo").as_uri()
    subprocess.run(["git", "clone", "-q", "--depth", "1", src, str(shallow)], check=True)
    monkeypatch.chdir(shallow)
    got = merge_receipts.read_log("HEAD", None, None)
    assert isinstance(got, str) and "shallow" in got
    assert merge_receipts.main(["--ref", "HEAD"]) == 2


def test_a_configured_log_encoding_cannot_break_the_framing(repo, monkeypatch, tmp_path):
    """Review round 1: i18n.logOutputEncoding=UTF-16 put extra NULs in the stream."""
    repo(_message("x (#15)", _receipt()))
    cfg = tmp_path / "gitconfig-enc"
    cfg.write_text("[i18n]\n\tlogOutputEncoding = UTF-16\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert m["cls"] == merge_receipts.RECEIPT, m["problems"]


def test_an_unreadable_ref_is_an_error_not_an_empty_window(repo):
    repo(_message("a (#1)", _receipt()))
    assert isinstance(merge_receipts.read_log("no-such-ref", None, None), str)
    assert merge_receipts.main(["--ref", "no-such-ref"]) == 2


def test_the_text_report_lists_everything_but_plain_passes(repo, capsys):
    repo(_message("a (#1)", _receipt()))
    repo(_message("b (#2)", None))
    assert merge_receipts.main(["--ref", "HEAD"]) == 0
    out = capsys.readouterr().out
    assert "2 first-parent merges" in out
    assert "#2" in out and merge_receipts.BODY_NO_RECEIPT in out
    assert "#1 " not in out


def test_rounds_come_from_the_review_budget_and_unknown_stays_unknown(repo, monkeypatch, capsys):
    repo(_message("a (#1)", _receipt()))
    repo(_message("b (#2)", _receipt()))
    repo(_message("c (#3)", _receipt()))
    import review_budget

    def fake(repo_name, pr):
        assert repo_name == "o/r"
        if pr == "3":
            raise RuntimeError("boom")
        return {"status": "ok", "count": 2} if pr == "1" else {"status": "unknown", "count": None}

    monkeypatch.setattr(review_budget, "evaluate_pr", fake)
    assert merge_receipts.main(["--ref", "HEAD", "--repo", "o/r", "--rounds", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["rounds"] == {"1": 2, "2": "unknown (?)", "3": "unknown (RuntimeError)"}
    assert data["summary"]["rounds"] == {"2": 1, "unknown (?)": 1, "unknown (RuntimeError)": 1}


def test_rounds_need_a_repo():
    with pytest.raises(SystemExit):
        merge_receipts.main(["--rounds"])


def test_a_subject_without_a_pr_number_is_still_read(repo):
    repo(_message("direct commit", _receipt()))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert m["pr"] is None and m["cls"] == merge_receipts.RECEIPT


# ── the reader holds the writer's exact form (review of #5027b) ─────────────


def _plain_merge(subject: str, tail: str) -> str:
    """A merge with no body file whose PR body ends in receipt-shaped lines."""
    return f"{subject}\n\nA PR body.\n\n{tail}\n"


def test_receipt_lines_without_squashed_from_are_never_a_receipt(repo):
    repo(_plain_merge("quoted (#9)", _receipt()))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert m["cls"] == merge_receipts.MALFORMED
    assert "Gate-* without Squashed-From" in m["problems"]


@pytest.mark.parametrize(
    "line, problem",
    [
        ("Gate-verdict:PASSED", "not 'Key: value'"),
        ("gate-verdict: PASSED", "is not the writer's spelling"),
        ("Gate-Verdict: PASSED", "is not the writer's spelling"),
        ("Gate-verdict : PASSED", "not 'Key: value'"),
    ],
)
def test_forms_git_would_normalise_are_malformed(repo, line, problem):
    receipt = _receipt().replace("Gate-verdict: PASSED", line)
    repo(_message("x (#10)", receipt))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert m["cls"] == merge_receipts.MALFORMED
    assert any(problem in p for p in m["problems"]), m["problems"]


def test_a_folded_continuation_line_is_malformed(repo):
    receipt = _receipt().replace("Gate-rows: mergeable=ok ci=ok", "Gate-rows: mergeable=ok\n ci=ok")
    repo(_message("x (#11)", receipt))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert m["cls"] == merge_receipts.MALFORMED


def test_a_verdict_the_rows_contradict_is_malformed(repo):
    repo(_message("x (#12)", _receipt(**{"Gate-rows": "mergeable=ok ci=waived"})))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert "PASSED with a waived or unverified row" in m["problems"]


def test_a_stand_in_for_another_head_is_malformed(repo):
    receipt = _receipt(
        **{"Gate-verdict": "OVERRIDDEN", "Gate-stand-in": "coderabbitai[bot]@" + "c" * 12}
    )
    repo(_message("x (#13)", receipt))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert "Gate-stand-in names another head" in m["problems"]


def test_trailer_config_and_signatures_cannot_change_the_reading(repo, monkeypatch, tmp_path):
    """A user config that changes git's trailer separators or shows signatures
    left the old reader with every receipt gone, or garbage shas."""
    repo(_message("x (#14)", _receipt()))
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[trailer]\n\tseparators = =\n[log]\n\tshowSignature = true\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert m["cls"] == merge_receipts.RECEIPT and len(m["sha"]) == 40


@pytest.mark.parametrize("bad", ["2026-13-45", "yesterdayy", "next week", "20261204", "2026-W49-5"])
def test_a_date_that_is_not_iso_is_an_error_not_an_empty_window(repo, bad, capsys):
    repo(_message("a (#1)", _receipt()))
    assert merge_receipts.main(["--ref", "HEAD", "--since", bad]) == 2
    assert "not an ISO date" in capsys.readouterr().err


def test_the_header_names_the_ref_s_commit_and_window(repo, capsys):
    sha = repo(_message("a (#1)", _receipt()))
    assert merge_receipts.main(["--ref", "HEAD", "--since", "2020-01-01"]) == 0
    assert f"HEAD at {sha[:12]}, window 2020-01-01T00:00:00+00:00 .. now" in capsys.readouterr().out


def test_a_subject_only_commit_has_no_record(repo):
    repo("chore: one line only\n")
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert m["cls"] == merge_receipts.NO_RECORD


def test_signature_output_is_switched_off_on_the_command_line(monkeypatch):
    """GitHub signs squash commits; with log.showSignature on, gpg lines land in
    the output stream. Unsigned test commits cannot show that, so pin the argv."""
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(merge_receipts.subprocess, "run", fake_run)
    assert merge_receipts.read_log("HEAD", None, None) == []
    argv = seen["argv"]
    assert argv[:5] == ["git", "-c", "log.showSignature=false", "log", "--no-show-signature"]
    assert "--encoding=UTF-8" in argv
    assert not any(a.startswith(("--since", "--until")) for a in argv)


def test_a_bare_date_is_midnight_utc_not_the_current_clock(repo):
    """git read a bare date at the current clock time and dropped that day's
    earlier merges (measured: 5 of 25); the reader takes midnight UTC."""
    repo(_message("early (#1)", _receipt()), "2026-12-04T01:00:00+00:00")
    repo(_message("next (#2)", _receipt()), "2026-12-05T01:00:00+00:00")
    rc_since = merge_receipts._iso("2026-12-04")
    rc_until = merge_receipts._iso("2026-12-05")
    got = merge_receipts.read_log("HEAD", rc_since, rc_until)
    assert [m["pr"] for m in got] == [1]


@pytest.mark.parametrize(
    "mutate, problem",
    [
        (
            lambda m: m.replace("Squashed-From: " + HEAD40, "Squashed-From: not-a-sha"),
            "not a full sha",
        ),
        (
            lambda m: m.replace(
                "Squashed-From: " + HEAD40,
                "Squashed-From: " + HEAD40 + "\nSquashed-From: " + HEAD40,
            ),
            "Squashed-From repeated",
        ),
        (
            lambda m: m.replace(
                "Gate-verdict:", "Co-authored-by: x <x@example.invalid>\nGate-verdict:"
            ),
            "keys the writer never puts there",
        ),
        (
            lambda m: m.replace("Squashed-From: " + HEAD40 + "\n", "").replace(
                "Gate-sigils: none", "Gate-sigils: none\nSquashed-From: " + HEAD40
            ),
            "not the paragraph's first line",
        ),
    ],
)
def test_the_receipt_paragraph_holds_only_what_the_writer_puts_there(repo, mutate, problem):
    repo(mutate(_message("x (#20)", _receipt())))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert m["cls"] == merge_receipts.MALFORMED
    assert any(problem in p for p in m["problems"]), m["problems"]


@pytest.mark.parametrize(
    "fields, problem",
    [
        ({"Gate-verdict": "PASSED-UNVERIFIED"}, "PASSED-UNVERIFIED does not match its rows"),
        ({"Gate-verdict": None}, "verdict and rows not both known"),
        ({"Gate-verdict": "OVERRIDDEN"}, "OVERRIDDEN with no waived or unverified row"),
        ({"Gate-rows": "mergeable=ok ci=ok ci=ok"}, "Gate-rows names a row twice"),
        (
            {"Gate-verdict": "OVERRIDDEN", "Gate-rows": "mergeable=ok ci=unverified"},
            "OVERRIDDEN with no sigil",
        ),
        (
            {
                "Gate-verdict": "OVERRIDDEN",
                "Gate-rows": "ci=waived",
                "Gate-sigils": "ci-override=waived,ci-override=waived",
            },
            "Gate-sigils names a sigil twice",
        ),
    ],
)
def test_combinations_the_writer_cannot_produce_are_malformed(repo, fields, problem):
    repo(_message("x (#21)", _receipt(**fields)))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert any(problem in p for p in m["problems"]), m["problems"]


def test_an_override_whose_only_support_is_a_sigil_skipped_row_is_a_receipt(repo):
    """_receipt_skip records the skipped row as unverified, and the verdict is
    OVERRIDDEN: the control for the rule that OVERRIDDEN needs such a row."""
    fields = {
        "Gate-verdict": "OVERRIDDEN",
        "Gate-rows": "mergeable=ok review-body=unverified",
        "Gate-sigils": "review-override=review-body+inline-findings",
    }
    repo(_message("x (#24)", _receipt(**fields)))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert m["cls"] == merge_receipts.RECEIPT and m["verdict"] == "OVERRIDDEN", m["problems"]


def test_an_unknown_name_in_gate_incomplete_is_malformed(repo):
    repo(_message("x (#22)", _receipt() + "\nGate-incomplete: Bogus"))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert any("unknown fields: Bogus" in p for p in m["problems"]), m["problems"]


def test_prose_that_starts_with_gate_is_not_gate_shaped(repo):
    repo("docs: x (#23)\n\nGate-surface change, reviewed in the gate-fix lane.\n")
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert m["cls"] == merge_receipts.NO_RECORD


def test_until_is_exclusive_so_tiled_days_count_a_midnight_merge_once(repo):
    repo(_message("midnight (#30)", _receipt()), "2026-12-05T00:00:00+00:00")
    iso = merge_receipts._iso
    day4 = merge_receipts.read_log("HEAD", iso("2026-12-04"), iso("2026-12-05"))
    day5 = merge_receipts.read_log("HEAD", iso("2026-12-05"), iso("2026-12-06"))
    assert [m["pr"] for m in day4] == [] and [m["pr"] for m in day5] == [30]


@pytest.mark.parametrize("bad", ["2100-01-01", "1969-12-31", "2026-12-04T00:00:00.5Z"])
def test_values_git_misreads_are_refused(bad):
    with pytest.raises(ValueError):
        merge_receipts._iso(bad)


def test_a_stand_in_on_a_passing_verdict_is_malformed(repo):
    repo(_message("x (#31)", _receipt(**{"Gate-stand-in": "coderabbitai[bot]@" + "a" * 12})))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert "a stand-in on a passing verdict" in m["problems"]


def test_a_field_named_twice_in_gate_incomplete_is_malformed(repo):
    repo(_message("x (#32)", _receipt(**{"Gate-session": None}) + ",Gate-session"))
    (m,) = merge_receipts.read_log("HEAD", None, None)
    assert "Gate-incomplete names a field twice" in m["problems"]
