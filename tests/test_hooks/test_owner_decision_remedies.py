"""Gate remedies name the owner's decision in words, never the override sigil's syntax.

The public CI merge-gate run prints the ``--check-pr`` remedies on every PR, and
override syntax printed there reads as a menu to any agent that sees it. So no
merge-gate or PR-open REMEDY prints the syntax of an owner-only sigil
(``_OWNER_ONLY_MERGE_SIGILS`` + ``_OWNER_ONLY_PR_OPEN_SIGILS``) on any surface. A
remedy names the decision per kind (``_OWNER_DECISIONS``) on a line of its own,
pointing to the skill whose list gives the syntax:

  * owner present (a terminal, an attended conversation, CI, the queue sweep):
    "<when>: get the owner's <label> (closing-session skill)."
  * no owner present (a dispatched session or a detached builder, ``_owner_absent``):
    "<when>: leave the PR for the owner; it needs their <label>."

What is checked is sigil SYNTAX, a '#' followed by the name, per the owner's ruling: a
bare name in prose ("the ci-override log row", a parse-table key) is allowed and is not
policed here.

What still spells a sigil, on purpose: a REFUSAL of a sigil the session typed, and a
NOTE printed only because the session typed one. Those are the allowlist below, keyed
by (enclosing function, exact literal, the formatted slot's expression or "") and
compared as a MULTISET, so a second copy of an allowed literal, a slot with another
expression, or a swap of an allowed literal for a remedy in the same function all fail.

The tests here:
  * the AST contract over both hook files (literal sigils, f-string slots quoted or
    not, ``%`` and ``.format`` slots, ``+`` concatenation), with a self-check that the
    scanner sees each shape;
  * drift: the decision table's keys are the owner-only constants, and each label sits
    beside its sigil in the skill that gives the syntax;
  * behaviour: ``--check-pr`` against every blocking kind, the merge arm (CI remedies
    and every other kind) and the PR-open refusals, in each presence form, scanned for
    every spelling;
  * bounding: each rendered remedy keeps its verb and label after ``_sanitize_gate_text``.

Network-free: the characterization corpus's seams and router, and the PR-open suite's
real-repository box.
"""

from __future__ import annotations

import ast
import collections
import importlib.util
import json
import re
from pathlib import Path

import pytest

from tests.test_hooks import test_merge_gate_characterization as ch
from tests.test_hooks import test_pr_open_review_gate as po
from tests.test_hooks import test_rework_gate as rw

# The corpus's autouse fixtures, re-exported so they apply here (as test_rework_gate does),
# and the PR-open suite's `box` fixture.
from tests.test_hooks.test_merge_gate_characterization import (  # noqa: F401
    _hermetic_pr_files,
    _pin_canonical_public_repo,
    _reset_merge_deadline,
)
from tests.test_hooks.test_pr_open_review_gate import box  # noqa: F401

G = ch._mod
HEAD = ch.HEAD
REPO = ch.REPO
ROOT = Path(__file__).resolve().parents[2]
GPG = ROOT / "scripts" / "hooks" / "git_push_guard.py"
PRG = ROOT / "scripts" / "hooks" / "pr_open_review_gate.py"
CLOSING = ROOT / ".claude" / "skills" / "closing-session" / "SKILL.md"
BUILD = ROOT / ".claude" / "skills" / "build-session" / "SKILL.md"

_ALL_SIGILS = tuple(G._OWNER_ONLY_MERGE_SIGILS) + tuple(G._OWNER_ONLY_PR_OPEN_SIGILS)
#: Every spelling of every owner-only sigil, built from the constants (never hand-copied),
#: longest first so a sigil that ends another is not matched short.
SIGIL_RX = re.compile(
    r"#\s*(" + "|".join(re.escape(s) for s in sorted(_ALL_SIGILS, key=len, reverse=True)) + r")\b"
)
#: A literal part whose end makes the next formatted value a sigil slot: a quoted or
#: backticked `#` (with or without a space), or a bare `# ` with its space. A bare `#`
#: glued to the value (`PR #{n}`, an issue number) is not one.
SLOT_RX = re.compile(r"(?:[`'\"]#\s*|#\s)$")
#: The same slot filled by `%` or `.format` instead of an f-string.
FORMAT_SLOT_RX = re.compile(r"(?:[`'\"]#\s*|#\s)(?:%(?:\([^)]*\))?[sr]|\{[^{}]*\})")
#: A left side ending in a quote or backtick, before a right side starting with `#`.
QUOTE_END_RX = re.compile(r"[`'\"]$")

PRESENT = "get the owner's "
ABSENT = "leave the PR for the owner; it needs their "

# Who is present, as the gate reads it (``_session_kind``). CI and the queue sweep
# carry no marker, so they are `terminal`.
_PRESENCE = {
    "terminal": {},
    "attended": {"GENESIS_CC_SESSION": "1", "GENESIS_SESSION_SUPERVISED": "1"},
    "dispatched": {"GENESIS_CC_SESSION": "1"},
    "builder": {"GENESIS_BUILDER_KEY": "x"},
}
_ABSENT_KINDS = {"dispatched", "builder"}


def _presence(monkeypatch, who: str) -> bool:
    """Set the session markers for *who*; True when that reads as no owner present."""
    for var, value in _PRESENCE[who].items():
        monkeypatch.setenv(var, value)
    return who in _ABSENT_KINDS


def _label(sigil: str) -> str:
    return G._OWNER_DECISIONS[sigil]


# ── the AST contract ─────────────────────────────────────────────────


def _scan(source: str) -> list[tuple[str, str, str]]:
    """Every string literal outside a docstring that spells an owner-only sigil, as
    ``(enclosing function, literal, slot expression or "")``, one entry per
    occurrence. Shapes: a literal (implicit adjacency is already one constant); an
    f-string part that spells one, or that ends in a sigil slot before a formatted
    value; a `%` or `.format` slot in a literal; and a `+` whose left side ends in a
    slot, whose sides join into a spelling, or whose quoted left meets a right side
    starting with `#`."""
    tree = ast.parse(source)
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstrings.add(id(first.value))
    parents: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent

    def where(node: ast.AST) -> str:
        names = []
        while id(node) in parents:
            node = parents[id(node)]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.append(node.name)
        return ".".join(reversed(names)) or "<module>"

    def edge(node: ast.AST, last: bool) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr) and node.values:
            part = node.values[-1 if last else 0]
            return part.value if isinstance(part, ast.Constant) else None
        return None

    hits: list[tuple[str, str, str]] = []
    in_fstring: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for i, part in enumerate(node.values):
                if not (isinstance(part, ast.Constant) and isinstance(part.value, str)):
                    continue
                in_fstring.add(id(part))
                after = node.values[i + 1] if i + 1 < len(node.values) else None
                if SIGIL_RX.search(part.value):
                    hits.append((where(node), part.value, ""))
                elif SLOT_RX.search(part.value) and isinstance(after, ast.FormattedValue):
                    hits.append((where(node), part.value, ast.unparse(after.value)))
                elif FORMAT_SLOT_RX.search(part.value):
                    # A `%`/`.format` slot inside an f-string, or in a literal that
                    # implicit adjacency joined onto one.
                    hits.append((where(node), part.value, "%"))
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = edge(node.left, last=True), edge(node.right, last=False)
            if left is None:
                continue
            if SLOT_RX.search(left):
                hits.append((where(node), left, ast.unparse(node.right)))
            elif right is not None and SIGIL_RX.search(left + right):
                hits.append((where(node), left, ""))
            elif QUOTE_END_RX.search(left) and (right or "").startswith("#"):
                hits.append((where(node), left, ast.unparse(node.right)))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
            and id(node) not in in_fstring
        ):
            if SIGIL_RX.search(node.value):
                hits.append((where(node), node.value, ""))
            elif FORMAT_SLOT_RX.search(node.value):
                hits.append((where(node), node.value, "%"))
    return hits


_NO_OWNER = "no owner is present in this session (a dispatched session or a detached builder)"
_CI_NOTE = ") — merging via # ci-override (consciously accepted)."
_FLOOR_WHY = f"'# floor-accept' records the owner's yes, and {_NO_OWNER}"

#: The literals allowed to spell a sigil, each printed only when the session TYPED it:
#: refusals of the typed sigil, NOTEs about a typed sigil, force-only paths, and the
#: merge-with line ``--check-pr --floor-accept <ids>`` prints after the owner's yes.
#: A list: an entry appears once per occurrence.
GPG_ALLOWED = [
    # The force arm's NOTE: a typed '# review-override' waived an unread scan.
    ("_check_inline_review_findings._waived_unread", " — '# review-override' waived ", ""),
    # Why a typed '# floor-accept' id did not clear its finding (no owner present).
    ("_check_inline_review_findings._floor_cleared", _FLOOR_WHY, ""),
    ("_check_inline_review_findings", _FLOOR_WHY, ""),
    # A typed '# floor-accept' id that waived nothing.
    ("_check_inline_review_findings", " — '# floor-accept' id ", ""),
    # The hook-surface bar, reached only with a typed '# stale-review-override'.
    (
        "_hook_surface_override_check",
        "'# stale-review-override' is NOT sufficient by itself here: PR #",
        "",
    ),
    # A typed '# substitute-review' that found no stand-in.
    (
        "_check_codex_reviewed_head",
        "\n'# substitute-review' could not be evaluated: the review list, or the "
        "PR's base-change history, was unreadable.",
        "",
    ),
    (
        "_check_codex_reviewed_head",
        "\n'# substitute-review' found no other reviewer's review at head ",
        "",
    ),
    # A typed '# cli-review' whose stand-in could not be evaluated, or did not stand in.
    (
        "_check_codex_reviewed_head",
        "\n'# cli-review' could not be evaluated: the PR head could not be read.",
        "",
    ),
    (
        "_cli_review_stand_in",
        "\n'# cli-review' could not be evaluated: the PR head read back malformed.",
        "",
    ),
    ("_cli_review_stand_in", "\n'# cli-review' did not stand in: ", ""),
    # The rework row under a typed '# rework-override' (force).
    ("_check_rework", "waived by # rework-override (logged)", ""),
    # The up-front refusal: names each sigil the command carried (`x` over the
    # owner-only sigils present on the command).
    ("_run_merge_and_push_gates", "'# ", "x"),
    # NOTEs: merging under a typed '# ci-override' (red/pending, then incomplete), and
    # with no CI at all.
    ("_run_merge_and_push_gates", _CI_NOTE, ""),
    ("_run_merge_and_push_gates", _CI_NOTE, ""),
    ("_run_merge_and_push_gates", " — merging via # ci-override (consciously accepted).", ""),
    # The substitute backstop refusal, and the NOTE when a typed one stands in.
    (
        "_run_merge_and_push_gates",
        " — '# substitute-review' records the owner's approval given in conversation, and "
        f"{_NO_OWNER} who could have given it. Codex has not reviewed head ",
        "",
    ),
    (
        "_run_merge_and_push_gates",
        " reviewed that exact head and stands in for Codex under '# substitute-review' (the "
        "owner's approval, given in conversation). Every other merge gate still applies.",
        "",
    ),
    # Both '# stale-review-override' and '# cli-review' typed on one merge; the
    # backstop refusal of a typed '# cli-review' with no owner present; and the NOTE
    # when a typed one stands in.
    (
        "_run_merge_and_push_gates",
        " — '# stale-review-override' and '# cli-review' were both given; use one route: "
        "with the stale override dropped, the CLI review at the head is checked and "
        "recorded.",
        "",
    ),
    (
        "_run_merge_and_push_gates",
        " — '# cli-review' records the owner's approval given in conversation, and "
        f"{_NO_OWNER} who could have given it. Codex has not reviewed head ",
        "",
    ),
    (
        "_run_merge_and_push_gates",
        ") and stands in for Codex under '# cli-review' (the owner's approval, given in "
        "conversation). Every other merge gate still applies.",
        "",
    ),
    # A typed '# floor-accept' in the wrong form.
    (
        "_run_merge_and_push_gates",
        " — '# floor-accept' needs the exact form floor-accept=<id>[,<id>] with no spaces; "
        "this one waives nothing.",
        "",
    ),
    # `--check-pr --floor-accept <ids>`: the session passed the ids after the owner's yes.
    ("check_pr_report", "  # floor-accept=", ""),
    # #5028b-2: a typed '# stale-review-override' whose freshness half did not stand,
    # and the NOTE when Codex's clean verdict on an earlier commit stood in.
    ("_stale_override_refusal", "\n'# stale-review-override' did not stand in: ", ""),
    (
        "_run_merge_and_push_gates",
        ", an earlier commit of this PR and its newest word here, stands under "
        "'# stale-review-override' (the owner's override, given in conversation). The "
        "merge is bound to this head; every other merge gate still applies.",
        "",
    ),
    # The same NOTE when the verdict names the head by its full id (owner ruling
    # 2026-12-14, #4828's shape).
    (
        "_run_merge_and_push_gates",
        " by its full commit id; the at-head check did not accept it, and it stands under "
        "'# stale-review-override' (the owner's override, given in conversation). The "
        "merge is bound to this head; every other merge gate still applies.",
        "",
    ),
]
#: The PR-open refusals of a typed `# pr-review-waived` / `# departure-approved`.
PRG_ALLOWED = [
    ("main", "BLOCKED: `# ", "SIGIL"),
    ("main", "BLOCKED: `# ", "DEPARTURE_SIGIL"),
]


def test_no_remedy_literal_spells_an_owner_only_sigil():
    """Every literal spelling a sigil is an allowed one, as often as it is allowed, and
    every allowed one is still there: a MULTISET, so a second copy of an allowed literal,
    a slot filled from another expression, or an allowed literal swapped for a remedy in
    the same function all fail."""
    assert collections.Counter(_scan(GPG.read_text())) == collections.Counter(GPG_ALLOWED)
    assert collections.Counter(_scan(PRG.read_text())) == collections.Counter(PRG_ALLOWED)


@pytest.mark.parametrize(
    "source",
    [
        "x = \"Retry, or append '# ci-override' to merge anyway.\"",
        'x = ("Retry, or append "\n     "\'# stale-review-override\' to merge.")',
        'S = "pr-review-waived"\nx = f"on their yes append `# {S}` to the create command"',
        'x = "append \'# " + "ci-override\'"',
        'x = "append \'#" + " floor-accept=1\'"',
        "def f():\n    return f\"{a}, or append '# floor-accept={ids}'\"",
        # The pre-PR audit's bypass probes:
        'x = f"or append # {s} to merge"',
        "x = \"or append '# %s' to merge\" % s",
        "x = \"or append '# {}' to merge\".format(s)",
        'x = "or append \'" + f"#{s}\'"',
        # A `%` slot in a literal joined onto an f-string by adjacency.
        'x = (f"PR #{n}: " "or append \'# %s\'") % s',
        # The parser splits on any whitespace after `#`, so two spaces still work.
        "x = \"or append '#  ci-override' to merge\"",
        "x = f\"or append '#  {s}' to merge\"",
        # Named slots filled by keyword.
        "x = \"or append '# {kind}' to merge\".format(kind=s)",
        'x = "or append \'# %(kind)s\' to merge" % {"kind": s}',
    ],
    ids=[
        "literal",
        "implicit-join",
        "fstring-slot",
        "concat-slot",
        "concat-join",
        "fstring-literal",
        "unquoted-slot",
        "percent-slot",
        "format-slot",
        "nospace-concat-slot",
        "percent-slot-joined-to-fstring",
        "two-space-literal",
        "two-space-slot",
        "named-format-slot",
        "named-percent-slot",
    ],
)
def test_the_scanner_sees_every_shape(source):
    assert _scan(source), source


def test_a_second_copy_of_an_allowed_literal_is_counted():
    """The audit's dedup probe: a remedy reusing the refusal's own slot literal in the
    same function. A set saw one entry, equal to the allowed one; a multiset sees two."""
    src = (
        "def _run_merge_and_push_gates(s):\n"
        "    x = f\"'# {x}'\"\n"
        '    return "Retry, or append " + f"\'# {x}\' to merge anyway."\n'
    )
    found = collections.Counter(_scan(src))
    assert found[("_run_merge_and_push_gates", "'# ", "x")] == 2
    assert found != collections.Counter([("_run_merge_and_push_gates", "'# ", "x")])


def test_an_issue_number_is_not_a_slot():
    """CONTROL: `PR #{n}` is an issue reference, not a sigil slot."""
    assert _scan('x = f"NOTE: PR #{pr_num} — blocked"') == []


def test_the_scanner_skips_docstrings_and_comments():
    src = (
        'def f():\n    """Under \'# ci-override\' this waives."""\n'
        "    # append '# ci-override'\n    return 1\n"
    )
    assert _scan(src) == []


# ── drift ────────────────────────────────────────────────────────────


def test_every_owner_only_merge_sigil_has_a_decision_label():
    assert set(G._OWNER_DECISIONS) == set(G._OWNER_ONLY_MERGE_SIGILS)
    assert all(label.strip() for label in G._OWNER_DECISIONS.values())


def _words(label: str) -> str:
    """*label* as a pattern that matches across a Markdown line wrap."""
    return r"\s+".join(re.escape(word) for word in label.split())


def _owners_call_list() -> str:
    text = CLOSING.read_text()
    start = text.index("**Always the owner's call")
    return text[start : text.index("Authorization never carries over", start)]


@pytest.mark.parametrize("sigil", G._OWNER_ONLY_MERGE_SIGILS)
def test_the_closing_session_list_gives_each_sigil_beside_its_label(sigil):
    """The gate names the decision; this list is where its syntax lives."""
    pattern = rf"`# {re.escape(sigil)}(?:=[^`]*)?`\s+\({_words(_label(sigil))}\)"
    assert re.search(pattern, _owners_call_list()), (sigil, _label(sigil))


def _prg():
    spec = importlib.util.spec_from_file_location("prg_owner_decisions", PRG)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_owner_only_pr_open_sigil_has_a_decision_label_in_build_session():
    prg = _prg()
    assert set(prg._OWNER_DECISIONS) == set(G._OWNER_ONLY_PR_OPEN_SIGILS)
    text = BUILD.read_text()
    for sigil, label in prg._OWNER_DECISIONS.items():
        assert re.search(rf"`# {re.escape(sigil)}`\s+\(the\s+{_words(label)}\)", text), sigil


# ── the decision line ────────────────────────────────────────────────


@pytest.mark.parametrize("who", list(_PRESENCE))
@pytest.mark.parametrize("sigil", G._OWNER_ONLY_MERGE_SIGILS)
def test_the_decision_line_names_the_decision_last(monkeypatch, who, sigil):
    absent = _presence(monkeypatch, who)
    line = G._owner_decision_line(sigil, "To merge anyway")
    assert "\n" not in line and not SIGIL_RX.search(line)
    if absent:
        assert line == f"To merge anyway: {ABSENT}{_label(sigil)}."
    else:
        assert line == f"To merge anyway: {PRESENT}{_label(sigil)} (closing-session skill)."


# ── behaviour: --check-pr against every blocking kind ────────────────

_STALE = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
#: Six P2s: the standard lane's threshold is 2.0 at 0.5 each.
_P2_LINES = "\n".join(
    json.dumps(
        {
            "id": 200 + i,
            "reply_to": None,
            "login": "chatgpt-codex-connector[bot]",
            "type": "Bot",
            "body": f"![P2 Badge](x) minor nit {i}",
        }
    )
    for i in range(6)
)
#: A long but realistic base branch, so the bounding sees a long first line.
_LONG_BASE = "stacked/owner-clause-messages-follow-up-for-the-substitute-review-wording"


def _seed(monkeypatch, kind: str) -> str:
    """Seed the corpus's seams so exactly *kind* blocks; returns the PR number."""
    pr = "100"
    inline = review = ""
    reviews = ch._reviews_jsonl(HEAD)
    base, head, scheduled = "main", HEAD, ch._scheduled_marker(HEAD)
    if kind == "stale-codex":
        reviews = ch._reviews_jsonl(_STALE)
    elif kind == "no-codex":
        reviews = ""
    elif kind == "p2-score":
        inline = _P2_LINES
    elif kind == "floor":
        inline = ch._INLINE_P1_LINE
    elif kind == "review-body":
        review = ch._REVIEW_BODY_P1
    elif kind == "scheduled-missing":
        scheduled = ""
    elif kind == "base-mismatch":
        base = _LONG_BASE
    elif kind == "base-unreadable":
        base = ""
    elif kind == "hook-tree-broken":
        monkeypatch.setattr(G, "_REVIEW_FINDINGS_ERROR", "ImportError: review_findings is broken")
    elif kind == "head-unreadable":
        head = ""
    elif kind == "rework":
        pr = "20"
        rw._seed_merge(monkeypatch, acks=[])
        monkeypatch.setenv("_TEST_GH_PR_BODY", rw._BODY)
        monkeypatch.setenv("_TEST_GH_PR_CREATED_AT", rw.CREATED)
    monkeypatch.setenv("_TEST_GH_HEAD_SHA", head)
    monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", reviews)
    monkeypatch.setenv("_TEST_GH_CI_ROLLUP", ch._ci())
    monkeypatch.setenv("_TEST_GH_BASE_REF", base)
    monkeypatch.setenv("_TEST_GH_DEFAULT_BRANCH", "main")
    monkeypatch.setenv("_TEST_GH_CODEX_COMMENTS", "")
    monkeypatch.setenv("_TEST_GH_SCHEDULED_COMMENTS", scheduled)
    monkeypatch.setattr(G.subprocess, "run", ch._router(inline_lines=inline, review_lines=review))
    return pr


#: Each blocking kind and the decisions its remedy must name.
_KINDS = {
    "stale-codex": ("stale-review-override", "substitute-review"),
    "no-codex": ("stale-review-override", "substitute-review"),
    "p2-score": ("review-override",),
    "floor": ("floor-accept",),
    "review-body": ("review-override",),
    "scheduled-missing": ("scheduled-review-override",),
    "base-mismatch": ("stale-review-override",),
    "base-unreadable": ("stale-review-override",),
    # A broken hook tree or an unreadable head is answered by a retry: the stale
    # override cannot stand without a head to judge (#5028b-2), so it is not offered.
    "hook-tree-broken": ("review-override",),
    "head-unreadable": ("scheduled-review-override",),
    "rework": ("rework-override",),
}


def _assert_names_decisions(text: str, sigils, absent: bool) -> None:
    assert not SIGIL_RX.search(text), SIGIL_RX.search(text).group(0) + "\n" + text
    for sigil in sigils:
        if absent:
            assert f"{ABSENT}{_label(sigil)}." in text, (sigil, text)
        else:
            assert f"{PRESENT}{_label(sigil)} (closing-session skill)." in text, (sigil, text)
    assert (PRESENT in text) is not absent, text
    assert (ABSENT in text) is absent, text


@pytest.mark.parametrize("who", list(_PRESENCE))
@pytest.mark.parametrize("kind", list(_KINDS))
def test_check_pr_names_the_decision_and_never_the_sigil(monkeypatch, capsys, kind, who):
    """The report is what CI prints on every PR. Each line it prints went through
    ``_sanitize_gate_text``, so finding the whole decision line here is also the
    bounding check for these sites."""
    absent = _presence(monkeypatch, who)
    pr = _seed(monkeypatch, kind)
    rc = G.check_pr_report(pr, repo=REPO)
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert rc == 1, text
    _assert_names_decisions(text, _KINDS[kind], absent)


#: The merge arm's CI remedies, each with the rollup that blocks it.
_CI_KINDS = {
    "ci-red": ch._ci("FAILURE"),
    "ci-absent": "[]",
    "ci-incomplete": json.dumps(
        [{"name": "scan", "workflowName": "CodeQL", "conclusion": "SUCCESS", "status": "COMPLETED"}]
    ),
}


@pytest.mark.parametrize("who", list(_PRESENCE))
@pytest.mark.parametrize("kind", list(_CI_KINDS))
def test_the_merge_arm_ci_remedy_names_the_decision(monkeypatch, capsys, kind, who):
    """Every presence form: only a TYPED owner-only sigil is refused up front, so with
    no owner present the merge arm still reaches the CI block and prints the absent
    form of the remedy."""
    absent = _presence(monkeypatch, who)
    rc = ch._run(monkeypatch, ch._merge_cmd(), ci=_CI_KINDS[kind])
    err = capsys.readouterr().err
    assert rc == 2, err
    _assert_names_decisions(G._sanitize_gate_text(err), ("ci-override",), absent=absent)


#: The decision the merge arm names for each kind: the first gate that blocks speaks.
_MERGE_ARM_DECISION = {
    "stale-codex": "stale-review-override",
    "no-codex": "stale-review-override",
    "p2-score": "review-override",
    "floor": "floor-accept",
    "review-body": "review-override",
    "scheduled-missing": "scheduled-review-override",
    "base-mismatch": "stale-review-override",
    "base-unreadable": "stale-review-override",
    # The core's own head-unreadable block offers no decision since #5028b-2 (the
    # stale override needs a head to judge); the wrapper's substitute line remains.
    "head-unreadable": "substitute-review",
    "rework": "rework-override",
}


@pytest.mark.parametrize("who", list(_PRESENCE))
@pytest.mark.parametrize("kind", list(_MERGE_ARM_DECISION))
def test_the_merge_arm_names_the_decision_for_every_kind(monkeypatch, capsys, kind, who):
    """The enforcement arm prints the same remedies unbounded (``_defang_gate_text``);
    the first gate that blocks speaks, so that kind's own decision must be there, in
    the form for who is present."""
    absent = _presence(monkeypatch, who)
    pr = _seed(monkeypatch, kind)
    kwargs = {"pr_body": rw._BODY, "created_at": rw.CREATED} if kind == "rework" else {}
    router = G.subprocess.run
    rc = ch._run(
        monkeypatch,
        ch._merge_cmd(pr=pr),
        head=G.os.environ["_TEST_GH_HEAD_SHA"],
        reviews=G.os.environ["_TEST_GH_CODEX_REVIEWS"],
        base=G.os.environ["_TEST_GH_BASE_REF"],
        scheduled=G.os.environ["_TEST_GH_SCHEDULED_COMMENTS"],
        router=router,
        **kwargs,
    )
    err = capsys.readouterr().err
    assert rc == 2, err
    _assert_names_decisions(err, (_MERGE_ARM_DECISION[kind],), absent=absent)


# ── behaviour: the PR-open refusals ──────────────────────────────────

_PR_OPEN_SPELLINGS = re.compile(r"#\s?(pr-review-waived|departure-approved)\b")


@pytest.mark.parametrize("absent", [False, True], ids=["owner-present", "owner-absent"])
def test_the_pr_open_builders_name_the_decision(absent):
    """Every branch of the three builders, both presence forms."""
    prg = _prg()
    texts = [
        prg._refusal("feat/x", None, None, owner_absent=absent),
        prg._refusal("feat/x", "the records could not be read", None, owner_absent=absent),
        prg._unverified_refusal("feat/x", [], owner_absent=absent),
        prg._departure_refusal("feat/x", ["Contradicts: R-1"], None, owner_absent=absent),
        prg._departure_refusal("x", ["Contradicts: R-1"], prg._NO_CHECKOUT, owner_absent=absent),
    ]
    for text in texts:
        assert not _PR_OPEN_SPELLINGS.search(text), text
        assert not SIGIL_RX.search(text), text
        if absent:
            assert "ask the owner" not in text.lower(), text
            assert "no owner is present in this session" in text.lower(), text
        else:
            assert "build-session skill" in text, text
    if not absent:
        assert "the owner's PR-review waiver" in texts[0]
        assert "the owner's PR-review waiver" in texts[2] and "spec-departure approval" in texts[2]
        assert "the owner's spec-departure approval" in texts[3]
        assert "the owner's spec-departure approval" in texts[4]
    else:
        assert "run a reviewer agent, then retry." in texts[0]
        # A reason (unreadable records, a spent budget): a review may exist, so retry.
        assert texts[1].endswith(": retry.") and "reviewer agent" not in texts[1]
        assert "Retry" in texts[2]
        assert "genesis-architect" in texts[3]


@pytest.mark.parametrize("who", ["terminal", "builder"])
def test_the_pr_open_hook_never_prints_the_syntax_on_its_own_remedy(box, monkeypatch, who):  # noqa: F811
    """End to end through the hook: an unreviewed create, and a create whose spec-named
    review ended CONTRADICTS. Neither command carries a sigil, so neither refusal may
    spell one."""
    absent = _presence(monkeypatch, who)
    done = po._run(box)
    assert done.returncode == 2, done.stderr
    assert not _PR_OPEN_SPELLINGS.search(done.stderr), done.stderr
    assert ("PR-review waiver" in done.stderr) is not absent, done.stderr
    po._agent(box, prompt=po.NAMED, text=po.CONTRA)
    done = po._srun(box)
    assert done.returncode == 2, done.stderr
    assert not _PR_OPEN_SPELLINGS.search(done.stderr), done.stderr
    assert ("spec-departure approval" in done.stderr) is not absent, done.stderr


# ── bounding: sites the report rows above do not reach ───────────────


def _direct_sites(monkeypatch) -> list[tuple[str, str, str]]:
    """``(site, message, sigil)`` for remedies reached by calling the gate directly."""
    monkeypatch.setattr(G.subprocess, "run", ch._router())
    monkeypatch.setenv("_TEST_GH_CODEX_COMMENTS", "")
    sites = []
    monkeypatch.setenv("_TEST_GH_HEAD_SHA", "")
    sites.append(
        (
            "sched-head",
            G._check_scheduled_claude_reviewed_head("100", None, REPO),
            "scheduled-review-override",
        )
    )
    monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
    monkeypatch.setattr(G, "_scheduled_review_marker_scan", lambda *a, **k: None)
    sites.append(
        (
            "sched-scan",
            G._check_scheduled_claude_reviewed_head("100", HEAD, REPO),
            "scheduled-review-override",
        )
    )
    monkeypatch.setattr(G, "_REVIEW_FINDINGS_ERROR", "ImportError: " + "x" * 150)
    sites.append(("tree-logins", G._enforced_logins_or_block()[1], "review-override"))

    # The core's head-unreadable and broken-tree blocks name no decision since
    # #5028b-2 (a retry answers them); `test_..._retry_not_a_decision` covers them.
    # The stale override's refusal is a direct site: its routes must survive bounding.
    # Its first line names the sigil the session typed (allowlisted), so only the
    # route lines are checked here.
    def routes(base_default):
        text = G._stale_override_refusal({"reason": "x" * 250}, base_default)
        return "\n".join(
            ln for ln in text.split("\n") if not ln.startswith("'# stale-review-override'")
        )

    sites.append(("stale-refusal-substitute", routes(True), "substitute-review"))
    sites.append(("stale-refusal-cli", routes(None), "cli-review"))
    sites.append(("stale-refusal-stacked", routes(False), "substitute-review"))
    return sites


@pytest.mark.parametrize("who", ["terminal", "builder"])
def test_every_direct_site_keeps_its_decision_after_bounding(monkeypatch, who):
    absent = _presence(monkeypatch, who)
    for site, msg, sigil in _direct_sites(monkeypatch):
        bounded = G._sanitize_gate_text(msg)
        assert not SIGIL_RX.search(bounded), (site, bounded)
        want = (
            f"{ABSENT}{_label(sigil)}."
            if absent
            else f"{PRESENT}{_label(sigil)} (closing-session skill)."
        )
        assert want in bounded, (site, bounded)


@pytest.mark.parametrize("who", list(_PRESENCE))
def test_the_clean_signal_note_offers_the_owner_only_when_present(monkeypatch, who):
    """A permanently refused clean signal says what CAN clear the block. With no owner
    present the owner's decisions are not an open route, so the note does not offer
    them; the decision lines below it say to leave the PR for the owner."""
    absent = _presence(monkeypatch, who)

    def refused(pr_num, head, repo=None, why=None, **kw):
        why.update(signal="comment", reason="its history moved", permanent=True)
        return None

    monkeypatch.setattr(G, "_codex_clean_signal_at_head", refused)
    monkeypatch.setattr(G.subprocess, "run", ch._router())
    monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
    monkeypatch.setenv("_TEST_GH_CODEX_REVIEWS", "")
    msg = G._check_codex_reviewed_head_core("100", repo=REPO)[1]
    note = next(ln for ln in msg.split("\n") if ln.startswith("NOTE: Codex's clean comment"))
    assert "cannot clear this block" in note, note
    # The stale override cannot clear a permanently refused clean signal at the head
    # (#5028b-2), so the routes offered are the two stand-ins.
    offered = "the owner's substitute-review approval or CLI-review approval" in note
    assert offered is not absent, note
    if absent:
        assert note.endswith("; otherwise the PR waits for the owner."), note
