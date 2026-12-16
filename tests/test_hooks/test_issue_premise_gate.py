"""The issue premise check: a foreground `gh issue create` carries the answers the server gate reads.

What the design promises, and so what is tested:

* it BLOCKS (exit 2, stderr) only a foreground create whose body it can read in full
  and whose target is the configured public repo, when
  ``premise_gate.owed_answers`` (the server gate's own rule) says answers are owed;
* every shape it cannot read passes in silence: a heredoc it did not excise, a
  substitution or any ``$``/backtick in a ``--body``, an earlier ``cd`` (for an
  implicit target or a relative body file), a body file behind any earlier step off
  the closed allow-list or in a command with a ``>`` or ``tee``, an unknown flag, another repo, an unreadable file, a
  create with no title, a boolean flag gh would refuse;
* a dispatched session (``GENESIS_CC_SESSION=1``) is never blocked;
* it agrees with ``premise_gate.decide`` on an ``opened`` event, cell for cell;
* a command with no issue create never pays for the parser import.

Repos, paths and bodies are synthetic. No test touches GitHub: the hook makes no
network call, and the implicit target is read from a temporary git repository.
"""

from __future__ import annotations

import ast
import io
import itertools
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.conftest import private_module

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
_HOOKS = _SCRIPTS / "hooks"
_HOOK = _HOOKS / "issue_premise_gate.py"
sys.path.insert(0, str(_HOOKS))

import shell_parse as sp  # noqa: E402

hook = private_module("issue_premise_gate_under_test", _HOOK)
gate = private_module("premise_gate_for_issue_hook", _SCRIPTS / "premise_gate.py")

CANON = "acme/widget"
#: FORM_EPOCH overrides (``_TEST_PREMISE_FORM_EPOCH``): every new issue is
#: created before _BEFORE and after _AFTER, whatever today's date is.
_BEFORE = "2999-01-01T00:00:00Z"
_AFTER = "2026-01-01T00:00:00Z"

SIX = """## Summary
The thing in `scripts/x.py` compares against the wrong base, so a guard reports a migration merged after checkout as deleted and blocks an unrelated PR. Fixing it means comparing against the merge base, so only a real deletion is reported.

## What happens
The guard reports a migration merged after checkout as deleted, on main at abc123.

## Expected
Only a real deletion is reported, as docs/x.md:40 states.

## Evidence
Seen in operation: a CI run on main at abc123
Cause: confirmed: the guard diffs against HEAD, not the merge base (scripts/x.py)

## Premise checks
1. n/a — no outside behaviour.
2. Searched scripts/ for x; nothing.
3. Scope reuses the shared reader.
4. Caller: the CI job, tracked by #42.
5. No numbers.
6. About 100 counted lines, one PR.
"""

PARTIAL = """## Summary
The thing in `scripts/x.py` compares against the wrong base, so a guard reports a migration merged after checkout as deleted and blocks an unrelated PR. Fixing it means comparing against the merge base, so only a real deletion is reported.

## What happens
The guard reports a migration merged after checkout as deleted, on main at abc123.

## Expected
Only a real deletion is reported, as docs/x.md:40 states.

## Evidence
Seen in operation: a CI run on main at abc123
Cause: confirmed: the guard diffs against HEAD, not the merge base (scripts/x.py)

## Premise checks
1. n/a — no outside behaviour.
2.
3. Scope reuses the shared reader.
4. Caller: the CI job, tracked by #42.
5. No numbers.
6. <counted lines, and the split>
"""

VERIFIED = """## Problem
It breaks: running the guard on a fresh main crashes with a traceback instead of a verdict, so every PR that touches a migration fails CI. It should report the migration and exit cleanly; the crash and its command are under Verification.

## What happens
The guard reports a migration merged after checkout as deleted, on main at abc123.

## Expected
Only a real deletion is reported, as docs/x.md:40 states.

## Evidence
Seen in operation: a CI run on main at abc123
Cause: confirmed: the guard diffs against HEAD, not the merge base (scripts/x.py)

## Verification
1. Reproduced on a fresh main.
2. The command and its output are below.
3. Ruled out local config and a stale tree.
4. Searched: no existing issue, no fix on main.
5. Expected a pass, got a crash.
"""

MISSING = "Just a short note about the thing."
#: The nine-item form: its Problem block complete, and the same block with
#: answer 5 lacking its ``Wrong fix:`` label, so the parity check covers both forms.
NEW_PROBLEM = """## Summary
The thing in `scripts/x.py` compares against the wrong base, so a guard reports a migration merged after checkout as deleted and blocks an unrelated PR. Fixing it means comparing against the merge base, so only a real deletion is reported.

## What happens
The guard reports a migration merged after checkout as deleted, on main at abc123.

## Expected
Only a real deletion is reported, as docs/x.md:40 states.

## Evidence
Seen in operation: a CI run on main at abc123
Cause: confirmed: the guard diffs against HEAD, not the merge base (scripts/x.py)

## Premise checks
1. Observed: the guard fails on main at abc123; not a stale tree.
2. Intended: it passes. Stated: docs/x.md:40
3. Cost: every PR, counted from CI runs.
4. Searched: issues and main; nothing.
5. Acceptance: a merged migration passes. Wrong fix: pinning the base to HEAD.
"""
NEW_PARTIAL = NEW_PROBLEM.replace(" Wrong fix: pinning the base to HEAD.", "")


def _bug_form_body() -> str:
    """A bug-form body as a session would file it: the form's headings, then the
    Evidence section every agent filing carries (a defect, so with its Cause)."""
    headings = gate._bug_form_headings()
    filler = "some text that a reporter wrote about what they saw " * 2
    return (
        "\n\n".join(f"{h}\n\n{filler}" for h in headings)
        + "\n\n### Evidence\n\nSeen in operation: a real session on main\n"
        "Cause: suspected, 60%: falsified if a fresh main does not reproduce it\n"
    )


# -- harness -----------------------------------------------------------------


@pytest.fixture(autouse=True)
def _post_epoch(monkeypatch):
    """The hook stamps a new issue with the wall clock, so these tests pin the
    epoch rather than depend on today's date. They run on the post-epoch side,
    the path every create takes from FORM_EPOCH on; the few about the `bug`
    label's Verification section pass ``_BEFORE`` (see ``_UNTIL_THE_EPOCH``)."""
    monkeypatch.setenv("_TEST_PREMISE_FORM_EPOCH", _AFTER)


#: For a test of the pre-epoch rule, which the hook takes until FORM_EPOCH.
_UNTIL_THE_EPOCH = {"_TEST_PREMISE_FORM_EPOCH": _BEFORE}


def _environ(monkeypatch, *, dispatched=False, extra=None):
    for name in ("GENESIS_CC_SESSION", "GH_REPO", "GH_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("_TEST_CANONICAL_PUBLIC_REPO", CANON)
    if dispatched:
        monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    for k, v in (extra or {}).items():
        monkeypatch.setenv(k, v)


def _call(monkeypatch, capsys, command, *, cwd=None, dispatched=False, extra=None):
    """Run the hook in-process on one Bash payload. Returns (exit, stdout, stderr)."""
    _environ(monkeypatch, dispatched=dispatched, extra=extra)
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    if cwd is not None:
        payload["cwd"] = str(cwd)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    code = hook.main()
    out = capsys.readouterr()
    return code, out.out, out.err


def _sub_env(extra=None, *, dispatched=False):
    env = {
        k: v for k, v in os.environ.items() if k not in ("GENESIS_CC_SESSION", "GH_REPO", "GH_HOST")
    }
    env["_TEST_CANONICAL_PUBLIC_REPO"] = CANON
    env["_TEST_PREMISE_FORM_EPOCH"] = _AFTER
    if dispatched:
        env["GENESIS_CC_SESSION"] = "1"
    env.update(extra or {})
    return env


def _subprocess(script: Path, command: str, *, cwd=None, env=None, args=()):
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return subprocess.run(
        [sys.executable, *args, str(script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env if env is not None else _sub_env(),
        timeout=120,
    )


def _file(tmp_path: Path, body: str, name: str = "issue.md") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


def _repo(tmp_path: Path, url: str, name: str = "repo") -> Path:
    path = tmp_path / name
    path.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "init", "-q", str(path)], check=True, env=env)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", url], check=True, env=env)
    return path


#: One valid label per required axis (config/issue_labels.yaml), so a test about the
#: premise answers is never blocked by the label rule; label tests pass ``labels=``.
FULL_LABELS = ("kind:gap", "area:memory", "source:session", "priority:normal")


def _create(
    *rest: str, repo: str | None = CANON, sub: str = "create", labels=FULL_LABELS
) -> str:
    """A `gh issue create` command line; ``repo`` adds `-R <repo>` after the group,
    ``labels`` one `-l` per label (a complete set unless the test says otherwise)."""
    words = ["gh", "issue", sub, "-t", "A title"]
    if repo:
        words += ["-R", repo]
    for name in labels:
        words += ["-l", name]
    return " ".join([shlex.join(words), *rest])


def _b(body: str) -> str:
    return "-b " + shlex.quote(body)


# -- premise_gate.owed_answers: the server's own rule --------------------------

NOW = "2026-11-02T12:00:00Z"
PRE_EPOCH = "2026-10-01T00:00:00Z"


def test_owed_answers_names_the_section_and_the_missing_numbers():
    assert gate.owed_answers({"body": MISSING, "labels": [], "created_at": NOW}) == (
        "premise",
        [1, 2, 3, 4, 5],
    )
    assert gate.owed_answers({"body": NEW_PARTIAL, "labels": [], "created_at": NOW}) == (
        "premise",
        [5],
    )
    # A six-question section, even complete, owes the Problem block after the epoch.
    assert gate.owed_answers({"body": SIX, "labels": [], "created_at": NOW}) == (
        "premise",
        [1, 2, 3, 4, 5],
    )
    assert gate.owed_answers({"body": NEW_PROBLEM, "labels": [], "created_at": NOW}) == ("", [])


def test_owed_answers_switches_to_verification_for_a_bug(monkeypatch):
    """Until the epoch (an issue created before it keeps this rule): a `bug` issue
    owes Verification. After it, the Problem block like any other issue."""
    assert gate.owed_answers({"body": VERIFIED, "labels": ["bug"], "created_at": NOW}) == (
        "premise",
        [1, 2, 3, 4, 5],
    )
    assert gate.owed_answers({"body": NEW_PROBLEM, "labels": ["bug"], "created_at": NOW}) == ("", [])
    monkeypatch.setenv("_TEST_PREMISE_FORM_EPOCH", _BEFORE)
    assert gate.owed_answers({"body": NEW_PROBLEM, "labels": ["bug"], "created_at": NOW}) == (
        "verification",
        [1, 2, 3, 4, 5],
    )
    assert gate.owed_answers({"body": VERIFIED, "labels": ["bug"], "created_at": NOW}) == ("", [])


def test_owed_answers_honours_both_exemptions():
    assert gate.owed_answers({"body": MISSING, "labels": [], "created_at": PRE_EPOCH}) == ("", [])
    assert gate.owed_answers({"body": _bug_form_body(), "labels": ["bug"], "created_at": NOW}) == (
        "",
        [],
    )


@pytest.mark.parametrize(
    ("body", "labels", "created", "section"),
    list(
        itertools.product(
            [MISSING, PARTIAL, SIX, VERIFIED, NEW_PROBLEM, NEW_PARTIAL, "bugform"],
            [[], ["bug"], [{"name": "bug"}, {"name": "x"}]],
            [PRE_EPOCH, NOW],
            [None],
        )
    ),
)
def test_owed_answers_agrees_with_the_server_gate_on_an_opened_event(
    body, labels, created, section
):
    """Parity: owed iff ``decide`` on an ``opened`` event adds ``premises-missing``.

    The hook decides through the server's own function, so this is the cell-by-cell
    check that the new wrapper did not drift from ``decide``.
    """
    text = _bug_form_body() if body == "bugform" else body
    issue = {"number": 1, "body": text, "labels": labels, "created_at": created}
    plan = gate.decide({"action": "opened", "issue": issue})
    owed = gate.owed_answers(issue)
    assert bool(owed[1]) == ("premises-missing" in plan.add), (owed, plan)
    assert bool(owed[0]) == bool(owed[1])


def test_owed_message_names_the_numbers_the_format_and_the_placeholder():
    body = NEW_PARTIAL.replace("4. Searched: issues and main; nothing.", "4. Searched: <existing issues, main and prior rulings: what was searched, what was found>")
    msg = gate.owed_message({"body": body, "labels": [], "created_at": NOW})
    assert "answer 5 (Acceptance) has no `Wrong fix:` answer" in msg
    assert "answer 4 (Searched) is only a `<placeholder>`" in msg
    assert "answer 1 " not in msg and "answer 3 " not in msg
    assert "## Premise checks" in msg and "n/a — <reason>" in msg and "1. Observed: <" in msg
    msg = gate.owed_message({"body": MISSING, "labels": ["bug"], "created_at": NOW})
    assert "no `## Premise checks` section" in msg and "not Verification" in msg
    assert gate.owed_message({"body": NEW_PROBLEM, "labels": [], "created_at": NOW}) == ""


def test_owed_answers_adds_no_module_import_to_the_action_script():
    """The Action sparse-checks out a fixed file list; a new import must join it
    (``test_each_job_checks_out_every_file_the_script_needs`` checks the list)."""
    tree = ast.parse((_SCRIPTS / "premise_gate.py").read_text(encoding="utf-8"))
    modules = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            modules |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            modules.add(node.module)
    assert modules == {
        "__future__",
        "contextlib",
        "json",
        "os",
        "re",
        "subprocess",
        "sys",
        "tempfile",
        "collections.abc",
        "dataclasses",
        "pathlib",
        "plan_doc",
        "plan_premise_gate",
        "issue_labels",
    }


# -- shell_parse additions -----------------------------------------------------


def test_issue_new_is_an_alias_of_the_create_row():
    assert sp._GH_FLAG_TABLE[("issue", "new")] == sp._GH_FLAG_TABLE[("issue", "create")]
    assert frozenset({"create", "new"}) == sp.GH_ISSUE_CREATE_SUBCOMMANDS


def test_gh_option_values_reads_every_spelling_in_order():
    argv = [
        "gh",
        "-R",
        "o/one",
        "issue",
        "create",
        "--repo=o/two",
        "-l",
        "a,b",
        "--label",
        "bug",
        "-b",
        "--help",
        "-Ro/three",
        "--web=true",
        "-F",
        "f.md",
    ]
    got = sp.gh_option_values(
        argv, frozenset({"-R", "--repo", "-l", "--label", "-b", "--web", "-F"})
    )
    assert got == [
        ("-R", "o/one"),
        ("--repo", "o/two"),
        ("-l", "a,b"),
        ("--label", "bug"),
        ("-b", "--help"),
        ("-R", "o/three"),
        ("--web", "true"),
        ("-F", "f.md"),
    ]


def test_gh_option_values_reports_a_boolean_without_a_value():
    got = sp.gh_option_values(["gh", "issue", "create", "--web", "-t", "x"], frozenset({"--web"}))
    assert got == [("--web", None)]


def test_the_dup_advisory_reads_the_shared_constants():
    adv = private_module("issue_dup_advisory_for_premise_test", _HOOKS / "issue_dup_advisory.py")
    assert adv._CREATE_SUBCOMMANDS is sp.GH_ISSUE_CREATE_SUBCOMMANDS
    assert adv._WEB_FLAGS is sp.GH_WEB_FLAGS


# -- the block: what it judges --------------------------------------------------


def test_1_a_literal_body_with_no_section_blocks(monkeypatch, capsys):
    code, out, err = _call(monkeypatch, capsys, _create(_b(MISSING)))
    assert code == 2 and not out
    assert "BLOCKED (issue premise check)" in err
    assert "no `## Premise checks` section" in err
    for n, (label, _) in enumerate(gate._plan_gate.FORM, start=1):
        assert f"  {n}. {label}: <" in err
    assert "python3 scripts/premise_gate.py check" in err


def test_2_a_partial_body_names_exactly_the_missing_answers(monkeypatch, capsys, tmp_path):
    partial = NEW_PARTIAL.replace("3. Cost: every PR, counted from CI runs.", "3. Cost: <who or what is affected, how often, how that was measured>")
    code, _, err = _call(monkeypatch, capsys, _create("-F", str(_file(tmp_path, partial))))
    assert code == 2
    assert "answer 5 (Acceptance) has no `Wrong fix:` answer" in err
    assert "answer 3 (" in err and "is only a `<placeholder>`" in err
    for n in (1, 2, 4):
        assert f"answer {n} (" not in err
    assert f"(body read from {tmp_path / 'issue.md'})" in err


_PROBLEM = """## Summary
The thing in `scripts/x.py` compares against the wrong base, so a guard reports a migration merged after checkout as deleted and blocks an unrelated PR. Fixing it means comparing against the merge base, so only a real deletion is reported.

## What happens
The guard reports a migration merged after checkout as deleted, on main at abc123.

## Expected
Only a real deletion is reported, as docs/x.md:40 states.

## Evidence
Seen in operation: a CI run on main at abc123
Cause: confirmed: the guard diffs against HEAD, not the merge base (scripts/x.py)

## Premise checks
1. Observed: the guard reports a merged migration as deleted (main at abc123); not a stale tree.
2. Intended: a migration merged after checkout is not reported. Stated: docs/x.md:40
3. Cost: every PR opened before a migration lands, counted from CI runs.
4. Searched: issues for "migration guard", main and rulings; nothing.
5. Acceptance: a merged migration passes, a deleted one is still reported. Wrong fix: pinning the base to HEAD.
"""


def test_after_the_epoch_a_six_answer_body_is_refused_naming_the_conversion(
    monkeypatch, capsys, tmp_path
):
    six = _file(tmp_path, SIX, "six.md")
    code, _, err = _call(
        monkeypatch, capsys, _create("-F", str(six)), extra={"_TEST_PREMISE_FORM_EPOCH": _AFTER}
    )
    assert code == 2 and "six-question form" in err and "1. Observed:" in err


def test_after_the_epoch_a_problem_block_passes(monkeypatch, capsys, tmp_path):
    body = _file(tmp_path, _PROBLEM, "problem.md")
    extra = {"_TEST_PREMISE_FORM_EPOCH": _AFTER}
    assert _call(monkeypatch, capsys, _create("-F", str(body)), extra=extra) == (0, "", "")


def test_after_the_epoch_a_bug_label_owes_the_problem_block_not_verification(
    monkeypatch, capsys, tmp_path
):
    extra = {"_TEST_PREMISE_FORM_EPOCH": _AFTER}
    verified = _file(tmp_path, VERIFIED, "verified.md")
    code, _, err = _call(
        monkeypatch, capsys, _create("-l", "bug", "-F", str(verified)), extra=extra
    )
    assert code == 2 and "## Premise checks" in err and "## Verification" not in err
    problem = _file(tmp_path, _PROBLEM, "problem.md")
    assert _call(monkeypatch, capsys, _create("-l", "bug", "-F", str(problem)), extra=extra)[0] == 0


def test_3_a_complete_body_passes_silently(monkeypatch, capsys):
    assert _call(monkeypatch, capsys, _create(_b(NEW_PROBLEM))) == (0, "", "")
    na = NEW_PROBLEM.replace("5. No numbers.", "5. n/a — there are no numbers here.")
    assert _call(monkeypatch, capsys, _create(_b(na))) == (0, "", "")


@pytest.mark.parametrize(
    "labels",
    [("--label", "bug"), ("-l", "docs,bug"), ("-l", "docs", "-l", "bug"), ("--label=bug",)],
)
def test_4_a_bug_label_owes_the_verification_section(monkeypatch, capsys, tmp_path, labels):
    """Until the epoch only; after it a `bug` create owes the Problem block
    (test_after_the_epoch_a_bug_label_owes_the_problem_block_not_verification)."""
    complete = _file(tmp_path, NEW_PROBLEM, "complete.md")
    extra = _UNTIL_THE_EPOCH
    code, _, err = _call(monkeypatch, capsys, _create(*labels, "-F", str(complete)), extra=extra)
    assert code == 2 and "## Verification" in err
    assert _call(monkeypatch, capsys, _create(*labels, _b(VERIFIED)), extra=extra)[0] == 0


def test_5_a_bug_form_body_passes(monkeypatch, capsys):
    assert _call(monkeypatch, capsys, _create("-l", "bug", _b(_bug_form_body())))[0] == 0


def test_6_body_file_paths(monkeypatch, capsys, tmp_path):
    f = _file(tmp_path, MISSING)
    assert _call(monkeypatch, capsys, _create("-F", str(f)))[0] == 2
    assert _call(monkeypatch, capsys, _create("-F", "issue.md"), cwd=tmp_path)[0] == 2
    assert _call(monkeypatch, capsys, "cd x && " + _create("-F", "issue.md"), cwd=tmp_path)[0] == 0
    # a relative path with no payload cwd cannot be resolved
    assert _call(monkeypatch, capsys, _create("-F", "issue.md"))[0] == 0
    assert _call(monkeypatch, capsys, _create("-F", str(tmp_path / "absent.md")))[0] == 0


def test_6_a_body_file_after_the_first_push_is_judged(monkeypatch, capsys, tmp_path):
    """#5215: the push guard's first-push step writes no file, so the create after it
    is judged as the create alone; another remote stays unread (passes)."""
    _file(tmp_path, MISSING)
    rel = _create("-F", "issue.md")
    alone = _call(monkeypatch, capsys, rel, cwd=tmp_path)[0]
    pushed = _call(monkeypatch, capsys, "git push -u origin HEAD && " + rel, cwd=tmp_path)[0]
    other = _call(monkeypatch, capsys, "git push r HEAD && " + rel, cwd=tmp_path)[0]
    assert (alone, pushed, other) == (2, 2, 0)


def test_6b_unreadable_body_files_pass(monkeypatch, capsys, tmp_path):
    fifo = tmp_path / "fifo.md"
    os.mkfifo(fifo)
    assert _call(monkeypatch, capsys, _create("-F", str(fifo)))[0] == 0
    big = tmp_path / "big.md"
    with big.open("wb") as fh:
        fh.truncate(8 * 1024 * 1024 + 1)
    assert _call(monkeypatch, capsys, _create("-F", str(big)))[0] == 0
    bad = tmp_path / "bad.md"
    bad.write_bytes(b"\xff\xfe not utf-8")
    assert _call(monkeypatch, capsys, _create("-F", str(bad)))[0] == 0


def test_6c_a_body_over_the_hook_cap_passes_quickly_and_one_under_it_is_judged(
    monkeypatch, capsys, tmp_path
):
    """Security SF-1: markdown-it is super-linear on hostile input, so this hook reads
    at most its own cap (GitHub's body limit is 65,536 characters) and passes more."""
    cap = hook._MAX_BODY_BYTES
    assert cap <= 256 * 1024
    hostile = _file(tmp_path, "[" * (cap + 1), "hostile.md")
    started = time.monotonic()
    assert _call(monkeypatch, capsys, _create("-F", str(hostile)))[0] == 0
    assert time.monotonic() - started < 5
    under = _file(
        tmp_path, ("Some prose about the change.\n" * (cap // 32))[: cap - 10], "under.md"
    )
    assert under.stat().st_size < cap
    assert _call(monkeypatch, capsys, _create("-F", str(under)))[0] == 2


def test_6d_a_file_that_reports_size_zero_is_still_capped(monkeypatch, capsys, tmp_path):
    """Security NOTE 2: procfs files report st_size 0; the read itself is bounded."""
    big = _file(tmp_path, "x" * (hook._MAX_BODY_BYTES + 5), "big.md")
    real_fstat = os.fstat

    class _Zero:
        def __init__(self, st):
            self._st = st

        def __getattr__(self, name):
            return 0 if name == "st_size" else getattr(self._st, name)

    monkeypatch.setattr(hook.os, "fstat", lambda fd: _Zero(real_fstat(fd)))
    assert hook._read_body(str(big)) is None
    monkeypatch.undo()


def test_14f_a_hung_git_config_read_is_target_unknown(monkeypatch, capsys, tmp_path):
    """Security SF-2: an include.path naming a FIFO hangs `git config`; it must time out."""
    canon = _repo(tmp_path, "https://github.com/acme/widget.git", "canon")
    fifo = tmp_path / "include.fifo"
    os.mkfifo(fifo)
    _git("-C", str(canon), "config", "include.path", str(fifo))
    started = time.monotonic()
    assert _call(monkeypatch, capsys, _create(_b(MISSING), repo=None), cwd=canon)[0] == 0
    assert time.monotonic() - started < 8


def test_7_heredoc_bodies_the_parser_excised_are_judged(monkeypatch, capsys):
    plain = _create("-F", "- <<'EOF'") + "\n" + MISSING + "\nEOF"
    assert _call(monkeypatch, capsys, plain)[0] == 2
    assert _call(monkeypatch, capsys, _create("-F", "- <<'EOF'") + "\n" + NEW_PROBLEM + "EOF")[0] == 0
    idiom = _create("--body \"$(cat <<'EOF'") + "\n" + MISSING + '\nEOF\n)"'
    assert _call(monkeypatch, capsys, idiom)[0] == 2
    piped = "cat f.md | " + _create("-F", "-")
    assert _call(monkeypatch, capsys, piped)[0] == 0


@pytest.mark.parametrize(
    "command",
    [
        "cat > /tmp/b.md <<'EOF'\n## Example\ngh issue create -R acme/widget -t x -b short\nEOF",
        # the outer create is real and carries its labels; only the body line is data
        "gh -R acme/widget issue create -t T -l kind:gap -l area:memory -l source:session -l priority:normal -F - <<'EOF'\ngh issue create -R acme/widget -t x -b y\nEOF",
        "python3 - <<'EOF'\nprint('x')\ngh issue create -R acme/widget -t x -b y\nEOF",
        "cat <<EOF > /tmp/b.md\ngh issue create -R acme/widget -t x -b y\nEOF",
    ],
)
def test_8_heredoc_body_lines_are_never_judged_as_commands(monkeypatch, capsys, command):
    """F1: a heredoc the parser did not excise yields its body lines as segments."""
    assert _call(monkeypatch, capsys, command) == (0, "", "")


def test_8b_a_heredoc_after_the_create_does_not_hide_it(monkeypatch, capsys):
    cmd = _create(_b(MISSING)) + " && cat > /tmp/n.md <<'EOF'\nnotes\nEOF"
    assert _call(monkeypatch, capsys, cmd)[0] == 2
    # a here-string opens no heredoc, so it neither hides a create nor makes one
    assert _call(monkeypatch, capsys, _create(_b(MISSING)) + " <<< 'stdin'")[0] == 2


def test_8c_a_phantom_identical_to_an_earlier_quoted_mention_is_not_judged(monkeypatch, capsys):
    phantom = "gh issue create -R acme/widget -t x -b y"
    cmd = f"echo '{phantom}' <<'EOF'\n{phantom}\nEOF"
    assert _call(monkeypatch, capsys, cmd)[0] == 0


def test_9_substitutions_and_any_expansion_character_pass(monkeypatch, capsys):
    assert _call(monkeypatch, capsys, _create('--body "cost $(date)"'))[0] == 0
    assert _call(monkeypatch, capsys, _create('--body "cost `date`"'))[0] == 0
    assert _call(monkeypatch, capsys, _create('--body "$BODY"'))[0] == 0
    # the argv is past quote removal: single quotes cannot be told from double ones
    assert _call(monkeypatch, capsys, _create("--body 'has `code` and $HOME'"))[0] == 0
    assert _call(monkeypatch, capsys, _create("--body 'a plain literal'"))[0] == 2


@pytest.mark.parametrize(
    "rest",
    [
        ("--web",),
        ("--web=true",),
        ("-w",),
        ("--help",),
        ("--template", "Bug"),
        ("--editor",),
        ("--recover", "x.json"),
        (),
    ],
)
def test_10_shapes_that_file_nothing_pass(monkeypatch, capsys, rest):
    """Without a TTY gh files nothing for these; a create with no body flag fails."""
    body = (_b(MISSING),) if rest else ()
    assert _call(monkeypatch, capsys, _create(*rest, *body))[0] == 0


def test_10b_a_body_whose_text_is_a_flag_is_judged(monkeypatch, capsys):
    assert _call(monkeypatch, capsys, _create("-b", "--help"))[0] == 2
    assert _call(monkeypatch, capsys, _create("--web=false", _b(MISSING)))[0] == 2


def test_11_the_body_file_wins_and_the_last_one_counts(monkeypatch, capsys, tmp_path):
    good = _file(tmp_path, NEW_PROBLEM, "good.md")
    bad = _file(tmp_path, MISSING, "bad.md")
    assert _call(monkeypatch, capsys, _create(_b(MISSING), "-F", str(good)))[0] == 0
    assert _call(monkeypatch, capsys, _create("-F", str(good), _b(MISSING)))[0] == 0
    assert _call(monkeypatch, capsys, _create("-F", str(bad), _b(NEW_PROBLEM)))[0] == 2
    assert _call(monkeypatch, capsys, _create("-F", str(good), "-F", str(bad)))[0] == 2
    assert _call(monkeypatch, capsys, _create("-F", str(bad), "-F", str(good)))[0] == 0
    assert _call(monkeypatch, capsys, _create(_b(NEW_PROBLEM), _b(MISSING)))[0] == 2


def test_12_issue_new_is_judged(monkeypatch, capsys):
    code, _, err = _call(monkeypatch, capsys, _create(_b(MISSING), sub="new"))
    assert code == 2 and "`gh issue new`" in err


def test_13_a_dispatched_session_is_never_blocked(monkeypatch, capsys):
    assert hook._DISPATCH_ENV == "GENESIS_CC_SESSION"
    needs_user = private_module("needs_user_for_premise_test", _HOOKS / "needs_user.py")
    assert hook._DISPATCH_ENV == needs_user._DISPATCH_ENV
    assert _call(monkeypatch, capsys, _create(_b(MISSING)), dispatched=True) == (0, "", "")
    res = _subprocess(_HOOK, _create(_b(MISSING)), env=_sub_env(dispatched=True))
    assert (res.returncode, res.stdout, res.stderr) == (0, "", "")


def test_14_only_the_configured_public_repo_is_enforced(monkeypatch, capsys, tmp_path):
    canon = _repo(tmp_path, "https://github.com/acme/widget.git", "canon")
    ssh = _repo(tmp_path, "git@github.com:Acme/Widget.git", "ssh")
    foreign = _repo(tmp_path, "https://github.com/acme/other.git", "foreign")
    body = _b(MISSING)
    assert _call(monkeypatch, capsys, _create(body, repo=None), cwd=canon)[0] == 2
    assert _call(monkeypatch, capsys, _create(body, repo=None), cwd=ssh)[0] == 2
    assert _call(monkeypatch, capsys, _create(body, repo=None), cwd=foreign)[0] == 0
    assert _call(monkeypatch, capsys, "cd ../x && " + _create(body, repo=None), cwd=canon)[0] == 0
    assert _call(monkeypatch, capsys, _create(body, repo=None), cwd=tmp_path)[0] == 0
    assert _call(monkeypatch, capsys, _create(body, repo="ACME/widget"), cwd=foreign)[0] == 2
    assert _call(monkeypatch, capsys, _create(body, repo="https://github.com/acme/widget"))[0] == 2
    assert _call(monkeypatch, capsys, _create(body, repo="acme/other"), cwd=canon)[0] == 0
    assert _call(monkeypatch, capsys, _create(body, repo="ghe.example/acme/widget"))[0] == 0
    assert _call(monkeypatch, capsys, "GH_REPO=a/b " + _create(body, repo=None), cwd=canon)[0] == 0
    assert (
        _call(monkeypatch, capsys, _create(body, repo=None), cwd=canon, extra={"GH_REPO": "a/b"})[0]
        == 0
    )
    assert _call(monkeypatch, capsys, _create(body), extra={"GH_HOST": "ghe.example"})[0] == 0
    # no configured public repo: nothing is enforced
    assert (
        _call(monkeypatch, capsys, _create(body), extra={"_TEST_CANONICAL_PUBLIC_REPO": ""})[0] == 0
    )


def _git(*args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", *args], check=True, env=env)


def test_14b_an_implicit_target_needs_every_remote_to_name_the_public_repo(
    monkeypatch, capsys, tmp_path
):
    """SF-2: gh files in ONE remote, and which one is not modelled, so enforce only
    when every candidate agrees (a fork clone's other remote makes it unknown)."""
    canon = _repo(tmp_path, "https://github.com/acme/widget.git", "canon")
    two = _repo(tmp_path, "https://github.com/acme/widget.git", "two")
    _git("-C", str(two), "remote", "add", "upstream", "git@github.com:acme/widget.git")
    assert _call(monkeypatch, capsys, _create(_b(MISSING), repo=None), cwd=canon)[0] == 2
    assert _call(monkeypatch, capsys, _create(_b(MISSING), repo=None), cwd=two)[0] == 2
    _git("-C", str(canon), "remote", "add", "fork", "https://github.com/me/widget.git")
    assert _call(monkeypatch, capsys, _create(_b(MISSING), repo=None), cwd=canon)[0] == 0
    # a `gh repo set-default` choice decides, in both directions
    _git("-C", str(canon), "config", "remote.origin.gh-resolved", "base")
    assert _call(monkeypatch, capsys, _create(_b(MISSING), repo=None), cwd=canon)[0] == 2
    _git("-C", str(canon), "config", "--unset", "remote.origin.gh-resolved")
    _git("-C", str(canon), "config", "remote.fork.gh-resolved", "base")
    assert _call(monkeypatch, capsys, _create(_b(MISSING), repo=None), cwd=canon)[0] == 0


@pytest.mark.parametrize(
    "prefix",
    [
        "GIT_DIR=/elsewhere/.git ",
        "GIT_WORK_TREE=/elsewhere ",
        "export GIT_DIR=/elsewhere/.git; ",
        "git -C . remote set-url origin https://github.com/x/y && ",
        "git --git-dir=/elsewhere/.git config remote.origin.url u && ",
        "gh -R x/y repo set-default x/y && ",
    ],
)
def test_14c_a_step_that_moves_the_implicit_target_makes_it_unknown(
    monkeypatch, capsys, tmp_path, prefix
):
    """SF-1: each of these can point gh at another repo than the cwd's remotes."""
    canon = _repo(tmp_path, "https://github.com/acme/widget.git", "canon")
    assert _call(monkeypatch, capsys, _create(_b(MISSING), repo=None), cwd=canon)[0] == 2
    assert _call(monkeypatch, capsys, prefix + _create(_b(MISSING), repo=None), cwd=canon)[0] == 0


def test_14d_a_git_dir_in_the_session_environment_is_honoured(monkeypatch, capsys, tmp_path):
    """SF-1: the remote read must see the repository gh will see, not strip GIT_DIR."""
    canon = _repo(tmp_path, "https://github.com/acme/widget.git", "canon")
    foreign = _repo(tmp_path, "https://github.com/acme/other.git", "foreign")
    extra = {"GIT_DIR": str(foreign / ".git")}
    assert (
        _call(monkeypatch, capsys, _create(_b(MISSING), repo=None), cwd=canon, extra=extra)[0] == 0
    )


@pytest.mark.parametrize(
    "prefix",
    ["gh() { echo fake; }; ", "function gh { echo; }; ", "alias gh=echo; "],
)
def test_14e_a_redefined_gh_is_never_judged(monkeypatch, capsys, prefix):
    """SF-1: an earlier function or alias may make `gh` something else entirely."""
    assert _call(monkeypatch, capsys, prefix + _create(_b(MISSING)))[0] == 0


def test_15_an_earlier_write_to_the_body_file_makes_it_unreadable(monkeypatch, capsys, tmp_path):
    f = _file(tmp_path, MISSING)
    create = _create("-F", str(f))
    assert _call(monkeypatch, capsys, create)[0] == 2  # control: the create runs first
    for writer in (
        f"sed -i s/a/b/ {f}",
        f"echo more >> {f}",
        f"echo more > {f}",
        f"cat a | tee {f}",
        f"cp a.md {f}",
        f"mv a.md {f}",
        f"grep x a.md > {f}",
    ):
        assert _call(monkeypatch, capsys, f"{writer} && {create}")[0] == 0, writer


def test_15b_an_earlier_step_outside_the_allow_list_makes_the_file_unknown(
    monkeypatch, capsys, tmp_path
):
    """LOW-1: a writer need not name the file (`make body`, a checkout). Round 1: nor
    need it look like one (`rg --pre`, a process substitution), so only the closed
    allow-list of programs that cannot write is trusted; read-only is not enough."""
    f = _file(tmp_path, MISSING)
    create = _create("-F", str(f))
    for step in ("make body", "git checkout other", "python3 gen.py", "ls", f"wc -l {f}"):
        assert _call(monkeypatch, capsys, f"{step} && {create}")[0] == 0, step


def test_16_compound_and_nested_creates(monkeypatch, capsys):
    code, _, err = _call(monkeypatch, capsys, "true && " + _create(_b(MISSING)))
    assert code == 2 and "segment 2 of 2" in err
    assert "the ENTIRE command was discarded" in err  # the discarded-write note
    code, _, err = _call(monkeypatch, capsys, _create(_b(MISSING)))
    assert code == 2 and "the ENTIRE command was discarded" not in err  # one step: no note
    inner = _create(_b(MISSING))
    assert _call(monkeypatch, capsys, "bash -c " + shlex.quote(inner))[0] == 2
    two = _create(_b(NEW_PROBLEM)) + " && " + _create(_b(MISSING))
    assert _call(monkeypatch, capsys, two)[0] == 2


def test_17_unreadable_commands_pass(monkeypatch, capsys):
    assert _call(monkeypatch, capsys, _create("--bogus-flag", _b(MISSING)))[0] == 0
    assert _call(monkeypatch, capsys, "$G issue create -R acme/widget -t x " + _b(MISSING))[0] == 0
    cont = "gh issue create -R acme/widget \\\n -t x " + _b(MISSING)
    assert _call(monkeypatch, capsys, cont)[0] == 0
    assert _call(monkeypatch, capsys, _create("positional", _b(MISSING)))[0] == 0
    assert _call(monkeypatch, capsys, _create('-l "$L"', _b(NEW_PROBLEM)))[0] == 0
    assert _call(monkeypatch, capsys, _create('-F "$HOME/x.md"'))[0] == 0


def test_17b_a_substitution_inside_the_create_makes_its_body_file_unknown(
    monkeypatch, capsys, tmp_path
):
    f = _file(tmp_path, MISSING)
    assert _call(monkeypatch, capsys, _create("-F", str(f)))[0] == 2  # control
    cmd = _create(f'-a "$(echo me > {f})"', "-F", str(f))
    assert _call(monkeypatch, capsys, cmd)[0] == 0


def test_19_no_markdown_parser_or_an_internal_error_passes(monkeypatch, capsys):
    import plan_doc  # the module the hook's premise_gate reads through

    monkeypatch.setattr(plan_doc, "_parser", lambda: None)
    assert _call(monkeypatch, capsys, _create(_b(MISSING)))[0] == 0
    monkeypatch.undo()

    def boom(*_a, **_k):
        raise RuntimeError("injected")

    monkeypatch.setattr(hook, "_judge", boom)
    assert _call(monkeypatch, capsys, _create(_b(MISSING))) == (0, "", "")


def _parse_counter(monkeypatch):
    """Every text markdown-it parses during the hook, in order."""
    import plan_doc  # the module the hook's premise_gate reads through

    real = plan_doc._parser
    texts: list[str] = []

    def counting():
        md = real()
        if md is not None:
            parse = md.parse

            def counted(src, env=None):
                texts.append(src)
                return parse(src, env)

            md.parse = counted
        return md

    monkeypatch.setattr(plan_doc, "_parser", counting)
    return texts


def test_19b_a_parse_that_outlasts_the_hook_limit_passes_with_a_could_not_check_note(
    monkeypatch, capsys
):
    """Owner ruling 2026-11-03: no size cap keeps markdown-it inside the 10 s budget
    (64 KB of `*a ` MEASURED 9.7 s here), so the parse has its own limit and, past it,
    the create passes and says it was not checked. The slow parse is a pure-Python
    loop standing in for markdown-it, so the result never depends on how fast the
    library or the machine is (a CI runner parsed that body inside 0.2 s)."""
    import signal

    monkeypatch.setattr(hook, "_PARSE_LIMIT_S", 0.2)
    hook._load()

    def slow(issue):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:  # bytecodes, as markdown-it runs
            pass
        return None

    monkeypatch.setattr(hook.pg, "owed_message", slow)
    started = time.monotonic()
    code, out, err = _call(monkeypatch, capsys, _create(_b(MISSING)))
    elapsed = time.monotonic() - started
    assert (code, err) == (0, "")
    assert elapsed < 2, elapsed
    context = json.loads(out)["hookSpecificOutput"]
    assert context["hookEventName"] == "PreToolUse"
    assert "did not run" in context["additionalContext"]
    assert "premise_gate.py check" in context["additionalContext"]
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_19b_a_hostile_body_is_answered_within_the_limit(monkeypatch, capsys, tmp_path):
    """The real super-linear body: however fast the parse runs on this machine, the
    hook answers inside the limit, either judging it (no premise section: blocked)
    or saying it could not check it."""
    monkeypatch.setattr(hook, "_PARSE_LIMIT_S", 0.2)
    hostile = _file(tmp_path, "*a " * (65536 // 3), "hostile.md")
    started = time.monotonic()
    code, out, err = _call(monkeypatch, capsys, _create("-F", str(hostile)))
    elapsed = time.monotonic() - started
    assert elapsed < 2, elapsed
    if code == 0:
        assert err == "" and "did not run" in out
    else:
        assert code == 2 and "no `## Premise checks` section" in err and out == ""


def test_19b_a_timeout_swallowed_once_still_ends_the_parse(monkeypatch, capsys):
    """CI, 2026-12-10: the alarm landed in a GC weakref callback, where Python
    reports the raise as "Exception ignored" and drops it, and the hostile body
    then took 2.1 s. One swallowed alarm must not lose the limit: the timer
    repeats until it is cancelled."""
    import signal

    monkeypatch.setattr(hook, "_PARSE_LIMIT_S", 0.2)
    hook._load()
    swallowed = []

    def slow(issue):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                while time.monotonic() < deadline:
                    pass
            except hook._ParseTimeout:
                if swallowed:
                    raise
                swallowed.append(1)  # as an unraisable in a weakref callback
        return None

    monkeypatch.setattr(hook.pg, "owed_message", slow)
    started = time.monotonic()
    code, out, err = _call(monkeypatch, capsys, _create(_b(MISSING)))
    elapsed = time.monotonic() - started
    assert swallowed == [1]
    assert elapsed < 2, elapsed
    assert (code, err) == (0, "") and "did not run" in out
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_19c_a_normal_body_is_judged_under_the_limit_and_the_timer_is_cancelled(
    monkeypatch, capsys
):
    import signal

    seen = []
    hook._load()
    module_gate = hook.pg
    real = module_gate.owed_message

    def watched(issue):
        seen.append(signal.getitimer(signal.ITIMER_REAL)[0])
        return real(issue)

    monkeypatch.setattr(module_gate, "owed_message", watched)
    before = signal.getsignal(signal.SIGALRM)
    code, out, err = _call(monkeypatch, capsys, _create(_b(MISSING)))
    assert code == 2 and "BLOCKED (issue premise check)" in err and out == ""
    assert seen and 0 < seen[0] <= hook._PARSE_LIMIT_S  # armed during the parse
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)  # and cancelled after
    assert signal.getsignal(signal.SIGALRM) is before


def test_19d_the_hook_parses_each_text_once(monkeypatch, capsys, tmp_path):
    """cProfile MEASURED owed_message parsing the same body 4 times."""
    texts = _parse_counter(monkeypatch)
    assert _call(monkeypatch, capsys, _create(_b(MISSING)))[0] == 2
    assert len(texts) == 1
    texts.clear()
    fenced = _file(tmp_path, PARTIAL + "\n```\n## Premise checks\n1. quoted\n```\n")
    assert _call(monkeypatch, capsys, _create("-F", str(fenced)))[0] == 2
    # The body, and its quote-stripped copy (a different text), each once.
    assert len(texts) == len(set(texts)) == 2


# -- round 1: what the hook inferred instead of reading ---------------------------


def test_r1_a_body_value_with_any_expansion_character_is_unknown(monkeypatch, capsys):
    """Devin c4461473825: quoting was inferred from the raw text, so a single-quoted
    `$BODY` elsewhere in the command made a double-quoted `"$BODY"` read as literal."""
    cmd = shlex.join(["gh", "issue", "create", "-R", CANON, "-t", "$BODY"]) + ' -l kind:gap -l area:memory -l source:session -l priority:normal -b "$BODY"'
    assert _call(monkeypatch, capsys, cmd)[0] == 0
    # an empty backtick pair is a substitution the parser shows no segment for
    assert _call(monkeypatch, capsys, _create('-b "' + MISSING + ' `` here"'))[0] == 0
    assert _call(monkeypatch, capsys, _create(_b(MISSING)))[0] == 2  # control


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ([], False),
        ([None], True),
        (["true"], True),
        (["T"], True),
        (["1"], True),
        (["false"], False),
        (["F"], False),
        (["0"], False),
        ([None, "false"], False),
        (["false", None], True),
        (["yes"], None),
        ([""], None),
        (["false", "yes"], None),
    ],
)
def test_r1_gh_bool_reads_the_last_value_in_three_states(value, expected):
    """Codex c4461486234: a boolean gh flag is read by its parsed value, last wins,
    and a value pflag would reject is unknown, not false."""
    opts = [("--web", v) for v in value] + [("-t", "x")]
    assert sp.gh_bool(opts, frozenset({"--web", "-w"})) is expected


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (("--web", "--web=false"), 2),
        (("--web=false", "--web"), 0),
        (("--web=yes",), 0),
        (("--web=",), 0),
        (("--editor=false",), 2),
        (("--editor=0",), 2),
        (("--editor", "--editor=f"), 2),
        (("-e=false",), 0),  # an unmodelled token: passes unread (a stated residual)
        (("--editor",), 0),
        (("--editor=true",), 0),
        (("-e",), 0),
        (("--editor=maybe",), 0),
    ],
)
def test_r1_web_and_editor_are_read_by_their_value(monkeypatch, capsys, flags, expected):
    assert _call(monkeypatch, capsys, _create(*flags, _b(MISSING)))[0] == expected


def test_r1_a_label_names_bug_in_any_case(monkeypatch, capsys):
    """gh resolves `-l Bug` to the repo's `bug` label (EqualFold), so the opened event
    carries `bug` and the server owes the verification section (until the epoch)."""
    extra = _UNTIL_THE_EPOCH
    assert _call(monkeypatch, capsys, _create("-l", "Bug", _b(VERIFIED)), extra=extra)[0] == 0
    code, _, err = _call(monkeypatch, capsys, _create("-l", "docs,BUG", _b(MISSING)), extra=extra)
    assert code == 2 and "## Verification" in err


@pytest.mark.parametrize("epoch", [_AFTER, _BEFORE])
@pytest.mark.parametrize("spelling", ["bug", "Bug", "BUG", "docs,Bug"])
@pytest.mark.parametrize("body", ["MISSING", "SIX", "NEW_PROBLEM", "VERIFIED"])
def test_r1_the_hook_and_the_server_agree_on_a_label_in_any_case(
    monkeypatch, capsys, tmp_path, spelling, body, epoch
):
    """Parity through the label resolution: the hook sees what was typed, the server
    sees the repo's own label name, which gh matched case-insensitively. Before the
    epoch the label decides the section, so the case handling is what is tested."""
    monkeypatch.setenv("_TEST_PREMISE_FORM_EPOCH", epoch)  # before the server call too
    text = {"MISSING": MISSING, "SIX": SIX, "NEW_PROBLEM": NEW_PROBLEM, "VERIFIED": VERIFIED}[body]
    resolved = [{"name": "docs" if x.lower() == "docs" else "bug"} for x in spelling.split(",")]
    issue = {"number": 1, "body": text, "labels": resolved, "created_at": NOW}
    server_adds = "premises-missing" in gate.decide({"action": "opened", "issue": issue}).add
    f = _file(tmp_path, text)
    extra = {"_TEST_PREMISE_FORM_EPOCH": epoch}
    code = _call(monkeypatch, capsys, _create("-l", spelling, "-F", str(f)), extra=extra)[0]
    assert (code == 2) == server_adds, (spelling, body, epoch, code)


def test_r1_the_heredoc_idiom_is_matched_whole(monkeypatch, capsys):
    """A tail concatenated after the idiom's `)"` is part of the body gh receives."""
    section = NEW_PROBLEM[NEW_PROBLEM.index("## Premise checks") :].replace("`", "")
    idiom = _create("--body \"$(cat <<'EOF'") + "\nintro\nEOF\n)\"'\n" + section + "'"
    assert _call(monkeypatch, capsys, idiom)[0] == 0
    plain = _create("--body \"$(cat <<'EOF'") + "\n" + MISSING + '\nEOF\n)"'
    assert _call(monkeypatch, capsys, plain)[0] == 2  # control: the whole idiom


def test_r1_a_writer_that_does_not_look_like_one_makes_the_file_unknown(
    monkeypatch, capsys, tmp_path
):
    """An earlier step can write the file without looking like a writer: `rg --pre`
    runs a program, and a process substitution has no segment of its own."""
    six = _file(tmp_path, NEW_PROBLEM, "six.md")
    f = _file(tmp_path, MISSING)
    create = _create("-F", str(f))
    assert _call(monkeypatch, capsys, create)[0] == 2  # control
    assert _call(monkeypatch, capsys, f"cat <(cp {six} {f}) ; {create}")[0] == 0
    assert _call(monkeypatch, capsys, f"rg --pre ./w.sh x {six} ; {create}")[0] == 0
    assert _call(monkeypatch, capsys, f"{create} | cat <(cp {six} {f})")[0] == 0
    assert _call(monkeypatch, capsys, f"{create} > >(cat)")[0] == 0


def test_r2_earlier_steps_on_the_allow_list_let_a_body_file_be_read(monkeypatch, capsys, tmp_path):
    """Round 2 (owner ruling): `cd`, `echo`, `grep`, `true`, `test` and `[` cannot
    write a file, so a body file behind them is read. MEASURED over 776 real creates:
    217 literal-path `-F` creates went unread, 133 behind only a `cd`."""
    f = _file(tmp_path, MISSING, "missing.md")
    six = _file(tmp_path, NEW_PROBLEM, "six.md")
    for step in (
        f"cd {tmp_path}",
        f"grep -nE 'premise|Summary' {f}",
        "echo hi",
        "true",
        f"test -f {f}",
        f"[ -f {f} ]",
        f"cd {tmp_path} && grep -c x {f}",
    ):
        for sep in (" && ", "; "):
            code, _, err = _call(monkeypatch, capsys, step + sep + _create("-F", str(f)))
            assert code == 2, (step, sep)
            assert f"body read from {f}" in err
            # control: the same shape with a complete body passes
            assert _call(monkeypatch, capsys, step + sep + _create("-F", str(six)))[0] == 0


@pytest.mark.parametrize(
    "step",
    [
        "python3 x.py && ",  # a program off the list
        "cat > {f} <<'EOF'\n## Premise checks\nEOF\n",  # a writer, with a heredoc
        "grep x a.md > {f}; ",  # an allowed program, redirected
        "echo 'a>b' && ",  # any `>` in the text, even a quoted one
        "echo x | tee {f}; ",  # tee is off the list
        "grep tee a.md && ",  # and its name anywhere in the text
        "rg --pre ./w.sh x a.md; ",  # rg is off the list
        "grep --pre ./w.sh x a.md && ",  # a grep option spelled --pre*
        "grep --pre=./w.sh x a.md && ",
        "cat <(cp a.md {f}); ",  # a process substitution, off-list program
        "echo <(cp a.md {f}); ",  # a process substitution, allowed program
        "sed -i s/a/b/ {f} && ",
        "echo $(cp a.md {f}) && ",  # a substitution's own segment is off the list
        "FOO=1 grep x a.md && ",  # an assignment before an allowed program
        "env grep x a.md && ",  # a wrapper before it
        "command grep x a.md && ",
        "grep() { cp a.md {f}; }; grep x a.md && ",  # a redefinition
        "pushd /tmp && ",
    ],
)
def test_r2_anything_not_proven_inert_keeps_the_body_file_unknown(
    monkeypatch, capsys, tmp_path, step
):
    f = _file(tmp_path, MISSING)
    create = _create("-F", str(f))
    assert _call(monkeypatch, capsys, create)[0] == 2  # control: the create alone
    assert _call(monkeypatch, capsys, step.replace("{f}", str(f)) + create)[0] == 0


def test_r2_two_stderr_spellings_are_exempt_from_the_no_redirection_rule(
    monkeypatch, capsys, tmp_path
):
    """`2>&1` and `2>/dev/null`, as whole whitespace-delimited tokens, cannot write the
    body file. MEASURED: 43 of the creates the strict rule left unread carried one."""
    f = _file(tmp_path, MISSING)
    create = _create("-F", str(f))
    for step in (
        f"grep x {f} 2>/dev/null && ",
        f"grep x {f} 2>&1; ",
        f"cd {tmp_path} 2>/dev/null && grep -c x {f} 2>&1 && ",
    ):
        assert _call(monkeypatch, capsys, step + create)[0] == 2, step
    for step in (
        f"grep x a.md 2>{f} && ",
        "grep x a.md 2>/dev/nullx && ",
        "grep x a.md >/dev/null && ",
        "grep x a.md &>/dev/null && ",
        "grep x a.md 2>>/dev/null && ",
        "grep x a.md 1>&2 && ",
        f"grep x a.md 2>|{f} && ",  # a noclobber override, split at no `|`
        f"grep x a.md 2>&1|tee {f}; ",
        "grep x a.md 2> /dev/null && ",
        f"echo '2>/dev/null'>{f} && ",
        f"grep x a.md 2>/dev/null >{f} && ",
    ):
        assert _call(monkeypatch, capsys, step + create)[0] == 0, step


def test_r2_a_relative_body_file_after_a_cd_stays_unknown(monkeypatch, capsys, tmp_path):
    _file(tmp_path, MISSING)
    sub = tmp_path / "sub"
    sub.mkdir()
    _file(sub, MISSING)
    rel = _create("-F", "issue.md")
    assert _call(monkeypatch, capsys, "echo hi && " + rel, cwd=tmp_path)[0] == 2  # control
    assert _call(monkeypatch, capsys, "cd sub && " + rel, cwd=tmp_path)[0] == 0
    assert _call(monkeypatch, capsys, f"cd {sub} && " + rel, cwd=tmp_path)[0] == 0


def test_r1_a_resolved_default_other_than_base_is_unknown(monkeypatch, capsys, tmp_path):
    """`gh repo set-default` may record OWNER/REPO, which gh then files in."""
    canon = _repo(tmp_path, "https://github.com/acme/widget.git", "canon")
    _git("-C", str(canon), "config", "remote.origin.gh-resolved", "someone/elsewhere")
    assert _call(monkeypatch, capsys, _create(_b(MISSING), repo=None), cwd=canon)[0] == 0
    _git("-C", str(canon), "config", "remote.origin.gh-resolved", "base")
    assert _call(monkeypatch, capsys, _create(_b(MISSING), repo=None), cwd=canon)[0] == 2


def test_r1_a_create_without_a_title_passes(monkeypatch, capsys):
    """Without a terminal gh refuses a create that lacks a title."""
    bare = shlex.join(["gh", "issue", "create", "-R", CANON]) + " " + _b(MISSING)
    assert _call(monkeypatch, capsys, bare)[0] == 0
    assert _call(monkeypatch, capsys, bare + " --title=x")[0] == 2


def test_unrelated_commands_pass_silently(monkeypatch, capsys):
    for cmd in (
        "echo hello",
        "gh issue list",
        "gh issue view 5",
        'git commit -m "issue: new create"',
    ):
        assert _call(monkeypatch, capsys, cmd) == (0, "", ""), cmd


def test_a_comment_or_edit_is_out_of_scope(monkeypatch, capsys):
    assert _call(monkeypatch, capsys, "gh issue edit 5 -R acme/widget " + _b(MISSING))[0] == 0
    assert _call(monkeypatch, capsys, "gh issue comment 5 -R acme/widget " + _b(MISSING))[0] == 0


# -- import cost and the degraded paths ----------------------------------------


def _imported(stderr: str) -> set[str]:
    names = set()
    for line in stderr.splitlines():
        if line.startswith("import time:") and "|" in line:
            names.add(line.rsplit("|", 1)[1].strip())
    return names


def test_the_prefilter_skips_the_parser_import(tmp_path):
    res = _subprocess(_HOOK, "echo hello", args=("-X", "importtime"))
    assert res.returncode == 0
    names = _imported(res.stderr)
    assert "hook_input" in names, "the importtime probe saw nothing; fix the probe"
    assert not {"shell_parse", "premise_gate", "plan_doc"} & names
    res = _subprocess(_HOOK, _create(_b(NEW_PROBLEM)), args=("-X", "importtime"))
    assert {"shell_parse", "premise_gate"} <= _imported(res.stderr)


def _tree(tmp_path: Path, poison: str) -> Path:
    root = tmp_path / "tree"
    (root / "scripts" / "hooks").mkdir(parents=True)
    for f in _HOOKS.glob("*.py"):
        shutil.copy(f, root / "scripts" / "hooks" / f.name)
    for f in _SCRIPTS.glob("*.py"):
        shutil.copy(f, root / "scripts" / f.name)
    (root / "scripts" / "hooks" / poison).write_text('raise RuntimeError("poisoned")\n')
    return root


@pytest.mark.parametrize(
    ("command", "dispatched", "expected"),
    [
        ("gh issue create -R acme/widget -t x -b short", False, 2),
        ("echo hello", False, 0),
        ("gh issue create -R acme/widget -t x -b short", True, 0),
    ],
)
def test_a_poisoned_parser_blocks_only_a_named_create(tmp_path, command, dispatched, expected):
    root = _tree(tmp_path, "shell_parse.py")
    res = _subprocess(
        root / "scripts" / "hooks" / "issue_premise_gate.py",
        command,
        env=_sub_env(dispatched=dispatched),
    )
    assert res.returncode == expected, res.stderr
    if expected == 2:
        assert "GUARD DEGRADED (issue_premise_gate)" in res.stderr
        assert "names a gated operation" in res.stderr


@pytest.mark.parametrize(
    ("command", "expected"),
    [("gh issue create -R acme/widget -t x -b short", 2), ("echo hello", 0)],
)
def test_a_poisoned_body_reader_blocks_only_a_named_create(tmp_path, command, expected):
    """The shared body reader loads with the parsers, so a broken copy of it blocks only
    a command that names an issue create (as a broken parser does); others stay open."""
    root = _tree(tmp_path, "pr_body_reader.py")
    res = _subprocess(root / "scripts" / "hooks" / "issue_premise_gate.py", command)
    assert res.returncode == expected, res.stderr
    if expected == 2:
        assert "GUARD DEGRADED (issue_premise_gate)" in res.stderr


def test_a_poisoned_hook_input_blocks_in_the_foreground_only(tmp_path):
    root = _tree(tmp_path, "hook_input.py")
    script = root / "scripts" / "hooks" / "issue_premise_gate.py"
    res = _subprocess(script, "echo hello")
    assert res.returncode == 2 and "GUARD DEGRADED (issue_premise_gate)" in res.stderr
    res = _subprocess(script, "echo hello", env=_sub_env(dispatched=True))
    assert res.returncode == 0 and not res.stderr


# -- wiring and the hook surface -------------------------------------------------


def test_the_hook_is_wired_on_bash_through_the_launcher():
    cfg = json.loads((_ROOT / ".claude" / "settings.json").read_text())
    want = "${CLAUDE_PROJECT_DIR}/.claude/hooks/genesis-hook hooks/issue_premise_gate.py"
    found = [
        (entry.get("matcher"), h.get("timeout"))
        for entry in cfg["hooks"]["PreToolUse"]
        for h in entry.get("hooks", [])
        if h.get("command") == want
    ]
    assert found == [("Bash", 10)]


def test_the_server_gate_is_on_the_hook_surface():
    rb = private_module("review_budget_for_premise_test", _SCRIPTS / "review_budget.py")
    assert "scripts/premise_gate.py" in rb.HOOK_SURFACE_FILES
    # The label rule and its file decide a block for this hook too.
    assert {"scripts/issue_labels.py", "config/issue_labels.yaml"} <= rb.HOOK_SURFACE_FILES


# -- the generated matrix ---------------------------------------------------------


def _shape_command(sub, shape, rpos, wrap, body, path, labels=FULL_LABELS):
    """One cell's command line, or None when the cell cannot be spelled."""
    head = ["gh"]
    if rpos == "before":
        head += ["-R", CANON]
    head += ["issue", sub]
    if rpos == "after":
        head += ["-R", CANON]
    head += ["-t", "T"]
    for name in labels:
        head += ["-l", name]
    base = shlex.join(head)
    if shape == "-b":
        cmd = f"{base} -b {shlex.quote(body)}"
    elif shape == "--body=":
        cmd = f"{base} --body={shlex.quote(body)}"
    elif shape == "-F file":
        path.write_text(body, encoding="utf-8")
        cmd = f"{base} -F {shlex.quote(str(path))}"
    elif shape == "-F -":
        cmd = f"{base} -F - <<'EOF'\n{body}\nEOF"
    else:  # the $(cat <<'EOF' idiom
        cmd = f"{base} --body \"$(cat <<'EOF'\n{body}\nEOF\n)\""
    if wrap == "single":
        return cmd
    if wrap == "&&":
        return "true && " + cmd
    if wrap == ";":
        return "true ; " + cmd
    if wrap == "bash -c":
        return "bash -c " + shlex.quote(cmd)
    return "cat > /tmp/notes.md <<'NOTES'\n" + cmd + "\nNOTES"


def _judged(sub, shape, rpos, wrap):
    """The declared model: which cells the hook can read in full."""
    if wrap == "heredoc":
        return False
    if shape in ("-F -", "idiom"):
        # Only a first-line `gh issue create … <<'EOF'` is excised by the parser.
        return wrap == "single" and rpos != "before" and sub == "create"
    if shape == "-F file":
        # read when every earlier step is on the allow-list (`true` is); `bash -c` is not
        return wrap in ("single", "&&", ";")
    return True


def _labels_judged(shape, wrap):
    """The declared model for the label rule: the labels need no body, so every
    create that is a command is judged; a create inside another command's heredoc
    body is data. One more passes: the `$(cat <<'EOF'` idiom nested in `bash -c`,
    whose create the parser cannot place in the text while a heredoc opener is
    present, so the hook's heredoc-body guard passes it unread (the server flag is
    the backstop)."""
    return wrap != "heredoc" and not (shape == "idiom" and wrap == "bash -c")


def test_the_generated_matrix(monkeypatch, capsys, tmp_path):
    repo = _repo(tmp_path, "https://github.com/acme/widget.git")
    cells = list(
        itertools.product(
            ["create", "new"],
            ["-b", "--body=", "-F file", "-F -", "idiom"],
            ["before", "after", "none"],
            ["single", "&&", ";", "bash -c", "heredoc"],
            ["complete", "missing"],
            [False, True],
            ["full", "none"],
        )
    )
    wrong = []
    blocks = 0
    for i, (sub, shape, rpos, wrap, kind, dispatched, lab) in enumerate(cells):
        body = NEW_PROBLEM if kind == "complete" else MISSING
        labels = FULL_LABELS if lab == "full" else ()
        cmd = _shape_command(sub, shape, rpos, wrap, body, tmp_path / f"b{i}.md", labels)
        owes_premise = kind == "missing" and _judged(sub, shape, rpos, wrap)
        owes_labels = lab == "none" and _labels_judged(shape, wrap)
        expect = 2 if (not dispatched and (owes_premise or owes_labels)) else 0
        code, out, _err = _call(monkeypatch, capsys, cmd, cwd=repo, dispatched=dispatched)
        blocks += code == 2
        if code != expect or out:
            wrong.append((sub, shape, rpos, wrap, kind, dispatched, code, out[:80]))
    assert len(cells) == 1200 and blocks > 50
    assert not wrong, f"{len(wrong)} cells disagree with the model: {wrong[:10]}"


# -- summary first (owner, 2026-11-20) ------------------------------------------

#: The premise form alone, every answer present: what the rule exists to refuse.
FORM_ONLY = NEW_PROBLEM.split("## Premise checks", 1)[1].join(["## Premise checks", ""])


def test_a_body_that_is_only_the_premise_form_is_refused(monkeypatch, capsys):
    """Every answer is there, but nothing says what the issue is about."""
    code, _, err = _call(monkeypatch, capsys, _create(_b(FORM_ONLY)))
    assert code == 2
    assert "BLOCKED (issue summary first)" in err
    assert "has 0 characters of prose before its first section heading" in err
    assert "BLOCKED (issue premise check)" not in err  # the answers themselves are fine


def test_a_one_line_summary_is_refused_and_a_paragraph_passes(monkeypatch, capsys):
    short = "Do the thing.\n\n" + FORM_ONLY
    code, _, err = _call(monkeypatch, capsys, _create(_b(short)))
    assert code == 2 and "has 13 characters" in err
    code, _, err = _call(monkeypatch, capsys, _create(_b(NEW_PROBLEM)))
    assert (code, err) == (0, "")


def test_a_summary_without_a_heading_counts_and_headings_do_not(monkeypatch, capsys):
    bare = NEW_PROBLEM.replace("## Summary\n", "")
    assert _call(monkeypatch, capsys, _create(_b(bare)))[0] == 0
    titled = "## A very long heading that names the problem in full but says no more\n\n"
    code, _, err = _call(monkeypatch, capsys, _create(_b(titled + FORM_ONLY)))
    assert code == 2 and "has 0 characters" in err


def test_text_after_the_form_is_not_a_summary(monkeypatch, capsys):
    """The summary comes first; a paragraph under the answers does not count."""
    late = FORM_ONLY + "\n## Notes\n\n" + "Context the reader needed up front. " * 10
    code, _, err = _call(monkeypatch, capsys, _create(_b(late)))
    assert code == 2 and "has 0 characters" in err


def test_a_short_summary_and_missing_answers_are_both_named(monkeypatch, capsys):
    code, _, err = _call(monkeypatch, capsys, _create(_b(MISSING)))
    assert code == 2
    assert "BLOCKED (issue premise check)" in err and "BLOCKED (issue summary first)" in err


def test_a_bug_report_counts_its_prose_before_verification(monkeypatch, capsys):
    body = VERIFIED.replace(VERIFIED.split("\n")[1], "It breaks.")
    code, _, err = _call(
        monkeypatch, capsys, _create(_b(body), "-l bug"), extra=_UNTIL_THE_EPOCH
    )
    assert code == 2 and "BLOCKED (issue summary first)" in err
    code, _, err = _call(
        monkeypatch, capsys, _create(_b(VERIFIED), "-l bug"), extra=_UNTIL_THE_EPOCH
    )
    assert (code, err) == (0, "")


def test_a_dispatched_session_is_never_blocked_for_a_summary(monkeypatch, capsys):
    code, out, err = _call(monkeypatch, capsys, _create(_b(FORM_ONLY)), dispatched=True)
    assert (code, out, err) == (0, "", "")


def test_summary_chars_counts_rendered_prose_only():
    assert gate.summary_chars("**Bold** and `code`.\n\n## Premise checks\n1. x\n") == len(
        "Bold and code."
    )
    assert gate.summary_chars("> quoted\n- item\n\n## Verification\n") == len("quoted") + len(
        "item"
    )
    assert gate.summary_chars("No form at all, just prose.") == len("No form at all, just prose.")


@pytest.mark.parametrize("body", ["form_only", "short", "complete", "bugform", "missing"])
def test_the_hook_and_the_server_agree_on_the_summary_from_its_epoch(monkeypatch, capsys, body):
    """Parity for the summary rule: the hook refuses exactly the bodies the server
    would label on an issue created after ``SUMMARY_EPOCH`` (the hook stamps now)."""
    text = {
        "form_only": FORM_ONLY,
        "short": "Do the thing.\n\n" + FORM_ONLY,
        "complete": NEW_PROBLEM,
        "bugform": _bug_form_body(),
        "missing": MISSING,
    }[body]
    issue = {"number": 1, "body": text, "labels": [], "created_at": "2999-01-01T00:00:00Z"}
    plan = gate.decide({"action": "opened", "issue": issue})
    code, _, err = _call(monkeypatch, capsys, _create(_b(text)))
    labelled = {"premises-missing", gate.SUMMARY_LABEL, gate.SECTIONS_LABEL} & set(plan.add)
    assert (code == 2) == bool(labelled), (body, plan.add, err)
    assert ("BLOCKED (issue summary first)" in err) == (gate.SUMMARY_LABEL in plan.add)


# -- narrative sections (owner, 2026-12-01) ------------------------------------

#: A complete body minus its two narrative sections.
NO_SECTIONS = NEW_PROBLEM.split("## What happens", 1)[0] + "## Premise checks" + (
    NEW_PROBLEM.split("## Premise checks", 1)[1]
)


def test_a_body_without_its_sections_is_refused_naming_them(monkeypatch, capsys, tmp_path):
    body = _file(tmp_path, NO_SECTIONS, "no_sections.md")
    code, _, err = _call(monkeypatch, capsys, _create("-F", str(body)))
    assert code == 2
    assert "BLOCKED (issue sections)" in err and "`## What happens` and `## Expected`" in err
    assert "BLOCKED (issue summary first)" not in err
    assert "BLOCKED (issue premise check)" not in err


def test_a_dispatched_session_is_never_blocked_for_sections(monkeypatch, capsys):
    code, out, err = _call(monkeypatch, capsys, _create(_b(NO_SECTIONS)), dispatched=True)
    assert (code, out, err) == (0, "", "")


@pytest.mark.parametrize("body", ["complete", "no_sections", "bugform"])
def test_the_hook_and_the_server_agree_on_the_sections(monkeypatch, capsys, tmp_path, body):
    """Parity: the hook refuses exactly the bodies the server labels
    ``sections-missing`` on an issue created after ``SECTIONS_EPOCH``."""
    text = {"complete": NEW_PROBLEM, "no_sections": NO_SECTIONS, "bugform": _bug_form_body()}[
        body
    ]
    issue = {"number": 1, "body": text, "labels": [], "created_at": "2999-01-01T00:00:00Z"}
    plan = gate.decide({"action": "opened", "issue": issue})
    path = _file(tmp_path, text, "parity.md")
    _, _, err = _call(monkeypatch, capsys, _create("-F", str(path)))
    assert ("BLOCKED (issue sections)" in err) == (gate.SECTIONS_LABEL in plan.add)


# -- required labels (config/issue_labels.yaml) ------------------------------------


def test_labels_a_create_without_them_is_refused_naming_each_axis(monkeypatch, capsys):
    code, _, err = _call(monkeypatch, capsys, _create(_b(NEW_PROBLEM), labels=()))
    assert code == 2 and "BLOCKED (issue labels)" in err
    for axis in ("kind", "area", "source", "priority"):
        assert f"  {axis}: missing" in err
    assert "-l kind:gap -l area:memory -l source:session -l priority:normal" in err
    assert "BLOCKED (issue premise check)" not in err  # the body is fine


def test_labels_a_complete_set_passes(monkeypatch, capsys):
    assert _call(monkeypatch, capsys, _create(_b(NEW_PROBLEM))) == (0, "", "")


@pytest.mark.parametrize(
    "spelling",
    [
        "-l kind:gap -l area:memory -l source:session -l priority:normal",
        "--label kind:gap,area:memory,source:session,priority:normal",
        "--label=kind:gap,area:memory --label=source:session,priority:normal",
        "-lkind:gap -larea:memory -lsource:session -lpriority:normal",
        "-l 'kind:gap,area:memory,,source:session' -l priority:normal",  # an empty item
        "-l Kind:Gap -l AREA:memory -l source:Session -l priority:NORMAL",
    ],
)
def test_labels_every_spelling_gh_accepts_is_read(monkeypatch, capsys, spelling):
    assert _call(monkeypatch, capsys, _create(spelling, _b(NEW_PROBLEM), labels=()))[0] == 0


def test_labels_a_duplicate_or_an_unknown_value_is_refused(monkeypatch, capsys):
    dup = _create("-l kind:defect", _b(NEW_PROBLEM))
    code, _, err = _call(monkeypatch, capsys, dup)
    assert code == 2 and "kind: more than one" in err
    bad = _create("-l kind:bug -l area:memory -l source:session -l priority:normal",
                  _b(NEW_PROBLEM), labels=())
    code, _, err = _call(monkeypatch, capsys, bad)
    assert code == 2 and "kind: not an allowed value" in err


def test_labels_bug_supplies_the_kind(monkeypatch, capsys):
    rest = "-l bug -l area:memory -l source:session -l priority:normal"
    assert _call(monkeypatch, capsys, _create(rest, _b(NEW_PROBLEM), labels=()))[0] == 0


def test_labels_a_bug_form_body_supplies_the_kind(monkeypatch, capsys, tmp_path):
    f = _file(tmp_path, _bug_form_body())
    rest = "-l area:memory -l source:session -l priority:normal"
    assert _call(monkeypatch, capsys, _create(rest, "-F", str(f), labels=()))[0] == 0


def test_evidence_a_bug_form_body_that_supplies_the_kind_owes_the_cause(
    monkeypatch, capsys, tmp_path
):
    """The labels rule accepts a bug-form body as `kind:defect`, which the server
    then assigns, so the Evidence rule must treat it as a defect too."""
    body = _bug_form_body().replace(
        "Cause: suspected, 60%: falsified if a fresh main does not reproduce it\n", ""
    )
    assert "Cause:" not in body and "Verification" not in body
    f = _file(tmp_path, body)
    rest = "-l area:memory -l source:session -l priority:normal"
    code, _, err = _call(monkeypatch, capsys, _create(rest, "-F", str(f), labels=()))
    assert code == 2 and "needs a `Cause:` line" in err
    # A kind the author chose is not overridden by the form: no defect, no Cause owed.
    rest = "-l kind:gap -l area:memory -l source:session -l priority:normal"
    assert _call(monkeypatch, capsys, _create(rest, "-F", str(f), labels=()))[0] == 0


def test_labels_are_judged_when_the_body_cannot_be_read(monkeypatch, capsys):
    cmd = _create('-b "$BODY"', labels=())
    code, _, err = _call(monkeypatch, capsys, cmd)
    assert code == 2 and "BLOCKED (issue labels)" in err
    assert "body could not be read here" in err
    assert _call(monkeypatch, capsys, _create('-b "$BODY"'))[0] == 0  # control: full set


def test_labels_an_expanded_label_value_passes_unread(monkeypatch, capsys):
    """The hook blocks only what it can read; the server flag is the backstop."""
    assert _call(monkeypatch, capsys, _create('-l "$KIND"', _b(NEW_PROBLEM), labels=()))[0] == 0


def test_labels_a_dispatched_session_is_never_blocked(monkeypatch, capsys):
    cmd = _create(_b(NEW_PROBLEM), labels=())
    assert _call(monkeypatch, capsys, cmd, dispatched=True) == (0, "", "")


def test_labels_both_rules_report_together(monkeypatch, capsys):
    code, _, err = _call(monkeypatch, capsys, _create(_b(MISSING), labels=()))
    assert code == 2
    assert "BLOCKED (issue premise check)" in err and "BLOCKED (issue labels)" in err


def test_labels_an_unreadable_label_file_blocks_nothing_and_says_so(monkeypatch, capsys):
    hook._load()

    def broken(*_a, **_k):
        raise hook.issue_labels.LabelConfigError("config/issue_labels.yaml: gone")

    monkeypatch.setattr(hook.issue_labels, "load", broken)
    code, out, _ = _call(monkeypatch, capsys, _create(_b(NEW_PROBLEM), labels=()))
    assert code == 0
    assert "Required-label check did not run" in json.loads(out)["hookSpecificOutput"][
        "additionalContext"
    ]


#: Per-axis states for the generated parity matrix: what each axis carries.
_AXIS_STATES = {
    "kind": {"missing": (), "valid": ("kind:gap",), "duplicate": ("kind:gap", "kind:docs"),
             "invalid": ("kind:bug",)},
    "area": {"missing": (), "valid": ("area:tooling",), "duplicate": ("area:memory", "area:eval"),
             "invalid": ("area:infra",)},
    "source": {"missing": (), "valid": ("source:session",)},
    "priority": {"missing": (), "valid": ("priority:low",), "invalid": ("priority:urgent",)},
}


def test_labels_the_hook_and_the_server_agree_on_a_generated_matrix(monkeypatch, capsys):
    """Parity: over every combination of axis states and bug signal, the hook
    refuses exactly the creates the server would flag ``labels-missing`` (outside
    authors are server-only by design, so every cell is the owner's)."""
    cells = list(itertools.product(
        *(_AXIS_STATES[a].items() for a in ("kind", "area", "source", "priority")),
        ["none", "bug-label", "bug-form"],
    ))
    wrong, blocks = [], 0
    for *axes, signal in cells:
        labels = [name for _state, names in axes for name in names]
        if signal == "bug-label":
            labels.append("bug")
        body = _bug_form_body() if signal == "bug-form" else NEW_PROBLEM
        issue = {
            "number": 1,
            "body": body,
            "labels": [{"name": n} for n in labels],
            "created_at": "2026-12-06T00:00:00Z",
        }
        server_flags = "labels-missing" in gate.decide({"action": "opened", "issue": issue}).add
        code = _call(monkeypatch, capsys, _create(_b(body), labels=labels))[0]
        blocks += code == 2
        if (code == 2) != server_flags:
            wrong.append(([s for s, _ in axes], signal, code, server_flags))
    assert len(cells) == 288 and 0 < blocks < len(cells)
    assert not wrong, f"{len(wrong)} cells disagree: {wrong[:8]}"


@pytest.mark.parametrize(
    "value",
    ['"kind:gap",area:memory', "kind:gap\narea:memory", 'kind:gap,"x'],
    ids=["quoted-field", "line-break", "bare-quote"],
)
def test_labels_a_value_gh_reads_differently_passes_unread(monkeypatch, capsys, value):
    """gh reads a -l value as ONE CSV record with Go's reader: a quote or a line
    break inside the value can split differently from a comma split, so the hook
    passes the create unread and the server flag is the backstop."""
    cmd = _create("-l", shlex.quote(value), _b(NEW_PROBLEM), labels=())
    assert _call(monkeypatch, capsys, cmd)[0] == 0


# -- the Evidence section and Cause line (#5345; spec R-40 to R-43) -------------

_NO_EVIDENCE = NEW_PROBLEM.replace(
    NEW_PROBLEM[NEW_PROBLEM.index("## Evidence") : NEW_PROBLEM.index("## Premise checks")], ""
)


def _filed(tmp_path, body: str) -> str:
    """``-F <file>``: an inline ``-b`` value holding a backtick is left unread."""
    return "-F " + shlex.quote(str(_file(tmp_path, body)))


def _with_evidence(*lines: str) -> str:
    return _NO_EVIDENCE.replace(
        "## Premise checks", "## Evidence\n" + "\n".join(lines) + "\n\n## Premise checks"
    )


def test_evidence_a_complete_body_without_it_is_blocked(monkeypatch, capsys, tmp_path):
    code, out, err = _call(monkeypatch, capsys, _create(_filed(tmp_path, _NO_EVIDENCE)))
    assert code == 2 and out == ""
    assert "BLOCKED (issue evidence)" in err and "no `## Evidence` section" in err
    assert "BLOCKED (issue premise check)" not in err  # nothing else is owed


def test_evidence_seen_no_alone_prints_the_tabling_call(monkeypatch, capsys, tmp_path):
    body = _with_evidence("Seen in operation: no")
    code, _, err = _call(monkeypatch, capsys, _create(_filed(tmp_path, body)))
    assert code == 2 and "below the filing bar" in err
    assert 'follow_up_create(' in err and 'work_state="deferred_cold"' in err and "dedup_key=" in err


@pytest.mark.parametrize(
    "lines",
    [
        ("Seen in operation: a CI run on main",),
        ("Seen in operation: no", "Reachable because: every heredoc-body filing reaches it"),
        ("Seen in operation: no", "Exempt: owner"),
        ("Seen in operation: no", "Exempt: security"),
    ],
)
def test_evidence_each_valid_form_passes(monkeypatch, capsys, tmp_path, lines):
    body = _with_evidence(*lines)
    assert _call(monkeypatch, capsys, _create(_filed(tmp_path, body)))[0] == 0


@pytest.mark.parametrize("labels", [["kind:defect"], ["bug"], ["Bug"]])
def test_evidence_a_defect_label_owes_a_cause_line(monkeypatch, capsys, tmp_path, labels):
    body = _with_evidence("Seen in operation: a CI run on main")
    rest = ["area:memory", "source:session", "priority:normal"]
    labelled = rest + labels + ([] if "kind:defect" in labels else ["kind:defect"])
    code, _, err = _call(monkeypatch, capsys, _create(_filed(tmp_path, body), labels=labelled))
    assert code == 2 and "needs a `Cause:` line" in err
    fixed = _with_evidence("Seen in operation: a CI run on main", "Cause: confirmed: the log shows it")
    assert _call(
        monkeypatch, capsys, _create(_filed(tmp_path, fixed), labels=labelled)
    )[0] == 0


def test_evidence_a_dispatched_session_exits_early(monkeypatch, capsys, tmp_path):
    command = _create(_filed(tmp_path, _NO_EVIDENCE))
    assert _call(monkeypatch, capsys, command, dispatched=True)[0] == 0
    assert _call(monkeypatch, capsys, command)[0] == 2  # the control: it blocks in the foreground


def test_evidence_an_unread_body_is_not_judged_for_it(monkeypatch, capsys):
    """A body the hook cannot read passes this rule unread (the post-filing hook's
    advisory is the backstop); only the labels are judged."""
    code, _, err = _call(monkeypatch, capsys, _create("--body-file", "/nonexistent/x.md"))
    assert "BLOCKED (issue evidence)" not in err


@pytest.mark.parametrize(
    "body", ["missing", "partial", "complete", "no_evidence", "below_bar", "bugform"]
)
def test_evidence_the_hook_blocks_when_the_server_labels_or_the_rule_finds_a_problem(
    monkeypatch, capsys, tmp_path, body
):
    """Parity, restated for the Evidence rule, which only the hook applies: the hook
    refuses exactly when the server would label the issue OR ``issue_evidence``
    finds a problem."""
    text = {
        "missing": MISSING,
        "partial": NEW_PARTIAL,
        "complete": NEW_PROBLEM,
        "no_evidence": _NO_EVIDENCE,
        "below_bar": _with_evidence("Seen in operation: no"),
        "bugform": _bug_form_body(),
    }[body]
    issue = {"number": 1, "body": text, "labels": [], "created_at": "2999-01-01T00:00:00Z"}
    plan = gate.decide({"action": "opened", "issue": issue})
    labelled = {"premises-missing", gate.SUMMARY_LABEL, gate.SECTIONS_LABEL} & set(plan.add)
    hook._load()
    rule = bool(hook.issue_evidence.problems(text))
    code, _, err = _call(monkeypatch, capsys, _create(_filed(tmp_path, text)))
    assert (code == 2) == (bool(labelled) or rule), (body, plan.add, rule, err)
    assert ("BLOCKED (issue evidence)" in err) == rule


# -- area:gates advisory (owner, 2026-12-16): a NOTE, never a block ---------------

_GATE_BODY = NEW_PROBLEM.replace("`scripts/x.py`", "`scripts/hooks/git_push_guard.py`")
_GATES_LABELS = ("kind:gap", "area:gates", "source:session", "priority:normal")


def _advisory(out: str) -> str:
    return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""


def test_a_gate_file_outside_area_gates_gets_a_note_and_still_files(monkeypatch, capsys, tmp_path):
    command = _create("-F", str(_file(tmp_path, _GATE_BODY)))
    code, out, err = _call(monkeypatch, capsys, command)
    assert (code, err) == (0, "")
    note = _advisory(out)
    assert "NOTE (issue area)" in note and "scripts/hooks/git_push_guard.py" in note
    assert "area:gates" in note


def test_a_gate_file_under_area_gates_gets_no_note(monkeypatch, capsys, tmp_path):
    command = _create("-F", str(_file(tmp_path, _GATE_BODY)), labels=_GATES_LABELS)
    assert _call(monkeypatch, capsys, command) == (0, "", "")


def test_a_file_off_the_hook_surface_gets_no_note(monkeypatch, capsys, tmp_path):
    command = _create("-F", str(_file(tmp_path, NEW_PROBLEM)))
    assert _call(monkeypatch, capsys, command) == (0, "", "")


def test_a_gate_file_in_the_title_gets_a_note(monkeypatch, capsys, tmp_path):
    command = _create("-F", str(_file(tmp_path, NEW_PROBLEM)))
    command = command.replace("-t 'A title'", "-t 'scripts/review_state.py drifts'")
    code, out, err = _call(monkeypatch, capsys, command)
    assert (code, err) == (0, "") and "scripts/review_state.py" in _advisory(out)


def test_the_note_rides_along_with_a_block(monkeypatch, capsys, tmp_path):
    body = MISSING + " See scripts/hooks/git_push_guard.py."
    code, _, err = _call(monkeypatch, capsys, _create("-F", str(_file(tmp_path, body))))
    assert code == 2 and "NOTE (issue area)" in err
