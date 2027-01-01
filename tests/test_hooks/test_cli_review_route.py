"""`# cli-review=<file>`: a CLI reviewer's evidence file stands in for Codex (#5028).

The owner approves one CLI review in conversation; the session writes the report
to the evidence directory under the name the gate computes
(``<repo>__<pr>__<head40>.txt``) and the merge names it. The gate reads that file
once, without following a symlink, checks its fixed shape against the live head
and the PR's commits, binds the merge to the head, and records the reviewer in
the override log and the merge receipt. Every value here is synthetic.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

_HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"
sys.path.insert(0, str(_HOOKS))
_spec = importlib.util.spec_from_file_location("git_push_guard", _HOOKS / "git_push_guard.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
_gm_spec = importlib.util.spec_from_file_location("gh_merge", _HOOKS / "gh_merge.py")
gh_merge = importlib.util.module_from_spec(_gm_spec)
_gm_spec.loader.exec_module(gh_merge)
import shell_parse as sp  # noqa: E402

HEAD = "0123456789abcdef0123456789abcdef01234567"
OTHER = "1111111111111111111111111111111111111111"
BASE12 = "abcdefabcdef"
NAME = f"o_r__5__{HEAD}.txt"
BODY = "## Summary\nDoes a thing.\n\nE2E: none — test\n"
MESSAGES = ["feat: one\n", "fix: two\n"]
EXPECTED = gh_merge.compose_squash_body(BODY, HEAD, MESSAGES)
_DEVIN = "devin-ai-integration[bot]"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    monkeypatch.setenv("GENESIS_OVERRIDE_REVIEW_EVIDENCE_DIR", str(evidence))
    for var in (
        "GITHUB_ACTIONS",
        "_TEST_SQUASH_BODY_FILE",
        "GENESIS_CC_SESSION",
        "GENESIS_BUILDER_KEY",
        "GENESIS_SESSION_SUPERVISED",
    ):
        monkeypatch.delenv(var, raising=False)
    for var in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GENESIS_SESSION_ID", "abcdef12-0000-4000-8000-000000000000")
    monkeypatch.setenv("GENESIS_INSTALL_ID", "1234abcd-0000-4000-8000-000000000000")
    return evidence


def _evidence_dir() -> Path:
    return Path(os.environ["GENESIS_OVERRIDE_REVIEW_EVIDENCE_DIR"])


def _report_text(
    *,
    head: str = HEAD,
    reviewer: str = "Kimi K3",
    scope: str | None = None,
    verdict: str = "VERDICT: MERGE-SAFE",
    extra: str = "",
) -> str:
    scope = scope if scope is not None else f"Scope: full diff {BASE12}..{head[:12]}"
    return (
        f"# Review of the full diff\n\nHead: {head}\nReviewer: {reviewer}\n{scope}\n"
        f"{verdict}\n{extra}\n"
        "Findings: nothing at P1 or P2. Every changed file was read in full, the "
        "callers of each changed function were followed, and the tests were run.\n"
    )


def _write_evidence(text: str | bytes | None = None, *, name: str = NAME) -> Path:
    path = _evidence_dir() / name
    data = _report_text() if text is None else text
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


def _commits() -> str:
    rows = [
        {"sha": OTHER, "parents": 1, "message": MESSAGES[0]},
        {"sha": HEAD, "parents": 1, "message": MESSAGES[1]},
    ]
    return "\n".join(json.dumps(r) for r in rows)


def _codex_at(head: str) -> str:
    return json.dumps({"login": "chatgpt-codex-connector[bot]", "commit_id": head})


def _devin_at(head: str = HEAD) -> str:
    return json.dumps({"login": _DEVIN, "commit_id": head, "state": "COMMENTED", "has_body": True})


def _drive(monkeypatch, command: str, *, reviews: str = "") -> int:
    """Drive main() with Codex absent unless ``reviews`` says otherwise."""
    monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
    monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", reviews)
    monkeypatch.setenv("_TEST_GH_CODEX_COMMENTS", "")
    monkeypatch.setenv("_TEST_GH_BASE_REF", "main")
    monkeypatch.setenv("_TEST_GH_DEFAULT_BRANCH", "main")
    monkeypatch.setenv(
        "_TEST_GH_CI_ROLLUP",
        json.dumps([{"name": "t", "workflowName": "CI", "conclusion": "SUCCESS"}]),
    )
    markers = "\n".join(
        f"<!-- genesis-scheduled-review: head={HEAD} kind={k} -->" for k in ("code-review", "leaks")
    )
    monkeypatch.setenv(
        "_TEST_GH_SCHEDULED_COMMENTS",
        json.dumps({"login": "owner", "author_association": "OWNER", "body": "Done.\nVERDICT: PASS\n" + markers}),
    )
    monkeypatch.setenv(
        "_TEST_GH_PR_FILES", '{"filename": "src/benign.py", "previous_filename": null}'
    )
    monkeypatch.setenv("_TEST_GH_PR_BODY", BODY)
    monkeypatch.setenv("_TEST_GH_PR_COMMITS", _commits())
    monkeypatch.setattr(_mod, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
    monkeypatch.setattr(
        _mod, "_check_pr_review_findings", lambda n, force=False, repo=None: (False, "")
    )
    monkeypatch.setattr(
        _mod,
        "_check_inline_review_findings",
        lambda n, force=False, repo=None, uncounted_out=None, head=None, **_kw: (False, ""),
    )
    monkeypatch.setattr(
        _mod,
        "read_payload",
        lambda: {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
        },
    )
    return _mod.main()


def _body_file() -> str:
    path = gh_merge.body_file_path("o/r", "5", HEAD)
    gh_merge.write_body_file(path, EXPECTED)
    return path


def _merge(trailer: str = f"# cli-review={NAME}", *, match: str | None = HEAD, body: bool = True):
    parts = ["gh pr merge 5 --repo o/r --squash --admin"]
    if match:
        parts.append(f"--match-head-commit {match}")
    if body:
        parts.append(f"--body-file {_body_file()}")
    return " ".join(parts) + "  " + trailer


def _receipt_of(path: str) -> dict[str, str]:
    text = Path(path).read_text()
    assert text.startswith(EXPECTED.rstrip("\n") + "\n")
    lines = text[len(EXPECTED.rstrip("\n")) + 1 :].rstrip("\n").split("\n")
    return dict(line.split(": ", 1) for line in lines)


def _rows_of(path: str) -> dict[str, str]:
    return dict(r.split("=") for r in _receipt_of(path)["Gate-rows"].split())


def _log_rows() -> list[dict]:
    log_dir = Path(os.environ["GENESIS_MERGE_OVERRIDE_DIR"])
    return [
        json.loads(line)
        for f in sorted(log_dir.glob("*.jsonl"))
        for line in f.read_text().splitlines()
        if line.strip()
    ]


# ── the sigil ───────────────────────────────────────────────────────────────

_RE = r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}"


@pytest.mark.parametrize(
    "seg,expected",
    [
        ("gh pr merge 5  # cli-review=o_r__5__x.txt", ("o_r__5__x.txt", False)),
        ("gh pr merge 5  # cli-review=a.txt: approved in chat", (None, True)),
        ("gh pr merge 5  # cli-review=a.txt approved in chat", ("a.txt", False)),
        ("gh pr merge 5  # depth-ack cli-review=a.txt", ("a.txt", False)),
        ("gh pr merge 5  # cli-review=a.txt substitute-review", ("a.txt", False)),
        ("gh pr merge 5  # cli-review", (None, True)),
        ("gh pr merge 5  # cli-review:", (None, True)),
        ("gh pr merge 5  # cli-review=", (None, True)),
        ("gh pr merge 5  # cli-review=dir/a.txt", (None, True)),
        ("gh pr merge 5  # cli-review=../a.txt", (None, True)),
        ("gh pr merge 5  # cli-review=.hidden", (None, True)),
        ("gh pr merge 5  # cli-review='a.txt'", (None, True)),
        ("gh pr merge 5  # see cli-review=a.txt", (None, False)),
        ("gh pr merge 5 --subject '# cli-review=a.txt'", (None, False)),
        ("gh pr merge 5", (None, False)),
    ],
)
def test_the_valued_sigil_parser(seg, expected):
    assert sp.trailing_sigil_value(seg, "cli-review", _RE) == expected


def test_the_sigil_is_declared_so_it_does_not_end_a_run():
    assert "cli-review" in sp._KNOWN_SIGILS
    assert sp.has_trailing_override("gh pr merge 5  # cli-review=a.txt depth-ack", "depth-ack")


def test_the_file_name_is_repo_pr_and_full_head():
    assert _mod._cli_review_file_name("5", HEAD, "o/r") == NAME
    assert _mod._cli_review_file_name("5", HEAD, None) == f"local__5__{HEAD}.txt"


@pytest.mark.parametrize(
    "name,slug",
    [("Kimi K3", "kimi-k3"), ("GLM-5.3 (detached)", "glm-5-3-detached"), ("x" * 64, "x" * 32)],
)
def test_the_reviewer_slug(name, slug):
    assert _mod._cli_review_slug(name) == slug


# ── accepted ────────────────────────────────────────────────────────────────


def test_an_accepted_file_stands_in_and_is_recorded(monkeypatch, capsys):
    """Acceptance: the receipt names the stand-in and the file's hash, the row is
    waived, the log names the reviewer, and the lane rows are untouched."""
    evidence = _write_evidence()
    merge = _merge()
    path = gh_merge.body_file_path("o/r", "5", HEAD)
    rc = _drive(monkeypatch, merge)
    err = capsys.readouterr().err
    assert rc == 0, err
    assert "Kimi K3 reviewed that exact head" in err
    receipt = _receipt_of(path)
    assert receipt["Gate-stand-in"] == f"cli-kimi-k3@{HEAD[:12]}"
    digest = hashlib.sha256(evidence.read_bytes()).hexdigest()[:12]
    assert receipt["Gate-stand-in-evidence"] == f"sha256:{digest}"
    assert receipt["Gate-verdict"] == "OVERRIDDEN"
    assert receipt["Gate-sigils"] == "cli-review=codex-freshness:cli:kimi-k3"
    rows = _rows_of(path)
    assert rows["codex-at-head"] == "waived"
    assert rows["terminal-head"] == "ok" and rows["base-branch"] == "ok"
    (row,) = [r for r in _log_rows() if r["sigil"] == "cli-review"]
    assert row["outcome"] == "allowed"
    assert row["waived"] == "codex-freshness:cli:kimi-k3"
    assert row["head"] == HEAD


def test_an_accepted_file_binds_the_merge_to_the_head(monkeypatch, capsys):
    _write_evidence()
    rc = _drive(monkeypatch, _merge(match=None, body=False))
    err = capsys.readouterr().err
    assert rc == 2, "an unbound merge proceeded on a CLI review"
    assert "cli-kimi-k3-verified" in err


def test_a_merge_bound_to_another_head_is_refused(monkeypatch, capsys):
    _write_evidence()
    rc = _drive(monkeypatch, _merge(match=OTHER, body=False))
    assert rc == 2
    assert "cli-kimi-k3-verified" in capsys.readouterr().err


def test_both_verdict_forms_are_accepted(monkeypatch, capsys):
    _write_evidence(_report_text(verdict="VERDICT: no P1/P2"))
    assert _drive(monkeypatch, _merge()) == 0, capsys.readouterr().err


# ── refused ─────────────────────────────────────────────────────────────────


def _symlink(evidence: Path) -> None:
    real = evidence.parent / "real.txt"
    real.write_text(_report_text())
    os.symlink(real, evidence / NAME)


def _fifo(evidence: Path) -> None:
    os.mkfifo(evidence / NAME)


_BAD_FILES = [
    ("missing", None, "there is no evidence file"),
    ("symlink", _symlink, "is a symbolic link"),
    ("fifo", _fifo, "is not a regular file"),
    ("too-small", "Head: x\n" * 10, "bytes, outside 200 to 65536"),
    ("too-large", _report_text() + "x" * 70000, "bytes, outside 200 to 65536"),
    ("not-utf8", _report_text().encode() + b"\xff\xfe", "is not UTF-8"),
    ("two-heads", _report_text(extra=f"Head: {HEAD}"), "has 2 'Head:' lines"),
    (
        "contrary-verdict",
        _report_text(extra="VERDICT: NOT MERGE-SAFE"),
        "has 2 'VERDICT:' lines",
    ),
    (
        "contrary-verdict-bold",
        _report_text(extra="**VERDICT:** NOT MERGE-SAFE"),
        "mentions a verdict 2 times",
    ),
    (
        "contrary-verdict-bullet",
        _report_text(extra="- VERDICT: NOT MERGE-SAFE"),
        "mentions a verdict 2 times",
    ),
    (
        "contrary-verdict-heading",
        _report_text(extra="## Verdict: NOT MERGE-SAFE"),
        "mentions a verdict 2 times",
    ),
    (
        "contrary-verdict-numbered",
        _report_text(extra="1. VERDICT: NOT MERGE-SAFE"),
        "mentions a verdict 2 times",
    ),
    (
        "contrary-verdict-unicode-bullet",
        _report_text(extra="\u2022 VERDICT: NOT MERGE-SAFE"),
        "mentions a verdict 2 times",
    ),
    (
        "contrary-verdict-final-verdict",
        _report_text(extra="**Final verdict:** NOT MERGE-SAFE"),
        "mentions a verdict 2 times",
    ),
    (
        "contrary-verdict-dash",
        _report_text(extra="VERDICT \u2014 NOT MERGE-SAFE"),
        "mentions a verdict 2 times",
    ),
    (
        "contrary-verdict-named",
        _report_text(extra="Verdict (second reviewer): NOT MERGE-SAFE"),
        "mentions a verdict 2 times",
    ),
    (
        "contrary-verdict-plural",
        _report_text(extra="VERDICTS: NOT MERGE-SAFE"),
        "mentions a verdict 2 times",
    ),
    (
        "contrary-verdict-underscore",
        _report_text(extra="final_verdict: NOT MERGE-SAFE"),
        "mentions a verdict 2 times",
    ),
    (
        "contrary-verdict-fullwidth-letters",
        _report_text(extra="\uff36\uff25\uff32\uff24\uff29\uff23\uff34: NOT MERGE-SAFE"),
        "mentions a verdict 2 times",
    ),
    (
        "contrary-verdict-zero-width",
        _report_text(extra="VER\u200bDICT: NOT MERGE-SAFE"),
        "mentions a verdict 2 times",
    ),
    (
        "contrary-verdict-soft-hyphen",
        _report_text(extra="VER\u00adDICT: NOT MERGE-SAFE"),
        "mentions a verdict 2 times",
    ),
    (
        "contrary-verdict-fullwidth-colon",
        _report_text(extra="VERDICT\uff1a NOT MERGE-SAFE"),
        "mentions a verdict 2 times",
    ),
    ("no-verdict", _report_text(verdict="Verdict was fine"), "has 0 'VERDICT:' lines"),
    ("bad-verdict", _report_text(verdict="VERDICT: probably fine"), "'VERDICT:' line is not"),
    ("head-not-live", _report_text(head=OTHER), "Head is not the PR's head"),
    (
        "scope-head",
        _report_text(scope=f"Scope: full diff {BASE12}..{OTHER[:12]}"),
        "Scope does not end at the head",
    ),
    (
        "scope-base-is-a-pr-commit",
        _report_text(scope=f"Scope: full diff {OTHER[:12]}..{HEAD[:12]}"),
        "is one of the PR's own commits",
    ),
]


@pytest.mark.parametrize("case,content,why", _BAD_FILES, ids=[c[0] for c in _BAD_FILES])
def test_a_bad_evidence_file_blocks_with_the_schema(monkeypatch, capsys, _env, case, content, why):
    if callable(content):
        content(_env)
    elif content is not None:
        _write_evidence(content)
    rc = _drive(monkeypatch, _merge())
    err = capsys.readouterr().err
    assert rc == 2, err
    assert why in err
    assert f"The sigil's value must be the file name {NAME}" in err
    assert "'# cli-review=" not in err  # a remedy never prints the sigil's syntax
    assert "VERDICT: MERGE-SAFE" in err  # the schema is printed
    assert not [r for r in _log_rows() if r.get("waived", "").startswith("codex-freshness:cli")]


def test_a_file_owned_by_someone_else_is_refused(monkeypatch):
    """Against the validator itself: a process-wide uid patch would also trip the
    body-file directory's own owner check before this gate is reached."""
    _write_evidence()
    monkeypatch.setenv("_TEST_GH_PR_COMMITS", _commits())
    assert _mod._cli_review_evidence("5", HEAD, "o/r")[0] is not None  # the control
    uid = os.getuid()
    monkeypatch.setattr(_mod.os, "getuid", lambda: uid + 1)
    evidence, why = _mod._cli_review_evidence("5", HEAD, "o/r")
    assert evidence is None and "is not owned by this user" in why


#: The old parent's tip in a stacked-PR retarget: an ancestor of the head that the
#: new base (main) does not contain, because the parent closed unmerged or was
#: squash-merged.
PARENT_TIP = "2222222222222222222222222222222222222222"


def test_a_review_of_the_old_parent_stops_standing_in_after_a_retarget(monkeypatch):
    """A stacked PR's CLI review is scoped from its parent's tip. Retargeted to main,
    GitHub lists the parent's commits as the PR's own (MEASURED 2026-12-15 on a PR
    retargeted after its parent closed: the parent's head was in its commit list),
    so the same file is refused: it never reviewed the diff against main. Pins that
    the own-commit check is what closes the retarget case for '# cli-review'; #5746
    closes it for Codex and substitute reviews by time instead."""
    _write_evidence(_report_text(scope=f"Scope: full diff {PARENT_TIP[:12]}..{HEAD[:12]}"))
    stacked = [{"sha": OTHER, "parents": 1, "message": MESSAGES[0]},
               {"sha": HEAD, "parents": 1, "message": MESSAGES[1]}]
    monkeypatch.setenv("_TEST_GH_PR_COMMITS", "\n".join(json.dumps(r) for r in stacked))
    evidence, why = _mod._cli_review_evidence("5", HEAD, "o/r")
    assert evidence is not None, why  # the control: on the parent, the file stands in
    retargeted = [{"sha": PARENT_TIP, "parents": 1, "message": "feat: parent\n"}, *stacked]
    monkeypatch.setenv("_TEST_GH_PR_COMMITS", "\n".join(json.dumps(r) for r in retargeted))
    evidence, why = _mod._cli_review_evidence("5", HEAD, "o/r")
    assert evidence is None
    assert f"the Scope base {PARENT_TIP[:12]} is one of the PR's own commits" in why


def test_an_unreadable_commit_list_blocks(monkeypatch, capsys):
    _write_evidence()
    monkeypatch.setattr(_mod, "_pr_commit_list", lambda n, repo=None: (None, "gh error"))
    rc = _drive(monkeypatch, _merge())
    assert rc == 2
    assert "could not check the Scope base: gh error" in capsys.readouterr().err


@pytest.mark.parametrize(
    "trailer,why",
    [
        ("# cli-review=o_r__5__other.txt", "which is not this head's evidence file"),
        ("# cli-review", "the sigil carries no valid file name"),
        ("# cli-review=../x", "the sigil carries no valid file name"),
    ],
)
def test_a_sigil_not_naming_the_computed_file_blocks(monkeypatch, capsys, trailer, why):
    _write_evidence()
    rc = _drive(monkeypatch, _merge(trailer))
    err = capsys.readouterr().err
    assert rc == 2
    assert why in err and f"The sigil's value must be the file name {NAME}" in err
    assert "'# cli-review=" not in err


def test_refused_in_a_dispatched_session(monkeypatch, capsys):
    _write_evidence()
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    rc = _drive(monkeypatch, _merge())
    err = capsys.readouterr().err
    assert rc == 2, "an unattended session merged on a CLI review nobody approved"
    assert "dispatched session" in err and "'# cli-review'" in err


def test_refused_in_a_detached_builder(monkeypatch, capsys):
    """On #5640's owner-only list: a slot builder has no owner either."""
    _write_evidence()
    monkeypatch.setenv("GENESIS_BUILDER_KEY", "k")
    rc = _drive(monkeypatch, _merge())
    err = capsys.readouterr().err
    assert rc == 2 and "'# cli-review'" in err


def test_accepted_in_an_owner_attended_conversation(monkeypatch, capsys):
    """Owner ruling 2026-12-12 (#5640): the owner is present in a channel
    conversation, so the yes the sigil records could have been given there."""
    _write_evidence()
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    monkeypatch.setenv("GENESIS_SESSION_SUPERVISED", "1")
    rc = _drive(monkeypatch, _merge())
    err = capsys.readouterr().err
    assert rc == 0, err


@pytest.mark.parametrize("trailer", ["# cli-review", "# cli-review=../x", f"# cli-review={NAME}"])
def test_any_cli_review_sigil_is_refused_with_no_owner_before_any_read(monkeypatch, capsys, trailer):
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    rc = _drive(monkeypatch, _merge(trailer))
    err = capsys.readouterr().err
    assert rc == 2 and "'# cli-review'" in err and "no owner is present" in err


def test_check_pr_says_only_an_owner_session_can_merge_on_the_file(monkeypatch, capsys):
    _write_evidence()
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    row = _report(monkeypatch, capsys)
    assert row.endswith(" — cli review file present for Kimi K3; only a session the owner is in can merge on it")


def test_cli_review_is_an_owner_only_merge_sigil():
    assert "cli-review" in _mod._OWNER_ONLY_MERGE_SIGILS


def test_with_the_stale_sigil_too_it_says_use_one_route(monkeypatch, capsys):
    _write_evidence()
    rc = _drive(monkeypatch, _merge(f"# stale-review-override cli-review={NAME}"))
    err = capsys.readouterr().err
    assert rc == 2
    assert "'# stale-review-override' and '# cli-review' were both given; use one route" in err


# ── when it is not consulted ────────────────────────────────────────────────


@pytest.mark.parametrize("trailer", [f"# cli-review={NAME}", "# cli-review"])
def test_inert_when_codex_reviewed_the_head(monkeypatch, capsys, trailer):
    path = gh_merge.body_file_path("o/r", "5", HEAD)
    rc = _drive(monkeypatch, _merge(trailer), reviews=_codex_at(HEAD))
    err = capsys.readouterr().err
    assert rc == 0, err
    receipt = _receipt_of(path)
    assert _rows_of(path)["codex-at-head"] == "ok"
    assert "Gate-stand-in" not in receipt and "Gate-stand-in-evidence" not in receipt
    (row,) = [r for r in _log_rows() if r["sigil"] == "cli-review"]
    assert row["waived"] == "codex-freshness"


def test_a_substitute_at_head_is_used_first(monkeypatch, capsys):
    _write_evidence()
    path = gh_merge.body_file_path("o/r", "5", HEAD)
    rc = _drive(monkeypatch, _merge(f"# substitute-review cli-review={NAME}"), reviews=_devin_at())
    assert rc == 0, capsys.readouterr().err
    receipt = _receipt_of(path)
    assert receipt["Gate-stand-in"] == f"{_DEVIN}@{HEAD[:12]}"
    assert "Gate-stand-in-evidence" not in receipt
    by_sigil = {r["sigil"]: r["waived"] for r in _log_rows()}
    assert by_sigil == {
        "substitute-review": "codex-freshness:used",
        "cli-review": "codex-freshness",
    }


def test_with_no_substitute_at_head_the_cli_file_is_tried(monkeypatch, capsys):
    _write_evidence()
    path = gh_merge.body_file_path("o/r", "5", HEAD)
    rc = _drive(
        monkeypatch, _merge(f"# substitute-review cli-review={NAME}"), reviews=_devin_at(OTHER)
    )
    assert rc == 0, capsys.readouterr().err
    assert _receipt_of(path)["Gate-stand-in"] == f"cli-kimi-k3@{HEAD[:12]}"


def test_with_no_substitute_and_a_bad_file_both_failures_are_named(monkeypatch, capsys):
    rc = _drive(
        monkeypatch, _merge(f"# substitute-review cli-review={NAME}"), reviews=_devin_at(OTHER)
    )
    err = capsys.readouterr().err
    assert rc == 2
    assert "found no other reviewer's review at head" in err
    assert "there is no evidence file" in err


# ── --check-pr ──────────────────────────────────────────────────────────────

#: With an owner present the row names the decision in words, never the sigil's syntax.
_NEEDS_APPROVAL = " (merging on it needs the owner's CLI-review approval; closing-session skill)"


def _report(monkeypatch, capsys, repo: str | None = "o/r") -> str:
    monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
    monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
    monkeypatch.setenv("_TEST_GH_CODEX_COMMENTS", "")
    monkeypatch.setenv("_TEST_GH_PR_BODY", BODY)
    monkeypatch.setenv("_TEST_GH_PR_COMMITS", _commits())
    monkeypatch.setenv(
        "_TEST_GH_PR_FILES", '{"filename": "src/benign.py", "previous_filename": null}'
    )
    monkeypatch.setenv("_TEST_SQUASH_BODY_FILE", "off")
    monkeypatch.setattr(_mod, "_check_mergeable", lambda n, repo=None: "MERGEABLE")
    monkeypatch.setattr(_mod, "_pr_ci_status", lambda n, repo=None: ("green", []))
    monkeypatch.setattr(_mod, "_check_base_is_default", lambda n, repo=None: (False, ""))
    monkeypatch.setattr(
        _mod, "_check_pr_review_findings", lambda n, repo=None, force=False: (False, "")
    )
    monkeypatch.setattr(
        _mod,
        "_check_inline_review_findings",
        lambda n, repo=None, force=False, uncounted_out=None, head=None: (False, ""),
    )
    _mod.check_pr_report("5", repo=repo)
    out = capsys.readouterr().out
    return next(ln for ln in out.splitlines() if ln.startswith("codex-at-head"))


def test_check_pr_notes_a_valid_file_for_the_head(monkeypatch, capsys):
    _write_evidence()
    row = _report(monkeypatch, capsys)
    assert row.startswith("codex-at-head  : BLOCK")
    assert row.endswith(" — cli review file present for Kimi K3" + _NEEDS_APPROVAL)


def test_check_pr_says_nothing_without_a_file(monkeypatch, capsys):
    row = _report(monkeypatch, capsys)
    assert row.startswith("codex-at-head  : BLOCK")
    assert "cli review file" not in row


def test_check_pr_names_why_a_present_file_is_unusable(monkeypatch, capsys):
    """Round 1 (#5676, Kimi P3): "could not check" must not read as "no file"."""
    _write_evidence(_report_text(head=OTHER))
    row = _report(monkeypatch, capsys)
    assert row.startswith("codex-at-head  : BLOCK")
    assert row.endswith(" — cli review file not usable: the evidence file's Head is not the PR's head " + HEAD[:12])


def test_check_pr_without_repo_finds_the_file_the_merge_names(monkeypatch, capsys):
    """Round 2 (#5676, Codex): the documented `--check-pr <N>` has no `--repo`; it
    must look up the name the merge arm requires, from the working directory's repo."""
    monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "o/r")
    _write_evidence()
    row = _report(monkeypatch, capsys, repo=None)
    assert row.endswith(" — cli review file present for Kimi K3" + _NEEDS_APPROVAL)


@pytest.mark.parametrize(
    "header",
    ["REVİEWER: Kimi", "ſcope: x", "VERDİCT: NOT MERGE-SAFE", "verdıct: x"],
)
def test_a_unicode_header_alias_is_refused_with_a_reason(header):
    """Round 2 (#5676, Codex): Unicode IGNORECASE matched `REVİEWER:` and `ſcope:`
    while no ASCII key lowered to them, so the canonical lookup raised StopIteration.
    Refused, not ignored: ignored, a second `VERDİCT:` line (casefolds to no
    "verdict") would pass the verdict count (the round-2 premise check)."""
    _write_evidence(_report_text(extra=header))
    evidence, why = _mod._cli_review_evidence("5", HEAD, repo="o/r")
    assert evidence is None
    assert "spelled with non-ASCII letters" in why


@pytest.mark.parametrize(
    "line",
    ["> VERDİCT: NOT MERGE-SAFE", "**VERDİCT: NOT MERGE-SAFE**", "x verdıct: NOT"],
)
def test_a_look_alike_verdict_mid_line_is_counted(line):
    """Round 2 (#5676, the fix's adversarial pass): a dotted or dotless i that does
    not start its line still counts as a second verdict mention."""
    _write_evidence(_report_text(extra=line))
    evidence, why = _mod._cli_review_evidence("5", HEAD, repo="o/r")
    assert evidence is None and "mentions a verdict 2 times" in why


def test_check_pr_says_when_the_repo_cannot_be_resolved(monkeypatch, capsys):
    monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "")
    _write_evidence(name=f"local__5__{HEAD}.txt")
    row = _report(monkeypatch, capsys, repo=None)
    assert row.endswith(" — cli review file not checked: the working directory's repo could not be resolved")


def test_a_plain_header_alias_in_ascii_case_is_still_a_key():
    _write_evidence(_report_text(extra="reviewer: Someone Else"))
    evidence, why = _mod._cli_review_evidence("5", HEAD, repo="o/r")
    assert evidence is None and "has 2 'Reviewer:' lines" in why


def test_a_commit_message_with_a_unicode_line_break_keeps_its_record(monkeypatch):
    """Round 1 (#5676, CodeRabbit): gh leaves U+0085 and U+2028 raw in a message;
    splitting on them broke one record and refused a valid evidence file."""
    rows = [
        {"sha": OTHER, "parents": 1, "message": "first\u0085line\u2028more"},
        {"sha": HEAD, "parents": 1, "message": MESSAGES[1]},
    ]
    monkeypatch.setenv("_TEST_GH_PR_COMMITS", "\n".join(json.dumps(r, ensure_ascii=False) for r in rows))
    got, why = _mod._pr_commit_rows("5", repo="o/r")
    assert why == "" and [r["sha"] for r in got] == [OTHER, HEAD]
