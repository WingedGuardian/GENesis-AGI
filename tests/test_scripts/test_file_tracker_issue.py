"""Tests for scripts/file_tracker_issue.py.

Every test here corresponds to a defect a cross-model reviewer found in the
PROSE version of this procedure across three rounds. The point of moving it into
a script was that these become checkable; the point of these tests is that the
class cannot come back silently.

No network, no `gh`, no live repo — the runner is injected.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "file_tracker_issue.py"
_spec = importlib.util.spec_from_file_location("file_tracker_issue", _SCRIPT)
assert _spec and _spec.loader
fti = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fti)



class _PathWithFailingMkdir(Path):
    """Scoped stand-in: only THIS class fails, not pathlib.Path process-wide."""

    def mkdir(self, *a, **k):
        raise OSError("read-only file system")


def _proc(
    stdout: str = "", returncode: int = 0, stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _runner(responses: dict[str, subprocess.CompletedProcess[str]], calls: list | None = None):
    """Dispatch on a distinctive substring of the argv, recording every call."""

    def run(argv):
        if calls is not None:
            calls.append(list(argv))
        joined = " ".join(argv)
        for key, resp in responses.items():
            if key in joined:
                return resp
        raise AssertionError(f"unexpected command: {joined}")

    return run


#: A SYNTHETIC fingerprint list. Never this install's real one: a test fixture
#: is tracked, public, and permanent, so real hostnames or subnets in it are the
#: leak the scanner exists to prevent.
_SYNTHETIC_FINGERPRINTS = "# synthetic test fingerprints\nexample-fixture-host\n"


@pytest.fixture(autouse=True)
def synthetic_fingerprints(tmp_path_factory, monkeypatch):
    """Point the privacy scan at a fingerprint file that EXISTS.

    ``scan_prose`` fails CLOSED when the fingerprint list is missing — correct,
    because an issue is a terminal egress surface with no CI backstop. But
    ``~/.genesis/release-fingerprints.txt`` is written by bootstrap, and a
    GitHub runner has no such file, so without this every test that reaches the
    scan would fail on CI while passing on a developer box.

    MEASURED 2026-09-16 when the scan was wired in: 13 of 60 tests in this
    module passed locally and failed under an empty HOME. The env var is
    inherited, so this covers the subprocess tests as well as the in-process
    ones. ``test_a_missing_fingerprint_file_refuses`` opts out to pin the
    fail-closed direction itself.
    """
    path = tmp_path_factory.mktemp("fingerprints") / "release-fingerprints.txt"
    path.write_text(_SYNTHETIC_FINGERPRINTS, encoding="utf-8")
    monkeypatch.setenv("GENESIS_RELEASE_FINGERPRINTS", str(path))


@pytest.fixture(autouse=True)
def private_home(tmp_path_factory, monkeypatch):
    """The tracker lock (``~/.genesis/locks``) and the issue-body snapshot
    (``~/tmp``) both resolve ``Path.home()`` at call time: a private HOME keeps
    both off the live install, with the real lock function and its contract."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))


# --- round 3: the permission check resolved the FORK and reported ADMIN -------


def test_fork_resolves_to_parent_not_the_fork():
    """A fork clone must target the upstream tracker, never the operator's fork."""

    def run(argv):
        if "Upstream/Proj" in " ".join(argv):
            return _proc(
                json.dumps(
                    {"isFork": False, "nameWithOwner": "Upstream/Proj", "parent": None}
                )
            )
        return _proc(
            json.dumps(
                {
                    "isFork": True,
                    "nameWithOwner": "downstream/Proj",
                    "parent": {"owner": {"login": "Upstream"}, "name": "Proj"},
                }
            )
        )

    assert fti.resolve_tracker(run) == "Upstream/Proj"


def test_fork_without_resolvable_parent_refuses():
    run = _runner(
        {"isFork": _proc(json.dumps({"isFork": True, "nameWithOwner": "alice/x", "parent": None}))}
    )
    with pytest.raises(fti.Refused, match="parent could not be resolved"):
        fti.resolve_tracker(run)


def test_non_fork_uses_current_repo():
    run = _runner(
        {
            "isFork": _proc(
                json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None})
            )
        }
    )
    assert fti.resolve_tracker(run) == "Org/Repo"


# --- round 2: identity was checked instead of PERMISSION ---------------------


@pytest.mark.parametrize("perm", ["WRITE", "MAINTAIN", "ADMIN"])
def test_write_permissions_accepted(perm):
    run = _runner({"viewerPermission": _proc(json.dumps({"viewerPermission": perm}))})
    assert fti.check_permission("Org/Repo", run) == perm


@pytest.mark.parametrize("perm", ["READ", "TRIAGE", None])
def test_insufficient_permission_refuses(perm):
    """GitHub silently DROPS labels without push access — so this must fail closed."""
    run = _runner({"viewerPermission": _proc(json.dumps({"viewerPermission": perm}))})
    with pytest.raises(fti.Refused, match="no write access"):
        fti.check_permission("Org/Repo", run)


def test_permission_is_checked_on_the_resolved_slug_not_the_cwd():
    """The slug must be passed EXPLICITLY — a bare `gh repo view` reads the cwd."""
    calls: list = []
    run = _runner({"viewerPermission": _proc(json.dumps({"viewerPermission": "ADMIN"}))}, calls)
    fti.check_permission("Upstream/Proj", run)
    assert "Upstream/Proj" in calls[0]


# --- round 3: `--search` parsed query syntax inside a title ------------------


def test_duplicate_check_does_not_use_search():
    """A title containing `repo:`/`is:` must be compared, not interpreted."""
    calls: list = []
    run = _runner({"gh api": _proc('{"number":5,"title":"unrelated"}')}, calls)
    fti.find_duplicate("Org/Repo", "fix repo: parsing in is: handler", run)
    assert "--search" not in " ".join(calls[0])


def test_exact_title_match_is_found_and_near_miss_is_not():
    listing = (
        json.dumps({"number": 11, "title": "Fix   the   PARSER  "})
        + "\n"
        + json.dumps({"number": 12, "title": "Fix the parser eventually"})
    )
    run = _runner({"gh api": _proc(listing)})
    assert fti.find_duplicate("Org/Repo", "fix the parser", run) == 11
    assert fti.find_duplicate("Org/Repo", "totally different title", run) is None


def test_failed_duplicate_lookup_refuses_rather_than_assuming_none():
    """A failed lookup is not evidence of no duplicate."""
    run = _runner({"gh api": _proc(returncode=1, stderr="network down")})
    with pytest.raises(fti.Refused, match="Refusing to file"):
        fti.find_duplicate("Org/Repo", "anything", run)


# --- round 3: area:docs / area:infra do not exist and make `gh` fail ---------


_AXES = ("kind:defect", "area:memory", "source:session", "priority:normal")


def test_plausible_but_nonexistent_area_labels_are_rejected():
    """The routing rule says 'docs, infra' — so these are what an agent reaches for.
    (`area:tooling` was on this list until config/issue_labels.yaml added it.)"""
    for bogus in ("area:docs", "area:infra"):
        with pytest.raises(fti.Refused, match="area: not an allowed value"):
            fti.validate_labels("kind:defect", bogus, "source:session", "priority:normal", "help wanted")


def test_bad_difficulty_label_rejected_and_good_set_accepted():
    with pytest.raises(fti.Refused, match="not a real difficulty"):
        fti.validate_labels(*_AXES, "easy")
    assert fti.validate_labels(*_AXES, "help wanted") == [*_AXES, "help wanted"]


@pytest.mark.parametrize("missing", range(4))
def test_each_required_axis_is_refused_when_absent(missing):
    given = [None if i == missing else v for i, v in enumerate(_AXES)]
    axis = _AXES[missing].split(":")[0]
    with pytest.raises(fti.Refused, match=f"{axis}: missing"):
        fti.validate_labels(*given, "help wanted")


def test_labels_are_sent_in_the_files_spelling():
    got = fti.validate_labels(" Kind:Defect", "AREA:memory", "source:Session", "priority:LOW",
                              "help wanted")
    assert got == ["kind:defect", "area:memory", "source:session", "priority:low", "help wanted"]


def test_two_labels_on_one_axis_are_refused():
    with pytest.raises(fti.Refused, match="kind: not an allowed value"):
        fti.validate_labels("kind:defect,kind:docs", *_AXES[1:], "help wanted")


def test_a_validator_filing_is_source_validation():
    got = fti.validate_labels("kind:defect", "area:memory", None, "priority:low", "help wanted",
                              validation=True)
    assert got == ["kind:defect", "area:memory", "source:validation", "priority:low", "help wanted"]
    with pytest.raises(fti.Refused, match="a validator filing is source:validation"):
        fti.validate_labels(*_AXES, "help wanted", validation=True)


def test_an_unreadable_label_file_refuses(monkeypatch):
    monkeypatch.syspath_prepend(str(_SCRIPT.parent))
    import issue_labels  # noqa: PLC0415 - the same module validate_labels imports

    def broken(*_a, **_k):
        raise issue_labels.LabelConfigError("gone")

    monkeypatch.setattr(issue_labels, "load", broken)
    with pytest.raises(fti.Refused, match="required-label file could not be read"):
        fti.validate_labels(*_AXES, "help wanted")


def test_issue_creation_requires_every_axis_but_source_with_a_validator(tmp_path, capsys):
    t, b = tmp_path / "t.txt", tmp_path / "b.md"
    t.write_text("x"), b.write_text("y")
    with pytest.raises(SystemExit):
        fti.main(["--title-file", str(t), "--body-file", str(b), "--area", "area:memory",
                  "--difficulty", "help wanted"], lambda argv: None)
    assert "--kind" in capsys.readouterr().err


def test_label_sets_match_the_canonical_server_side_sets(monkeypatch):
    """Drift-lock: these mirror contributor_issue.py, which enforces them fail-closed.

    A mirror that silently drifts is worse than no mirror — this asserts the WHOLE
    set both ways, not membership of the few labels we happened to think of.
    """
    src = (
        Path(__file__).resolve().parents[2] / "src/genesis/mcp/health/contributor_issue.py"
    ).read_text()
    ns: dict = {"frozenset": frozenset}
    for name in ("_AREA_LABELS", "_ENV_DIFFICULTY_LABELS"):
        start = src.index(f"{name} = frozenset")
        end = src.index(")", src.index("}", start)) + 1
        exec(compile(src[start:end], "<canonical>", "exec"), ns)  # noqa: S102
    monkeypatch.syspath_prepend(str(_SCRIPT.parent))
    import issue_labels  # noqa: PLC0415

    assert ns["_AREA_LABELS"] == set(issue_labels.load().values["area"])
    assert ns["_ENV_DIFFICULTY_LABELS"] == fti.DIFFICULTY_LABELS


# -- waiting work is not invited (owner rulings 2026-12-12 and 2026-12-13) -------

_GATED = ("kind:gap", "kind:hardening", "kind:tracking")


@pytest.mark.parametrize("kind", _GATED)
def test_a_gated_kind_defaults_to_maintainers_only(kind):
    got = fti.validate_labels(kind, *_AXES[1:], None)
    assert got == [kind, *_AXES[1:], "maintainers-only"]


@pytest.mark.parametrize("kind", [*_GATED, "Kind:Gap"])
@pytest.mark.parametrize("invite", sorted(fti.INVITATION_LABELS))
def test_a_gated_kind_refuses_an_invitation(kind, invite):
    with pytest.raises(fti.Refused, match="waits on a maintainer's design"):
        fti.validate_labels(kind, *_AXES[1:], invite)


def test_the_refusal_names_the_hold_that_outranks_design_decided():
    """CodeRabbit on #5769: rule 5 strips an invitation beside `proposal`, which the
    gate derives from answer 2, even when design-decided is set."""
    with pytest.raises(fti.Refused) as err:
        fti.validate_labels("kind:gap", *_AXES[1:], "help wanted")
    assert "removes maintainers-only" in str(err.value)
    assert "Stated: nowhere" in str(err.value)
    assert "beside any hold label" in str(err.value)


def test_a_gated_kind_accepts_maintainers_only_explicitly():
    got = fti.validate_labels("kind:gap", *_AXES[1:], "maintainers-only")
    assert got[-1] == "maintainers-only"


@pytest.mark.parametrize("kind", ["kind:defect", "kind:docs"])
def test_another_kind_keeps_its_invitation_and_must_name_a_difficulty(kind):
    assert fti.validate_labels(kind, *_AXES[1:], "help wanted")[-1] == "help wanted"
    with pytest.raises(fti.Refused, match="--difficulty is required"):
        fti.validate_labels(kind, *_AXES[1:], None)


def test_the_invitation_set_is_every_difficulty_but_maintainers_only():
    assert {"maintainers-only"} == fti.DIFFICULTY_LABELS - fti.INVITATION_LABELS


def test_the_gated_and_invitable_kinds_cover_the_kind_axis(monkeypatch):
    """A new kind in config/issue_labels.yaml must be classed in both rules, or the
    session filer would let it invite while the runtime lane refused it."""
    from genesis import issue_invitations as inv  # noqa: PLC0415

    monkeypatch.syspath_prepend(str(_SCRIPT.parent))
    import issue_labels  # noqa: PLC0415

    kinds = set(issue_labels.load().values["kind"])
    assert kinds == inv.DESIGN_KINDS | inv.INVITABLE_KINDS
    assert not inv.DESIGN_KINDS & inv.INVITABLE_KINDS


@pytest.mark.parametrize(
    ("labels", "refused"),
    [
        (["help wanted", "kind:defect"], False),
        (["Help Wanted", "Kind:Docs"], False),
        (["maintainers-only", "kind:gap"], False),
        (["area:memory"], False),
        (["help wanted"], True),
        (["help wanted", "kind:gap"], True),
        (["help wanted", "kind:defect", "kind:tracking"], True),
        (["maintainers-only", "design-decided"], True),
        (["area:runtime", "maintainers-only", "kind:gap,help wanted"], True),
        (["maintainers-only,design-decided"], True),
        (["area:runtime", "kind:defect", "maintainers-only", "help wanted"], True),
        (["kind:docs", "Blocked", "good first issue"], True),
        (["kind:defect", "premises-missing", "needs-genesis-instance"], True),
        (["kind:defect", "parked"], False),
    ],
)
def test_invitation_refusal_unit(labels, refused):
    from genesis.issue_invitations import invitation_refusal  # noqa: PLC0415

    assert (invitation_refusal(labels) is not None) is refused


def test_the_session_and_runtime_rules_name_the_same_labels():
    """Drift-lock against the runtime lane's rule (genesis.issue_invitations)."""
    from genesis import issue_invitations as inv  # noqa: PLC0415

    assert inv.INVITATION_LABELS == fti.INVITATION_LABELS
    assert inv.DESIGN_KINDS == fti.DESIGN_KINDS
    assert inv.WAITING_LABEL == fti.WAITING_DIFFICULTY


def test_the_runtime_rule_names_the_premise_gates_labels():
    """Drift-lock against the server side (scripts/premise_gate.py rule 5): a label the
    gate holds on or counts as an invitation, and the runtime lanes do not, would let a
    proposal through that the gate then strips in public (PR #5769 round 3)."""
    from genesis import issue_invitations as inv  # noqa: PLC0415

    sys.path.insert(0, str(Path(fti.__file__).resolve().parent))
    import premise_gate as pg  # noqa: PLC0415

    assert frozenset(pg.HOLD_LABELS) == inv.HOLD_LABELS
    assert frozenset(pg.INVITE_LABELS) == inv.INVITATION_LABELS
    assert frozenset(pg.DESIGN_KINDS) == inv.DESIGN_KINDS
    assert inv.DESIGN_LABEL == pg.DESIGN_LABEL
    assert inv.WAITING_LABEL == pg.MAINTAINERS_ONLY_LABEL
    assert frozenset(pg.MAINTAINER_AREAS) == inv.MAINTAINER_AREAS == fti.MAINTAINER_AREAS


def test_the_maintainer_areas_are_real_area_labels():
    """A renamed or misspelled area would switch the maintainers-only rule off in silence."""
    sys.path.insert(0, str(Path(fti.__file__).resolve().parent))
    import issue_labels  # noqa: PLC0415

    areas = {name.casefold() for name in issue_labels.load().values["area"]}
    assert fti.MAINTAINER_AREAS and areas >= fti.MAINTAINER_AREAS


def test_a_gates_filing_defaults_to_maintainers_only():
    axes = ("kind:defect", "area:gates", "source:session", "priority:normal")
    assert fti.validate_labels(*axes, None) == [*axes, "maintainers-only"]
    assert fti.validate_labels(*axes, "maintainers-only") == [*axes, "maintainers-only"]


@pytest.mark.parametrize("invite", sorted(fti.INVITATION_LABELS))
@pytest.mark.parametrize("kind", ["kind:defect", "kind:docs", "kind:gap"])
def test_a_gates_filing_refuses_every_invitation(invite, kind):
    with pytest.raises(fti.Refused, match="review-gate work"):
        fti.validate_labels(kind, "Area:Gates", "source:session", "priority:normal", invite)


def test_another_area_still_takes_an_invitation():
    axes = ("kind:defect", "area:tooling", "source:session", "priority:normal")
    assert fti.validate_labels(*axes, "help wanted") == [*axes, "help wanted"]


def test_a_gap_filing_without_difficulty_dry_runs_with_maintainers_only(tmp_path, capsys):
    calls: list = []
    run = _runner(
        {
            "isFork": _proc(
                json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None})
            ),
            "viewerPermission": _proc(json.dumps({"viewerPermission": "ADMIN"})),
            "gh api": _proc(""),
        },
        calls,
    )
    t, b = _drafts(tmp_path)
    rc = fti.main(
        ["--title-file", t, "--body-file", b, "--kind", "kind:gap", "--area", "area:memory",
         "--source", "source:session", "--priority", "priority:normal", "--dry-run"],
        run,
    )
    out = capsys.readouterr().out
    assert rc == 0 and "DRY RUN ok" in out
    assert "'maintainers-only'" in out and "help wanted" not in out
    assert ["gh", "api", "repos/Org/Repo/labels/maintainers-only", "--silent"] in calls


def _label_runner(missing: set[str], calls: list, *, fail: str = ""):
    """gh api answers 404 for each label in *missing*; *fail* is another error."""

    def run(argv):
        calls.append(list(argv))
        joined = " ".join(argv)
        if "isFork" in joined:
            return _proc(json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None}))
        if "viewerPermission" in joined:
            return _proc(json.dumps({"viewerPermission": "ADMIN"}))
        if "/labels/" in joined:
            if fail:
                return _proc(returncode=1, stderr=fail)
            name = argv[2].rsplit("/", 1)[1].replace("%20", " ")
            if name in missing:
                return _proc(returncode=1, stderr="gh: Not Found (HTTP 404)")
            return _proc()
        if "gh api" in joined:
            return _proc("")
        raise AssertionError(f"unexpected command: {joined}")

    return run


def test_a_label_the_tracker_lacks_refuses_the_dry_run(tmp_path, capsys):
    """Devin severe on #5769: a dry run passed and the real run failed on every retry."""
    calls: list = []
    t, b = _drafts(tmp_path)
    rc = fti.main(
        ["--title-file", t, "--body-file", b, "--kind", "kind:gap", "--area", "area:memory",
         "--source", "source:session", "--priority", "priority:normal", "--dry-run"],
        _label_runner({"maintainers-only"}, calls),
    )
    captured = capsys.readouterr()
    assert rc != 0 and "DRY RUN ok" not in captured.out
    assert "maintainers-only" in captured.err and "sync_issue_labels.py" in captured.err
    assert not any("issue create" in " ".join(c) for c in calls)


def test_a_failed_label_lookup_refuses_rather_than_assuming_present(tmp_path, capsys):
    calls: list = []
    t, b = _drafts(tmp_path)
    rc = fti.main(
        ["--title-file", t, "--body-file", b, "--kind", "kind:defect", "--area", "area:memory",
         "--source", "source:session", "--priority", "priority:normal",
         "--difficulty", "help wanted", "--dry-run"],
        _label_runner(set(), calls, fail="gh: Server Error (HTTP 502)"),
    )
    captured = capsys.readouterr()
    assert rc != 0 and "DRY RUN ok" not in captured.out
    assert "label check failed" in captured.err


def test_every_label_is_looked_up_with_spaces_encoded(tmp_path, capsys):
    calls: list = []
    t, b = _drafts(tmp_path)
    rc = fti.main(
        ["--title-file", t, "--body-file", b, "--kind", "kind:defect", "--area", "area:memory",
         "--source", "source:session", "--priority", "priority:normal",
         "--difficulty", "help wanted", "--dry-run"],
        _label_runner(set(), calls),
    )
    assert rc == 0 and "DRY RUN ok" in capsys.readouterr().out
    looked_up = {c[2] for c in calls if "/labels/" in " ".join(c)}
    assert "repos/Org/Repo/labels/help%20wanted" in looked_up
    assert "repos/Org/Repo/labels/kind%3Adefect" in looked_up


# --- round 2: issue text was interpolated into a shell command line ----------


def test_title_with_shell_metacharacters_is_passed_as_argv_verbatim():
    """The whole reason this is a script: no shell, so nothing can execute."""
    calls: list = []
    run = _runner({"issue create": _proc("https://example/1")}, calls)
    nasty = "Fix `$(id -un)` and $(rm -rf /) parsing; use \"quotes\" & 'apostrophes'"
    fti.create_issue("Org/Repo", nasty, "/tmp/b.md", ["area:memory", "help wanted"], run)
    argv = calls[0]
    assert nasty in argv, "title must reach gh as a single unmangled argv element"
    assert argv[argv.index("--title") + 1] == nasty


def test_multiword_labels_are_separate_argv_elements():
    """`good first issue` word-splits if it ever touches a shell."""
    calls: list = []
    run = _runner({"issue create": _proc("https://example/1")}, calls)
    fti.create_issue("Org/Repo", "t", "/tmp/b.md", ["area:eval", "good first issue"], run)
    assert "good first issue" in calls[0]


def test_repo_is_pinned_on_every_gh_invocation():
    """A bare gh command re-resolves its target from the cwd."""
    calls: list = []
    run = _runner(
        {
            "gh api": _proc(""),
            "issue create": _proc("https://example/1"),
        },
        calls,
    )
    fti.find_duplicate("Org/Repo", "t", run)
    fti.create_issue("Org/Repo", "t", "/tmp/b.md", ["area:eval", "help wanted"], run)
    for argv in calls:
        joined = " ".join(argv)
        if "--repo" in argv:
            assert argv[argv.index("--repo") + 1] == "Org/Repo"
        else:
            assert "repos/Org/Repo/" in joined, "the slug must be pinned in the API path"


# --- end to end through main() ----------------------------------------------


#: A complete new-issue body: a summary, then the nine-item Problem block. The
#: script refuses a body without them (``premise_refusal``), like the filing hook.
_GOOD_BODY = """## Summary
The guard in `scripts/x.py` compares against the wrong base, so a migration merged
after checkout is reported as deleted and an unrelated PR is blocked. Fixing it means
comparing against the merge base, so only a real deletion is reported.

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


def _drafts(tmp_path: Path, title: str = "A real title") -> tuple[str, str]:
    t = tmp_path / "title.txt"
    b = tmp_path / "body.md"
    t.write_text(title, encoding="utf-8")
    b.write_text(_GOOD_BODY, encoding="utf-8")
    return str(t), str(b)


def test_main_dry_run_passes_every_check_without_posting(tmp_path, capsys):
    calls: list = []
    run = _runner(
        {
            "isFork": _proc(
                json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None})
            ),
            "viewerPermission": _proc(json.dumps({"viewerPermission": "ADMIN"})),
            "gh api": _proc(""),
        },
        calls,
    )
    t, b = _drafts(tmp_path)
    rc = fti.main(
        [
            "--title-file",
            t,
            "--body-file",
            b,
            "--kind",
            "kind:defect",
            "--area",
            "area:memory",
            "--source",
            "source:session",
            "--priority",
            "priority:normal",
            "--difficulty",
            "help wanted",
            "--dry-run",
        ],
        run,
    )
    assert rc == 0
    assert "DRY RUN ok" in capsys.readouterr().out
    assert not any("issue create" in " ".join(c) for c in calls), "dry run must not post"


def test_main_refuses_on_a_fork_without_write_access(tmp_path, capsys):
    def run(argv):
        joined = " ".join(argv)
        if "viewerPermission" in joined:
            return _proc(json.dumps({"viewerPermission": "READ"}))
        if "Upstream/Proj" in joined:
            return _proc(
                json.dumps(
                    {"isFork": False, "nameWithOwner": "Upstream/Proj", "parent": None}
                )
            )
        return _proc(
            json.dumps(
                {
                    "isFork": True,
                    "nameWithOwner": "downstream/Proj",
                    "parent": {"owner": {"login": "Upstream"}, "name": "Proj"},
                }
            )
        )

    t, b = _drafts(tmp_path)
    rc = fti.main(
        [
            "--title-file",
            t,
            "--body-file",
            b,
            "--kind",
            "kind:defect",
            "--area",
            "area:memory",
            "--source",
            "source:session",
            "--priority",
            "priority:normal",
            "--difficulty",
            "help wanted",
        ],
        run,
    )
    assert rc == 2
    assert "no write access" in capsys.readouterr().err


def test_main_reports_duplicate_and_files_nothing(tmp_path, capsys):
    calls: list = []
    run = _runner(
        {
            "isFork": _proc(
                json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None})
            ),
            "viewerPermission": _proc(json.dumps({"viewerPermission": "WRITE"})),
            "gh api": _proc(json.dumps({"number": 9, "title": "A real title"})),
        },
        calls,
    )
    t, b = _drafts(tmp_path)
    rc = fti.main(
        [
            "--title-file",
            t,
            "--body-file",
            b,
            "--kind",
            "kind:defect",
            "--area",
            "area:other",
            "--source",
            "source:session",
            "--priority",
            "priority:normal",
            "--difficulty",
            "help wanted",
        ],
        run,
    )
    assert rc == 3
    assert "DUPLICATE: Org/Repo#9" in capsys.readouterr().err
    assert not any("issue create" in " ".join(c) for c in calls)


def test_main_refuses_an_empty_title(tmp_path, capsys):
    t = tmp_path / "title.txt"
    t.write_text("   \n", encoding="utf-8")
    b = tmp_path / "body.md"
    b.write_text(_GOOD_BODY, encoding="utf-8")
    rc = fti.main(
        [
            "--title-file",
            str(t),
            "--body-file",
            str(b),
            "--kind",
            "kind:defect",
            "--area",
            "area:memory",
            "--source",
            "source:session",
            "--priority",
            "priority:normal",
            "--difficulty",
            "help wanted",
        ],
        _runner({}),
    )
    assert rc == 2
    assert "title file is empty" in capsys.readouterr().err


# ===========================================================================
# round 4 (Codex, on the script itself) — one class: CLAIMING MORE CERTAINTY
# THAN THE STEP ACTUALLY HAS.
# ===========================================================================


def test_fork_of_a_fork_walks_to_the_network_root():
    """One `parent` hop is not the root — the intermediate fork may be writable."""
    seen = []

    def run(argv):
        seen.append(list(argv))
        joined = " ".join(argv)
        if "mid/Proj" in joined:
            return _proc(
                json.dumps(
                    {
                        "isFork": True,
                        "nameWithOwner": "mid/Proj",
                        "parent": {"owner": {"login": "Root"}, "name": "Proj"},
                    }
                )
            )
        if "Root/Proj" in joined:
            return _proc(
                json.dumps({"isFork": False, "nameWithOwner": "Root/Proj", "parent": None})
            )
        return _proc(
            json.dumps(
                {
                    "isFork": True,
                    "nameWithOwner": "leaf/Proj",
                    "parent": {"owner": {"login": "mid"}, "name": "Proj"},
                }
            )
        )

    assert fti.resolve_tracker(run) == "Root/Proj"
    assert len(seen) == 3, "must keep walking while isFork, not stop at the first parent"


def test_fork_chain_deeper_than_the_bound_refuses():
    """A cycle or a misbehaving API must not spin."""

    def run(argv):
        return _proc(
            json.dumps(
                {
                    "isFork": True,
                    "nameWithOwner": "a/Proj",
                    "parent": {"owner": {"login": "b"}, "name": "Proj"},
                }
            )
        )

    with pytest.raises(fti.Refused, match="fork chain deeper"):
        fti.resolve_tracker(run)


def test_duplicate_lookup_paginates_and_is_not_capped():
    """A capped window that excludes the match is indistinguishable from no match."""
    calls: list = []
    run = _runner({"gh api": _proc('{"number":1,"title":"other"}\n')}, calls)
    fti.find_duplicate("Org/Repo", "anything", run)
    argv = " ".join(calls[0])
    assert "--paginate" in argv, "must walk every page, not a first window"
    assert "--limit" not in argv, "no cap — absence from a truncated read is not absence"
    assert "pull_request" in argv, "GitHub's issues endpoint returns PRs too"


def test_duplicate_found_on_a_later_page():
    """The match is the LAST record — a capped read would have missed it."""
    lines = "\n".join(
        json.dumps({"number": n, "title": f"filler {n}"}) for n in range(1, 300)
    )
    lines += "\n" + json.dumps({"number": 999, "title": "The Real Title"})
    run = _runner({"gh api": _proc(lines)})
    assert fti.find_duplicate("Org/Repo", "the real title", run) == 999


def test_partial_json_in_the_listing_refuses_rather_than_reporting_absence():
    run = _runner({"gh api": _proc('{"number":1,"title":"ok"}\n{"number":2,"tit')})
    with pytest.raises(fti.Refused, match="cannot prove absence"):
        fti.find_duplicate("Org/Repo", "anything", run)


def test_create_failure_reconciles_against_the_tracker():
    """Superseded round-4 behaviour: the outcome is RESOLVED, not reported.

    Kept as a test because the guarantee still matters — a lost response after
    the server committed means the issue EXISTS — but the script now answers the
    question instead of handing it to the operator.
    """

    def run(argv):
        if "issue create" in " ".join(argv):
            return _proc(returncode=1, stderr="connection reset")
        return _proc("")

    with pytest.raises(fti.Refused, match="Reconciled against"):
        fti.create_issue("Org/Repo", "t", "/tmp/b.md", ["area:eval", "help wanted"], run)


def test_indeterminate_is_not_a_refused_subclass():
    """Refused's contract is 'nothing was posted'. Conflating them is the bug."""
    assert not issubclass(fti.Indeterminate, fti.Refused)
    assert not issubclass(fti.Refused, fti.Indeterminate)


def test_main_reports_exit_4_for_an_indeterminate_post(tmp_path, capsys):
    """Exit 4 now means only one thing: the reconciling lookup ALSO failed."""
    calls = {"api": 0}

    def run(argv):
        joined = " ".join(argv)
        if "isFork" in joined:
            return _proc(
                json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None})
            )
        if "viewerPermission" in joined:
            return _proc(json.dumps({"viewerPermission": "ADMIN"}))
        if "/labels/" in joined:
            return _proc()  # the label check, not a lookup this test counts
        if "gh api" in joined:
            calls["api"] += 1
            # first call = the pre-flight dup check; second = the reconcile
            return _proc("") if calls["api"] == 1 else _proc(returncode=1, stderr="network down")
        if "issue create" in joined:
            return _proc(returncode=1, stderr="connection reset")
        raise AssertionError(joined)

    t, b = _drafts(tmp_path)
    rc = fti.main(
        ["--title-file", t, "--body-file", b, "--kind", "kind:defect", "--area", "area:memory", "--source", "source:session", "--priority", "priority:normal",
         "--difficulty", "help wanted"],
        run,
    )
    assert rc == 4, "exit 2 would tell the operator nothing was posted — it may have been"
    err = capsys.readouterr().err
    assert "INDETERMINATE" in err
    assert "BEFORE retrying" in err
    assert calls["api"] == 2, "must have attempted a reconcile"


def test_lookup_and_create_run_inside_the_tracker_lock(tmp_path, monkeypatch):
    """Check-then-act must be one critical section, or both sessions post."""
    events: list = []

    class _Recorder:
        def __init__(self, slug):
            self.slug = slug

        def __enter__(self):
            events.append("lock")
            return self

        def __exit__(self, *a):
            events.append("unlock")
            return False

    monkeypatch.setattr(fti, "tracker_lock", _Recorder)

    def run(argv):
        joined = " ".join(argv)
        if "isFork" in joined:
            return _proc(
                json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None})
            )
        if "viewerPermission" in joined:
            return _proc(json.dumps({"viewerPermission": "ADMIN"}))
        if "/labels/" in joined:
            return _proc()  # the label check runs before the lock, by design
        if "gh api" in joined:
            events.append("lookup")
            return _proc("")
        if "issue create" in joined:
            events.append("create")
            return _proc("https://example/1")
        raise AssertionError(joined)

    t, b = _drafts(tmp_path)
    rc = fti.main(
        ["--title-file", t, "--body-file", b, "--kind", "kind:defect", "--area", "area:memory", "--source", "source:session", "--priority", "priority:normal",
         "--difficulty", "help wanted"],
        run,
    )
    assert rc == 0
    assert events == ["lock", "lookup", "create", "unlock"], events


def test_tracker_lock_is_per_tracker_and_actually_excludes(tmp_path, monkeypatch):
    """Different trackers get different locks; the same tracker serialises."""
    monkeypatch.setattr(fti, "Path", type("P", (fti.Path.__class__ if False else Path,), {}))
    monkeypatch.setattr(fti, "_lock_base_override", tmp_path, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    a1 = fti._lock_path("Org/Repo")
    a2 = fti._lock_path("Org/Repo")
    b1 = fti._lock_path("Other/Repo")
    assert a1 == a2 and a1 != b1

    import fcntl as _f

    with (
        fti.tracker_lock("Org/Repo"),
        open(a1, "w", encoding="utf-8") as second,
        pytest.raises(BlockingIOError),
    ):
        _f.flock(second, _f.LOCK_EX | _f.LOCK_NB)


# ===========================================================================
# round 5 — same class again, at the outer edges: the script inferring whether
# it posted. Resolved by asking the TRACKER instead of the exit status.
# ===========================================================================


def test_create_timeout_is_reconciled_not_an_uncaught_exception():
    """A timeout is EXACTLY when the post may exist — it must not escape."""
    calls: list = []

    def run(argv):
        calls.append(list(argv))
        if "issue create" in " ".join(argv):
            raise subprocess.TimeoutExpired(cmd=list(argv), timeout=120)
        return _proc(json.dumps({"number": 77, "title": "A real title"}))

    out = fti.create_issue(
        "Org/Repo", "A real title", "/tmp/b.md", ["area:eval", "help wanted"], run
    )
    assert "Org/Repo#77" in out
    assert "EXISTS" in out
    assert any("gh api" in " ".join(c) for c in calls), "must reconcile against the tracker"


def test_timeout_with_no_issue_on_the_tracker_is_a_clean_refusal():
    """Reconciling can also prove the post did NOT happen — say so definitively."""

    def run(argv):
        if "issue create" in " ".join(argv):
            raise subprocess.TimeoutExpired(cmd=list(argv), timeout=120)
        return _proc("")

    with pytest.raises(fti.Refused, match="nothing was posted"):
        fti.create_issue("Org/Repo", "t", "/tmp/b.md", ["area:eval", "help wanted"], run)


def test_nonzero_exit_with_the_issue_present_reports_success():
    """The old code called this 'indeterminate'; the tracker knows the answer."""

    def run(argv):
        if "issue create" in " ".join(argv):
            return _proc(returncode=1, stderr="connection reset")
        return _proc(json.dumps({"number": 42, "title": "A real title"}))

    out = fti.create_issue(
        "Org/Repo", "A real title", "/tmp/b.md", ["area:eval", "help wanted"], run
    )
    assert "Org/Repo#42" in out


def test_indeterminate_only_when_the_reconciling_lookup_also_fails():
    """The one genuinely unknowable case — and the only one left."""

    def run(argv):
        if "issue create" in " ".join(argv):
            return _proc(returncode=1, stderr="connection reset")
        return _proc(returncode=1, stderr="network down")

    with pytest.raises(fti.Indeterminate, match="MAY exist"):
        fti.create_issue("Org/Repo", "t", "/tmp/b.md", ["area:eval", "help wanted"], run)


def test_lock_directory_failure_refuses_rather_than_using_a_tmpdir_fallback(monkeypatch):
    """A TMPDIR-dependent fallback is not a lock: CC sets TMPDIR, a shell does not."""

    monkeypatch.setattr(fti, "Path", _PathWithFailingMkdir)
    with pytest.raises(fti.Refused, match="TMPDIR-dependent fallback") as excinfo:
        fti._lock_path("Org/Repo")
    msg = str(excinfo.value)
    assert "read-only file system" not in msg, "raw exception text must not leak into refusal"
    assert str(Path.home()) not in msg, "home directory must not leak into refusal"
    assert "(OSError)" in msg, "exception class name should be rendered instead"


def test_no_tempfile_fallback_remains_in_the_source():
    """Guard the guard: the fallback must be gone, not merely unreachable.

    Asserts on the IMPORT, not on the word — the docstring deliberately names
    `tempfile.gettempdir()` to explain why the fallback was removed, and a guard
    that fires on its own rationale is one the next reader deletes.
    """
    src = (
        Path(__file__).resolve().parents[2] / "scripts" / "file_tracker_issue.py"
    ).read_text()
    tree = ast.parse(src)
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert "tempfile" not in imported, "cannot call gettempdir() without importing it"


def test_a_reporting_failure_does_not_reclassify_a_posted_issue(tmp_path, capsys, monkeypatch):
    """In-process half of the guarantee; the exit-code half is the subprocess test below.

    Kept deliberately narrow: this proves main() RETURNS 0 when the URL cannot be
    written. It cannot prove the PROCESS exits 0 — the shutdown flush happens
    after main() returns — which is why the subprocess test exists and why the
    version of this test that only did the former was false assurance.
    """
    run = _runner(
        {
            "isFork": _proc(
                json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None})
            ),
            "viewerPermission": _proc(json.dumps({"viewerPermission": "ADMIN"})),
            "gh api": _proc(""),
            "issue create": _proc("https://example/1"),
        }
    )
    real_print = print
    state = {"failed": False}

    def flaky(*a, **k):
        if not state["failed"] and a and str(a[0]).startswith("https://"):
            state["failed"] = True
            raise BrokenPipeError("stdout closed")
        return real_print(*a, **k)

    monkeypatch.setattr("builtins.print", flaky)
    tf, bf = _drafts(tmp_path)
    rc = fti.main(
        ["--title-file", tf, "--body-file", bf, "--kind", "kind:defect", "--area", "area:memory", "--source", "source:session", "--priority", "priority:normal",
         "--difficulty", "help wanted"],
        run,
    )
    assert rc == 0, "a confirmed post must not be reported as failure"
    assert state["failed"], "the print failure must actually have been exercised"
    assert "POSTED" in capsys.readouterr().err


# ===========================================================================
# fresh-context audit — the exception surface. Each of these is a type that
# escaped EVERY handler, so the documented exit-code contract was not real.
# ===========================================================================


def test_reconcile_timeout_does_not_escape_as_exit_1():
    """TimeoutExpired is not an OSError — it was caught nowhere on this path."""

    def run(argv):
        if "issue create" in " ".join(argv):
            return _proc(returncode=1, stderr="connection reset")
        raise subprocess.TimeoutExpired(cmd=list(argv), timeout=120)

    # the reconcile's own lookup timing out is Refused (nothing proven posted),
    # never an uncaught exception
    with pytest.raises(fti.Indeterminate):
        fti.create_issue("Org/Repo", "t", "/tmp/b.md", ["area:eval", "help wanted"], run)


def test_preflight_duplicate_timeout_is_refused_not_uncaught():
    def run(argv):
        raise subprocess.TimeoutExpired(cmd=list(argv), timeout=120)

    with pytest.raises(fti.Refused, match="did not complete"):
        fti.find_duplicate("Org/Repo", "t", run)


def test_interrupt_during_create_reconciles():
    """KeyboardInterrupt is a BaseException — it escapes `except Exception`."""

    def run(argv):
        if "issue create" in " ".join(argv):
            raise KeyboardInterrupt
        return _proc(json.dumps({"number": 5, "title": "t"}))

    out = fti.create_issue("Org/Repo", "t", "/tmp/b.md", ["area:eval", "help wanted"], run)
    assert "Org/Repo#5" in out


def test_gh_returning_a_non_object_is_refused_not_attributeerror():
    run = _runner({"isFork": _proc("[]")})
    with pytest.raises(fti.Refused, match="expected an object"):
        fti.resolve_tracker(run)


def test_rc_zero_with_no_url_is_reconciled_not_reported_as_filed():
    """Success with nothing to cite is the same false certainty, inverted."""

    def run(argv):
        if "issue create" in " ".join(argv):
            return _proc("")
        return _proc("")

    with pytest.raises(fti.Refused, match="printed no URL"):
        fti.create_issue("Org/Repo", "t", "/tmp/b.md", ["area:eval", "help wanted"], run)


def test_unreadable_or_non_utf8_draft_is_exit_2_not_1(tmp_path, capsys):
    """UnicodeDecodeError is a ValueError — no handler caught it."""
    t = tmp_path / "title.txt"
    t.write_bytes(b"\xff\xfe not utf-8")
    b = tmp_path / "body.md"
    b.write_text(_GOOD_BODY, encoding="utf-8")
    rc = fti.main(
        ["--title-file", str(t), "--body-file", str(b), "--kind", "kind:defect", "--area", "area:memory", "--source", "source:session", "--priority", "priority:normal",
         "--difficulty", "help wanted"],
        _runner({}),
    )
    assert rc == 2, "a draft we cannot read means nothing was posted"
    assert "cannot read the draft files" in capsys.readouterr().err


def test_missing_title_file_is_exit_2(tmp_path, capsys):
    b = tmp_path / "body.md"
    b.write_text(_GOOD_BODY, encoding="utf-8")
    rc = fti.main(
        ["--title-file", str(tmp_path / "nope.txt"), "--body-file", str(b),
         "--kind", "kind:defect", "--area", "area:memory", "--source", "source:session", "--priority", "priority:normal", "--difficulty", "help wanted"],
        _runner({}),
    )
    assert rc == 2
    assert "cannot read the draft files" in capsys.readouterr().err


def test_over_long_and_multiline_titles_refuse_before_any_network_call(tmp_path):
    """A title GitHub will reject would otherwise loop forever on 'safe to retry'."""
    b = tmp_path / "body.md"
    b.write_text(_GOOD_BODY, encoding="utf-8")

    def run(argv):
        raise AssertionError("must refuse before touching the network")

    for bad in ("x" * 257, "line one\nline two"):
        t = tmp_path / "title.txt"
        t.write_text(bad, encoding="utf-8")
        rc = fti.main(
            ["--title-file", str(t), "--body-file", str(b), "--kind", "kind:defect", "--area", "area:memory", "--source", "source:session", "--priority", "priority:normal",
             "--difficulty", "help wanted"],
            run,
        )
        assert rc == 2


# --- the exit code must survive interpreter shutdown ------------------------


def test_confirmed_post_does_not_exit_120_when_stdout_is_full(tmp_path):
    """The real defect: CPython's shutdown flush overrides the return code.

    Runs the script as a SUBPROCESS with stdout on /dev/full, because the
    previous version of this test injected a `print` that raises — which the
    real `print` does not — and passed green while the script exited 120.
    Asserting on the process's actual exit status is the only way to see it.
    """
    stub = tmp_path / "gh"
    stub.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *"--json isFork"*) echo \'{"isFork":false,"nameWithOwner":"Org/Repo","parent":null}\' ;;\n'
        '  *viewerPermission*) echo \'{"viewerPermission":"ADMIN"}\' ;;\n'
        '  *"api"*) : ;;\n'
        '  *"issue create"*) echo "https://example/1" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    title = tmp_path / "title.txt"
    title.write_text("A real title", encoding="utf-8")
    body = tmp_path / "body.md"
    body.write_text(_GOOD_BODY, encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()

    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", HOME=str(home))
    with open("/dev/full", "w", encoding="utf-8") as full:
        proc = subprocess.run(
            [sys.executable, str(_SCRIPT), "--title-file", str(title), "--body-file",
             str(body), "--kind", "kind:defect", "--area", "area:memory", "--source", "source:session", "--priority", "priority:normal", "--difficulty", "help wanted"],
            stdout=full, stderr=subprocess.PIPE, text=True, timeout=60, check=False,
            env=env,
        )
    assert proc.returncode != 120, (
        "a CONFIRMED post exited 120 — CPython's shutdown flush overrode the exit code"
    )
    assert proc.returncode == 0, f"expected 0 for a successful post, got {proc.returncode}"


# ===========================================================================
# round 6 — the guarantee's own edges. Each of these is a hole IN the fix that
# was written to close the previous hole.
# ===========================================================================


def test_finish_survives_stdout_being_none():
    """`>&-` makes sys.stdout None; the guard itself raised AttributeError."""
    real = sys.stdout
    try:
        sys.stdout = None
        assert fti._finish(0) == 0
        assert fti._finish(4) == 4
    finally:
        sys.stdout = real


def test_finish_survives_an_already_closed_stream():
    """flush() raises ValueError, and so does the fileno() used to recover."""

    class Closed:
        closed = True

        def flush(self):
            raise ValueError("I/O operation on closed file")

        def fileno(self):
            raise ValueError("I/O operation on closed file")

    real = sys.stdout
    try:
        sys.stdout = Closed()
        assert fti._finish(0) == 0
    finally:
        sys.stdout = real


def test_finish_never_raises_for_any_stdout_shape():
    """It IS the exit-code guarantee, so it must be total."""

    class Hostile:
        def flush(self):
            raise RuntimeError("unexpected")

        def fileno(self):
            raise RuntimeError("unexpected")

    real = sys.stdout
    try:
        for stream in (None, Hostile()):
            sys.stdout = stream
            assert fti._finish(7) == 7
    finally:
        sys.stdout = real


def test_a_late_interrupt_after_creation_reports_the_post_not_a_refusal(tmp_path, capsys):
    """SIGINT while releasing the lock is AFTER the post — exit 0, not 2."""

    class InterruptingLock:
        def __init__(self, slug):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            raise KeyboardInterrupt

    run = _runner(
        {
            "isFork": _proc(
                json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None})
            ),
            "viewerPermission": _proc(json.dumps({"viewerPermission": "ADMIN"})),
            "gh api": _proc(""),
            "issue create": _proc("https://example/9"),
        }
    )
    import unittest.mock

    with unittest.mock.patch.object(fti, "tracker_lock", InterruptingLock):
        tf, bf = _drafts(tmp_path)
        rc = fti.main(
            ["--title-file", tf, "--body-file", bf, "--kind", "kind:defect", "--area", "area:memory", "--source", "source:session", "--priority", "priority:normal",
             "--difficulty", "help wanted"],
            run,
        )
    assert rc == 0, "the issue exists; reporting a refusal invites a duplicate retry"
    err = capsys.readouterr().err
    assert "POSTED" in err and "https://example/9" in err


def test_reconcile_failing_to_start_gh_is_indeterminate_not_exit_1():
    """FileNotFoundError is an OSError — it bypassed the Refused-only clause."""

    def run(argv):
        if "issue create" in " ".join(argv):
            return _proc(returncode=1, stderr="connection reset")
        raise FileNotFoundError("gh: no such file")

    with pytest.raises(fti.Indeterminate):
        fti.create_issue("Org/Repo", "t", "/tmp/b.md", ["area:eval", "help wanted"], run)


def test_dry_run_is_finalized_through_finish(tmp_path, monkeypatch):
    """Every return path must be finalized, or it exits 120 on a bad stdout."""
    seen = {}
    real_finish = fti._finish

    def spy(code):
        seen["code"] = code
        return real_finish(code)

    monkeypatch.setattr(fti, "_finish", spy)
    run = _runner(
        {
            "isFork": _proc(
                json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None})
            ),
            "viewerPermission": _proc(json.dumps({"viewerPermission": "ADMIN"})),
            "gh api": _proc(""),
        }
    )
    tf, bf = _drafts(tmp_path)
    rc = fti.main(
        ["--title-file", tf, "--body-file", bf, "--kind", "kind:defect", "--area", "area:memory", "--source", "source:session", "--priority", "priority:normal",
         "--difficulty", "help wanted", "--dry-run"],
        run,
    )
    assert rc == 0
    assert seen.get("code") == 0, "the dry-run path bypassed the exit-code guarantee"


def test_duplicate_path_is_finalized_through_finish(tmp_path, monkeypatch):
    seen = {}
    real_finish = fti._finish
    monkeypatch.setattr(fti, "_finish", lambda c: (seen.setdefault("code", c), real_finish(c))[1])
    run = _runner(
        {
            "isFork": _proc(
                json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None})
            ),
            "viewerPermission": _proc(json.dumps({"viewerPermission": "ADMIN"})),
            "gh api": _proc(json.dumps({"number": 3, "title": "A real title"})),
        }
    )
    tf, bf = _drafts(tmp_path)
    rc = fti.main(
        ["--title-file", tf, "--body-file", bf, "--kind", "kind:defect", "--area", "area:memory", "--source", "source:session", "--priority", "priority:normal",
         "--difficulty", "help wanted"],
        run,
    )
    assert rc == 3
    assert seen.get("code") == 3


# --- round 7: the last three -------------------------------------------------


def test_stderr_is_finalized_too(monkeypatch):
    """CPython flushes stderr at shutdown as well — it can also force exit 120."""
    flushed = []

    class S:
        def __init__(self, name):
            self.name = name

        def flush(self):
            flushed.append(self.name)

        def fileno(self):
            return 1

    monkeypatch.setattr(sys, "stdout", S("out"))
    monkeypatch.setattr(sys, "stderr", S("err"))
    assert fti._finish(2) == 2
    assert flushed == ["out", "err"], f"both streams must be finalized, got {flushed}"


def test_interrupt_while_creating_is_indeterminate_not_refused(tmp_path, capsys):
    """Between attempting the create and it returning, the outcome is UNKNOWN."""
    run = _runner(
        {
            "isFork": _proc(
                json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None})
            ),
            "viewerPermission": _proc(json.dumps({"viewerPermission": "ADMIN"})),
            "gh api": _proc(""),
        }
    )

    def interrupting(*a, **k):
        raise KeyboardInterrupt

    import unittest.mock

    with unittest.mock.patch.object(fti, "create_issue", interrupting):
        tf, bf = _drafts(tmp_path)
        rc = fti.main(
            ["--title-file", tf, "--body-file", bf, "--kind", "kind:defect", "--area", "area:memory", "--source", "source:session", "--priority", "priority:normal",
             "--difficulty", "help wanted"],
            run,
        )
    assert rc == 4, "the request may have reached GitHub — refusing would invite a duplicate"
    assert "INDETERMINATE" in capsys.readouterr().err


class TestSigtermHandlerIsScoped:
    """main() must not leave the SIGTERM handler installed process-wide.

    REGRESSION (MEASURED in CI): main() installed `_sigterm_as_interrupt`
    globally and never restored it. These tests call main() in-process, so the
    handler outlived them and was inherited by every process forked later in the
    same pytest run. tests/test_scripts/test_session_heartbeat_throttle.py forks
    multiprocessing children and terminate()s them; the inherited handler turned
    that SIGTERM into a KeyboardInterrupt instead of death, join() never
    returned, and TWO tests in a file this PR does not touch hung for the full
    1800s pytest-timeout. Test files run alphabetically, so this one poisoned it.
    """

    @staticmethod
    def _ok_runner(calls=None):
        return _runner(
            {
                "isFork": _proc(
                    json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None})
                ),
                "viewerPermission": _proc(json.dumps({"viewerPermission": "ADMIN"})),
                "gh api": _proc(""),
            },
            calls,
        )

    @staticmethod
    def _argv(tmp_path):
        t_, b_ = _drafts(tmp_path)
        return [
            "--title-file", t_,
            "--body-file", b_,
            "--kind", "kind:defect", "--area", "area:memory", "--source", "source:session", "--priority", "priority:normal",
            "--difficulty", "help wanted",
            "--dry-run",
        ]

    def test_main_restores_the_previous_sigterm_handler(self, tmp_path, capsys):
        """The leak itself: after main() returns, the handler is what it was.

        A DISTINCTIVE sentinel is installed first rather than reading whatever
        happens to be current. Reading the current handler makes this test
        order-dependent and nearly vacuous: any earlier test in this file that
        calls main() would already have leaked the handler, so `before` and
        `after` would both be the leaked one and compare equal. MEASURED — that
        weaker form passed against the unfixed script.
        """

        def _sentinel(signum, frame):  # pragma: no cover - never delivered
            raise AssertionError("sentinel handler should not run")

        prior = signal.signal(signal.SIGTERM, _sentinel)
        try:
            rc = fti.main(self._argv(tmp_path), self._ok_runner())
            capsys.readouterr()

            assert rc == 0
            assert signal.getsignal(signal.SIGTERM) is _sentinel
        finally:
            signal.signal(signal.SIGTERM, prior)

    def test_the_handler_is_active_while_main_runs(self, tmp_path, capsys):
        """The guarantee the scope must not cost us — untested until now.

        Restoring is only correct if the handler is genuinely installed FOR the
        duration. A "fix" that simply stopped installing it would pass the leak
        test above while silently dropping the reconcile-on-SIGTERM property the
        handler exists for, so both halves are pinned.
        """
        seen = []
        inner = self._ok_runner()

        def watching_run(argv):
            seen.append(signal.getsignal(signal.SIGTERM))
            return inner(argv)

        rc = fti.main(self._argv(tmp_path), watching_run)
        capsys.readouterr()

        assert rc == 0
        assert seen, "the runner was never called, so nothing was observed"
        assert all(h is fti._sigterm_as_interrupt for h in seen)
# --- the privacy scan: an issue is a terminal egress surface -----------------
#
# CI's leak detector reads PR diffs and PR bodies. NOTHING reads issue bodies,
# so until this scan existed the only thing between a draft and a permanent
# public post was the author remembering. These pin the three properties that
# make it a gate rather than a gesture: it blocks, it blocks BEFORE any network
# call, and it cannot be satisfied by an install that cannot actually scan.


def _scan_runner(calls: list):
    """A runner that answers the lookups but records everything it is asked."""
    return _runner(
        {
            "isFork": _proc(
                json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None})
            ),
            "viewerPermission": _proc(json.dumps({"viewerPermission": "WRITE"})),
            # Newline-delimited JSON OBJECTS, one per issue. An empty body
            # means "no issues" — a JSON array here is a DIFFERENT shape and
            # crashes the reader.
            "gh api": _proc(""),
            "issue create": _proc("https://github.com/Org/Repo/issues/1"),
        },
        calls,
    )


def _file(tmp_path, title: str, body: str) -> tuple[str, str]:
    """The test's own text first, then a complete issue (summary and premise
    answers), so the premise refusal never decides a test about something else."""
    t, b = tmp_path / "title.txt", tmp_path / "body.md"
    t.write_text(title, encoding="utf-8")
    b.write_text(f"{body}\n\n{_GOOD_BODY}", encoding="utf-8")
    return str(t), str(b)


def _main(t, b, run, *extra):
    source = [] if "--validation-pr" in extra else ["--source", "source:session"]
    return fti.main(
        [
            "--title-file",
            t,
            "--body-file",
            b,
            "--kind",
            "kind:defect",
            "--area",
            "area:other",
            *source,
            "--priority",
            "priority:normal",
            "--difficulty",
            "help wanted",
            *extra,
        ],
        run,
    )


def _draft(tmp_path, body: str) -> tuple[str, str]:
    """Title and body files holding exactly ``body``, with nothing appended."""
    t, b = tmp_path / "title.txt", tmp_path / "body.md"
    t.write_text("A real title", encoding="utf-8")
    b.write_bytes(body.encode("utf-8"))
    return str(t), str(b)


_VALIDATOR = ("--validation-pr", "123", "--validation-client", "codex")
_SOURCE = "Found by Codex during post-merge validation of #123."


def _creating_runner(created: dict):
    """A scan runner that also records the posted body bytes and labels."""
    inner = _scan_runner([])

    def run(argv):
        if argv[1:3] == ["issue", "create"]:
            created["body"] = Path(argv[argv.index("--body-file") + 1]).read_bytes().decode("utf-8")
            created["labels"] = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--label"]
        return inner(argv)

    return run


@pytest.mark.parametrize("validator", [(), _VALIDATOR])
@pytest.mark.parametrize("mode", [(), ("--dry-run",)])
def test_missing_premise_answer_refuses_before_tracker_access(tmp_path, capsys, mode, validator):
    calls = []
    t, b = _draft(tmp_path, _GOOD_BODY.replace("Stated:", "Stated in"))
    assert _main(t, b, _scan_runner(calls), *mode, *validator) == 2
    assert calls == []
    assert "has no `Stated:` answer" in capsys.readouterr().err


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_validator_filing_marks_source_in_published_bytes_and_labels(tmp_path, newline):
    t, b = _draft(tmp_path, _GOOD_BODY.replace("\n", newline))
    created: dict = {}
    assert _main(t, b, _creating_runner(created), *_VALIDATOR) == 0
    posted = created["body"]
    assert posted.splitlines()[0] == "## Summary"
    assert (
        posted.index("only a real deletion is reported.")
        < posted.index(_SOURCE)
        < posted.index("## What happens")
    )
    assert created["labels"] == ["kind:defect", "area:other", "source:validation", "priority:normal", "help wanted"]
    # The inserted separators follow the draft's newline style: no mixed endings.
    assert not re.search(r"\r|\n", posted.replace(newline, ""))


def test_validator_filing_requires_summary_above_premises(tmp_path, capsys):
    body = _GOOD_BODY[_GOOD_BODY.index("## What happens") :]
    t, b = _draft(tmp_path, body)
    calls = []
    assert _main(t, b, _scan_runner(calls), *_VALIDATOR) == 2
    assert calls == []
    assert "summary" in capsys.readouterr().err


_SECTIONS = _GOOD_BODY[_GOOD_BODY.index("## What happens") :]
_PART_A = (
    "The guard in `scripts/x.py` compares against the wrong base, so a migration merged "
    "after checkout is reported as deleted."
)
_PART_B = (
    "An unrelated PR is blocked; comparing against the merge base reports only a real deletion."
)


@pytest.mark.parametrize(
    "summary",
    [
        f"## **Summary**\n{_PART_A} {_PART_B}",
        f"## Summary:\n{_PART_A} {_PART_B}",
        f"## Summary\n- {_PART_A}\n- {_PART_B}",
        f"## Summary\n\n{_PART_A}\n\n{_PART_B}",
    ],
    ids=["bold-heading", "colon-heading", "bulleted", "two-paragraphs"],
)
def test_validator_attribution_follows_the_whole_summary_the_gate_reads(tmp_path, summary):
    """The publisher places the attribution where the shared gate ends the summary,
    so every summary shape the gate accepts is accepted here too."""
    sys.path.insert(0, str(Path(fti.__file__).resolve().parent))
    import premise_gate

    draft = f"{summary}\n\n{_SECTIONS}"
    assert not premise_gate.summary_short({"body": draft})
    t, b = _draft(tmp_path, draft)
    created: dict = {}
    assert _main(t, b, _creating_runner(created), *_VALIDATOR) == 0
    posted = created["body"]
    assert posted.index(_PART_B) < posted.index(_SOURCE) < posted.index("## What happens")
    assert created["labels"] == ["kind:defect", "area:other", "source:validation", "priority:normal", "help wanted"]


def test_validator_privacy_refusal_names_the_draft_line(tmp_path, capsys):
    """The draft is scanned on its own, so a finding names the line the author
    wrote, not that line shifted by the inserted attribution."""
    draft = _GOOD_BODY.replace(
        "on main at abc123.\n", "on main at abc123, from /home/someoperator/genesis.\n", 1
    )
    assert draft.splitlines()[6].endswith("/home/someoperator/genesis.")
    t, b = _draft(tmp_path, draft)
    calls = []
    assert _main(t, b, _scan_runner(calls), *_VALIDATOR) == 2
    assert calls == []
    err = capsys.readouterr().err
    assert "in the body line 7" in err, err


@pytest.mark.parametrize("validator", [(), _VALIDATOR])
def test_short_summary_is_refused_whatever_the_attribution_adds(tmp_path, capsys, validator):
    """The summary floor is judged on the draft: the attribution sits before the
    first section heading and must not count toward it."""
    short = (
        "The guard compares against the wrong base, so a merged migration reads as deleted. " * 2
    ).strip()
    assert 150 <= len(short) < 200 <= len(short) + len(_SOURCE)
    t, b = _draft(tmp_path, f"## Summary\n{short}\n\n{_SECTIONS}")
    calls = []
    assert _main(t, b, _scan_runner(calls), *validator) == 2
    assert calls == []
    assert "plain-words summary" in capsys.readouterr().err


def test_acceptance_a_home_path_in_the_body_is_refused_with_no_network_call(tmp_path, capsys):
    """THE ACCEPTANCE BAR. A /home/<user> path is the portability class that
    leaks an operator's account name, and it must never reach the tracker.

    The zero-call assertion is the half that matters most: refusing AFTER
    resolving the tracker would still be a refusal, but it would spend API
    calls learning where not to post and would leave the draft one bug away
    from a real create. The scan runs before anything leaves the machine.
    """
    calls: list = []
    t, b = _file(tmp_path, "A real title", "Repro: run it from /home/someoperator/genesis.")
    rc = _main(t, b, _scan_runner(calls))
    assert rc == 2, "a home path must REFUSE, and a refusal means nothing was posted"
    err = capsys.readouterr().err
    assert "privacy scan BLOCKED" in err
    assert calls == [], f"the scan must precede every subprocess call, got {calls}"


def test_a_clean_body_still_files(tmp_path, capsys):
    """The control. Without it the test above cannot distinguish a working
    scanner from one that refuses everything -- which is exactly the state this
    change exists to fix, so it is not a hypothetical failure mode."""
    calls: list = []
    t, b = _file(tmp_path, "A real title", "A plain technical description, no private data.")
    rc = _main(t, b, _scan_runner(calls))
    assert rc == 0, capsys.readouterr().err
    assert any("issue create" in " ".join(c) for c in calls)


def test_an_unreadable_fingerprint_file_refuses_and_says_why(tmp_path, capsys, monkeypatch):
    """A present file the scan cannot read refuses too, and the operator is told
    the file is the problem rather than that the draft matched a private value."""
    fp = tmp_path / "fingerprints.txt"
    fp.write_text("tok_private\n")
    fp.chmod(0)
    monkeypatch.setenv("GENESIS_RELEASE_FINGERPRINTS", str(fp))
    calls: list = []
    t, b = _file(tmp_path, "A real title", "Entirely innocuous text.")
    try:
        rc = _main(t, b, _scan_runner(calls))
    finally:
        fp.chmod(0o600)
    err = capsys.readouterr().err
    assert rc == 2
    assert "could not be read" in err
    assert "content withheld" not in err
    assert calls == []


def test_a_missing_fingerprint_file_refuses_rather_than_filing(tmp_path, capsys, monkeypatch):
    """Fail-CLOSED, pinned rather than inherited.

    Opts out of the autouse fixture by pointing at a path that does not exist.
    An install whose fingerprint list was never generated cannot scan, and an
    unscannable issue is not filed -- the direction scan_prose chose because
    prose egress has no CI backstop to catch what it misses.
    """
    monkeypatch.setenv("GENESIS_RELEASE_FINGERPRINTS", str(tmp_path / "absent.txt"))
    calls: list = []
    t, b = _file(tmp_path, "A real title", "Entirely innocuous text.")
    rc = _main(t, b, _scan_runner(calls))
    assert rc == 2
    # WHICH floor refused matters: on an interpreter where detect-secrets is
    # also unreachable this would pass for the wrong reason and pin nothing
    # about the fingerprint floor.
    assert "fingerprint" in capsys.readouterr().err.lower()
    assert calls == []
# --- what gh POSTS is the snapshot, not the caller's file --------------------
#
# Codex P1: checking the draft and then letting gh reopen the path cannot
# deliver "the posted bytes were scanned" — the window ends inside another
# process. These replace two earlier tests that asserted a REFUSAL on edit;
# under the snapshot an edit is simply irrelevant, which is the stronger
# guarantee and needs the stronger assertion.


def _body_file_arg(calls: list) -> str:
    for c in calls:
        if "issue" in c and "create" in c:
            return c[c.index("--body-file") + 1]
    raise AssertionError(f"no create call recorded: {calls}")


def test_gh_is_handed_a_snapshot_not_the_callers_path(tmp_path, capsys):
    calls: list = []
    t, b = _file(tmp_path, "A real title", "Clean technical text.")
    rc = _main(t, b, _scan_runner(calls))
    assert rc == 0, capsys.readouterr().err
    posted = _body_file_arg(calls)
    assert posted != b, "gh was handed the caller's mutable path"
    assert "issue-body-" in posted


def test_an_edit_after_the_scan_cannot_change_what_is_posted(tmp_path, capsys):
    """The bytes gh reads are the bytes that passed the scan.

    The draft is rewritten mid-run with content the scan would have BLOCKED.
    Under the old shape gh reopened that path; here it reads a snapshot taken
    after the scan passed, so the edit reaches nothing.
    """
    calls: list = []
    t, b = _file(tmp_path, "A real title", "Clean at scan time.")
    inner = _scan_runner(calls)
    tampered = "Now mentions /home/someoperator/secrets"

    seen: dict = {}

    def run(argv):
        # Land the write once the tracker lookup starts — after the scan and
        # after the snapshot, i.e. inside the window that used to be open.
        if "isFork" in " ".join(argv):
            Path(b).write_text(tampered, encoding="utf-8")
        if "issue" in argv and "create" in argv:
            # Read it HERE: the snapshot is removed in a finally, so reading
            # after _main returns finds nothing (which is itself correct).
            seen["bytes"] = Path(argv[argv.index("--body-file") + 1]).read_bytes()
        return inner(argv)

    rc = _main(t, b, run)
    assert rc == 0, capsys.readouterr().err
    posted_bytes = seen["bytes"]
    assert b"Clean at scan time." in posted_bytes
    assert tampered.encode() not in posted_bytes, "gh would have posted unscanned text"
    # Guard-the-guard: the tamper really happened, or this asserts nothing.
    assert Path(b).read_text() == tampered


def test_the_snapshot_is_private_and_removed_afterwards(tmp_path, capsys):
    """It holds a copy of the body, so it must not be readable by others and
    must not outlive the run."""
    calls: list = []
    seen: dict = {}
    t, b = _file(tmp_path, "A real title", "Clean technical text.")
    inner = _scan_runner(calls)

    def run(argv):
        if "issue" in argv and "create" in argv:
            path = Path(argv[argv.index("--body-file") + 1])
            seen["file_mode"] = path.stat().st_mode & 0o777
            seen["dir_mode"] = path.parent.stat().st_mode & 0o777
            seen["dir"] = path.parent
        return inner(argv)

    assert _main(t, b, run) == 0, capsys.readouterr().err
    assert seen["dir_mode"] == 0o700, f"snapshot dir is {oct(seen['dir_mode'])}"
    assert seen["file_mode"] == 0o600, f"snapshot file is {oct(seen['file_mode'])}"
    assert not seen["dir"].exists(), "the snapshot outlived the run"


def test_the_snapshot_is_removed_when_the_post_fails(tmp_path, capsys):
    """Cleanup is in a finally, so a refusal must not leave the body on disk."""
    calls: list = []
    seen: dict = {}
    t, b = _file(tmp_path, "A real title", "Clean technical text.")

    def run(argv):
        calls.append(list(argv))
        joined = " ".join(argv)
        if "isFork" in joined:
            return _proc(json.dumps({"isFork": False, "nameWithOwner": "Org/Repo", "parent": None}))
        if "viewerPermission" in joined:
            return _proc(json.dumps({"viewerPermission": "WRITE"}))
        if "/labels/" in joined:
            return _proc()  # labels present, so the duplicate lookup is what fails
        if "gh api" in joined:
            # Fail the duplicate lookup: a Refused AFTER the snapshot exists.
            return _proc(returncode=1, stderr="network down")
        raise AssertionError(joined)

    # Capture the directory by listing ~/tmp before and after.
    parent = Path.home() / "tmp"
    before = {p.name for p in parent.glob("issue-body-*")} if parent.exists() else set()
    rc = _main(t, b, run)
    after = {p.name for p in parent.glob("issue-body-*")} if parent.exists() else set()
    err = capsys.readouterr().err
    assert rc == 2, err
    assert "duplicate check failed" in err, "the refusal must come from the dup lookup"
    assert after == before, f"a refusal left snapshots behind: {after - before}"
    seen.clear()


# --- a refusal must not reproduce what it blocked ----------------------------


def test_a_refusal_does_not_echo_the_matched_text(tmp_path, capsys):
    """Codex P1. sanitize stores the first 120 chars of the offending LINE in
    `detail`, and the email scanner puts the address in `message`.

    A refusal goes to stderr, which lands in scrollback, session transcripts
    and CI logs — so echoing the match takes a value successfully blocked from
    a public tracker and writes it somewhere durable instead. The leak moved
    one surface over rather than stopped.
    """
    calls: list = []
    secret = "/home/someoperator/genesis/very-distinctive-path-fragment"
    t, b = _file(tmp_path, "A real title", f"Repro: run it from {secret} and see.")
    rc = _main(t, b, _scan_runner(calls))
    err = capsys.readouterr().err
    assert rc == 2
    assert "privacy scan BLOCKED" in err
    assert "very-distinctive-path-fragment" not in err, "the refusal reproduced the match"
    assert secret not in err
    # It must still be ACTIONABLE: name the rule and where, just not the value.
    assert "content withheld" in err
    assert "portability" in err.lower()


def test_an_infrastructure_refusal_still_explains_itself(tmp_path, capsys, monkeypatch):
    """The withholding is scoped to CONTENT findings.

    A scanner-state failure carries no scanned text and is exactly what an
    operator needs spelled out, because it is about the environment rather than
    the draft. Suppressing it too would make the gate unactionable.
    """
    monkeypatch.setenv("GENESIS_RELEASE_FINGERPRINTS", str(tmp_path / "absent.txt"))
    calls: list = []
    t, b = _file(tmp_path, "A real title", "Entirely innocuous text.")
    rc = _main(t, b, _scan_runner(calls))
    err = capsys.readouterr().err
    assert rc == 2
    assert "fingerprint file not found" in err.lower()
    assert "content withheld" not in err
# --- the snapshot's creation is all-or-nothing -------------------------------


def test_a_failed_snapshot_write_leaves_nothing_behind(tmp_path, monkeypatch):
    """The caller learns the directory's name only from a successful RETURN, so
    anything that fails after the mkdir must clean up before propagating — or
    a copy of the body sits under ~/tmp with nothing knowing to remove it.
    """
    parent = Path.home() / "tmp"
    before = {p.name for p in parent.glob("issue-body-*")} if parent.exists() else set()

    def boom(*a, **k):
        raise OSError("No space left on device")

    monkeypatch.setattr(fti.os, "write", boom)
    with pytest.raises(OSError):
        fti._snapshot(b"a body")
    after = {p.name for p in parent.glob("issue-body-*")} if parent.exists() else set()
    assert after == before, f"a failed snapshot leaked: {after - before}"


def test_a_snapshot_interrupted_mid_write_leaves_nothing_behind(tmp_path, monkeypatch):
    """BaseException, not Exception: a SIGINT between the mkdir and the write is
    exactly when the leftover matters, and KeyboardInterrupt is not an
    Exception, so an `except Exception` would not have caught it."""
    parent = Path.home() / "tmp"
    before = {p.name for p in parent.glob("issue-body-*")} if parent.exists() else set()

    def interrupt(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(fti.os, "write", interrupt)
    with pytest.raises(KeyboardInterrupt):
        fti._snapshot(b"a body")
    after = {p.name for p in parent.glob("issue-body-*")} if parent.exists() else set()
    assert after == before, f"an interrupted snapshot leaked: {after - before}"


def test_the_snapshot_is_never_world_readable_even_briefly(tmp_path):
    """Created 0600 by os.open, not written-then-chmod'd.

    A write-then-chmod leaves the body readable for the width of that window.
    The 0700 directory makes it unreachable to other users, but the file mode
    is the thing under test and defence in depth is the point of a 0600 here.
    """
    d, path = fti._snapshot(b"sensitive body")
    try:
        assert Path(path).stat().st_mode & 0o777 == 0o600
        assert Path(d).stat().st_mode & 0o777 == 0o700
        assert Path(path).read_bytes() == b"sensitive body"
    finally:
        shutil.rmtree(d, ignore_errors=True)


# --- a refusal never carries an exception's text -----------------------------


def test_a_staging_failure_names_the_type_not_the_path(tmp_path, capsys, monkeypatch):
    """An OSError from os.mkdir/os.open carries the FILENAME, which is under the
    operator's home — the same class of value the refusal machinery exists to
    keep out of stderr. I removed `f.detail` from refusals for that reason and
    then reintroduced the leak here, one function away.
    """
    calls: list = []
    t, b = _file(tmp_path, "A real title", "Clean technical text.")

    def boom(data):
        raise OSError(28, "No space left on device", "/home/someoperator/tmp/issue-body-x")

    monkeypatch.setattr(fti, "_snapshot", boom)
    rc = _main(t, b, _scan_runner(calls))
    err = capsys.readouterr().err
    assert rc == 2, "nothing was posted, so this is a refusal (exit 2), not exit 1"
    assert "OSError" in err
    assert "/home/someoperator" not in err, "the refusal leaked the path"
    assert "No space left" not in err


def test_an_unreadable_draft_names_the_type_not_the_path(tmp_path, capsys):
    """Same class, pre-existing, in a block this change rewrites. The draft path
    is caller-supplied and routinely under a home directory."""
    calls: list = []
    t = tmp_path / "title.txt"
    t.write_text("A real title", encoding="utf-8")
    missing = "/home/someoperator/drafts/absent-body.md"
    rc = _main(str(t), missing, _scan_runner(calls))
    err = capsys.readouterr().err
    assert rc == 2
    assert "/home/someoperator" not in err, "the refusal leaked the draft path"
    assert "FileNotFoundError" in err


# The allowlist of interpolations that provably cannot carry a filesystem path.
# Each entry is an AST SHAPE, not a variable name, because a name says nothing
# about what it holds. Anything not matching one of these must have its whole
# message routed through `_redact_home`.
#
# Adding to this list is a decision someone can argue with in review. Adding a
# new unwrapped interpolation without touching it is not possible, which is the
# entire difference between this and the denylist it replaces.
# ── the emitter guard ────────────────────────────────────────────────────────
#
# WHY THE GUARD POINTS HERE AND NOT AT `Refused(...)`.
#
# The first version of this change guarded the CONSTRUCTORS: every interpolation
# inside a `Refused()` message had to be provably path-free or the message had
# to be wrapped. An adversarial audit measured what that covered, and the answer
# was thirteen of eighteen leak shapes ACCEPTED — `"x: " + str(exc)`,
# `"%s" % proc.stderr`, `"{}".format(exc.filename)`, a message built on the line
# before, a keyword argument, an aliased or dotted constructor. Every one of
# those is a different way to build a string, and there is no end to them.
#
# Worse, two live leaks reached stderr without constructing a `Refused` at all:
# the generic `ERROR: {exc}` handler (reproduced: an unreadable lock file put an
# absolute home path on stderr, the same path #2152 had just hardened one line
# earlier), and the `gh issue create` TIMEOUT cause, whose `TimeoutExpired`
# renders the whole argv including a `--body-file` path under the home.
#
# So the guard was pointed at the other end. Strings are produced in an OPEN
# set of ways and consumed by a CLOSED set of five `print` calls. Redaction now
# happens at those five, and this checks that it stays that way. A new refusal
# written next year in a spelling nobody anticipated is covered, because it has
# to come out of one of these.


def _emitter_offenders(source: str) -> list[tuple[int, str]]:
    """Every `print(...)` whose first argument is neither a plain constant nor
    routed through `_redact_home(...)`.

    THE ONE AND ONLY implementation of this check. An earlier version had the
    test call a near-copy of its own loop, which meant the copy proved the
    predicate worked while nothing proved the real guard USED it — replacing
    the guard's verdict with `pass` left twelve tests green. Both the
    real-module assertion and the synthetic cases below call this function, so
    there is nothing to drift.

    SCOPE, stated rather than implied, because an enumeration that looks total
    and is not is how the first version of this guard went wrong. It matches
    `print(...)` BY NAME. It would not see `sys.stdout.write(...)`, an aliased
    or rebound `print`, `os.write(1, ...)`, or a subprocess inheriting stdout.
    MEASURED against the module today: five `print` calls and no other path to
    a user-visible stream -- the one `os.write` is a temp-file descriptor for
    the scanned body, not an output stream. Treat this as the spellings checked
    so far, not a closed set; the denominator cell below is what notices if the
    walk stops finding them.
    """
    offenders: list[tuple[int, str]] = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "print"):
            continue
        if not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant):
            continue
        if (
            isinstance(first, ast.Call)
            and isinstance(first.func, ast.Name)
            and first.func.id == "_redact_home"
        ):
            continue
        offenders.append((node.lineno, ast.unparse(first)[:90]))
    return offenders


def test_every_emitter_routes_through_the_redactor():
    """The closed set, checked against the real module."""
    src = _SCRIPT.read_text(encoding="utf-8")
    offenders = _emitter_offenders(src)
    assert not offenders, (
        "print() reaches a user-visible stream without redaction:\n"
        + "\n".join(f"  line {ln}: {expr}" for ln, expr in offenders)
        + "\n\nWrap the argument in _redact_home(...). It is idempotent, so "
        "wrapping something already redacted upstream is harmless."
    )


def test_the_emitter_guard_has_a_denominator():
    """A derived set can be a SUBSET and pass forever. If the walk breaks,
    `offenders` is empty for the wrong reason and the cell above goes quiet."""
    src = _SCRIPT.read_text(encoding="utf-8")
    prints = [
        n
        for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "print"
    ]
    assert len(prints) >= 5, (
        f"only {len(prints)} print() calls found — the extraction is broken, so "
        "an empty offender list proves nothing"
    )


def test_the_emitter_guard_rejects_what_it_should():
    """The VERDICT, not just the predicate.

    Every case is a spelling the replaced constructor-guard accepted. If any of
    these returns no offender, the polarity has inverted back.
    """
    cases = {
        "bare exception": 'print(f"failed: {exc}")',
        "concatenation": 'print("failed: " + str(exc))',
        "percent format": 'print("failed: %s" % proc.stderr)',
        "str.format": 'print("at {}".format(exc.filename))',
        "a name built earlier": 'msg = f"at {p}"\nprint(msg)',
        "stderr stream": 'print(f"at {p}", file=sys.stderr)',
        "a method call": 'print(f"at {path.resolve()}")',
    }
    missed = [label for label, src in cases.items() if not _emitter_offenders(src)]
    assert not missed, f"the guard admitted an unredacted emitter: {missed}"


def test_the_emitter_guard_admits_what_it_should():
    """A guard that rejects everything is a broken parser, and it would pass
    the cell above for the wrong reason."""
    cases = {
        "wrapped": 'print(_redact_home(f"failed: {exc}"))',
        "wrapped to stderr": 'print(_redact_home(msg), file=sys.stderr)',
        "a plain constant": 'print("nothing to see")',
        "no arguments": "print()",
    }
    wrongly = {label: _emitter_offenders(src) for label, src in cases.items() if _emitter_offenders(src)}
    assert not wrongly, f"the guard rejected a safe emitter: {wrongly}"


def test_neutering_the_guards_verdict_is_caught():
    """The failure that made the previous guard worthless, pinned.

    Its verdict was never exercised: the test asserted on an accumulator the
    real loop never wrote to, so replacing `offenders.append(...)` with `pass`
    left every guard cell green. Here the rejection cells call the SAME
    function the real-module cell calls, so a verdict that stops recording
    fails them — which is what this asserts, on the function itself.
    """
    assert _emitter_offenders('print(f"{exc}")'), "the verdict must record an offender"
    assert not _emitter_offenders('print("plain")'), "and must not invent one"


def test_the_redactor_replaces_the_home_prefix_and_keeps_the_rest():
    """The substitution is the point: dropping the path would lose the
    diagnostic, which is why these sites were not fixed the way #2152 was."""
    home = str(Path.home())
    text = f"open {home}/tmp/draft.md: not a directory"
    out = fti._redact_home(text)
    assert home not in out, out
    assert out == "open ~/tmp/draft.md: not a directory", out


def test_the_redactor_leaves_a_root_home_alone(monkeypatch):
    """A home of `/` would otherwise turn every absolute path into nonsense,
    and such an install has no account name in it to protect."""
    monkeypatch.setattr(fti.Path, "home", staticmethod(lambda: Path("/")))
    text = "open /etc/hosts: permission denied"
    assert fti._redact_home(text) == text


def test_the_redactor_never_raises_when_home_is_unresolvable(monkeypatch):
    """A refusal must not fail while trying to make itself safe."""

    def boom():
        raise RuntimeError("could not resolve home")

    monkeypatch.setattr(fti.Path, "home", staticmethod(boom))
    assert fti._redact_home("some text") == "some text"


def test_the_redactor_does_not_eat_a_different_account_or_a_url():
    """Anchored substitution, bound.

    MEASURED with a bare `str.replace` and a home of `/home/jay`:
    `cannot read /home/jayson/keys/id_rsa` became `cannot read ~son/keys/...`.
    That half-destroys ANOTHER account's name and names a file that does not
    exist — worse than the leak, in the one direction that costs a debugging
    round. A URL containing the same characters was mangled identically.
    """
    real = str(Path.home())
    cases = [
        (f"cannot read {real}son/keys/id_rsa", f"{real}son", "a sibling account"),
        (f"see https://example.invalid{real}/docs/x", f"{real}/docs", "a url"),
        (f"open /var{real}/tmp/b.md failed", f"/var{real}", "a different mount"),
    ]
    for text, must_survive, label in cases:
        out = fti._redact_home(text)
        assert must_survive in out, f"{label}: substitution was not anchored — {out}"
    # ...and the real thing is still redacted, or the cell above passes by
    # simply doing nothing.
    assert fti._redact_home(f"open {real}/tmp/b.md failed") == "open ~/tmp/b.md failed"
    assert fti._redact_home(f"open {real} failed") == "open ~ failed"


def test_the_redactor_handles_a_path_ending_a_sentence():
    """`gh` writes diagnostics as sentences.

    The first anchored version required a separator or end-of-string after the
    home, so `failed to read <home>.` kept the period out of the boundary and
    the account name went into the refusal unredacted. Terminal punctuation
    ends a token too — but only when whitespace or the end follows it, or
    `<home>.config` (a different directory) would be rewritten.
    """
    real = str(Path.home())
    for text in (f"failed to read {real}.", f"see {real}. Next", f"under {real}!", f"q {real}?"):
        out = fti._redact_home(text)
        assert real not in out, f"a path ending a sentence leaked: {out}"
        assert "~" in out, out
    # The control that stops the boundary from being widened into a bug.
    for text in (f"dir {real}.config/x", f"sib {real}son/keys"):
        assert fti._redact_home(text) == text, f"a different directory was rewritten: {text}"


def test_the_boundary_tradeoff_is_asymmetric_on_purpose():
    """Almost every byte is legal in a POSIX path, so nothing in the text can
    prove where one ends. Erring one way MANGLES a valid diagnostic; erring the
    other LEAKS the account name. Leaking is worse, so ambiguity resolves toward
    redaction — and both halves of that choice are pinned here, because a later
    reader will otherwise "fix" one side and silently break the other.

    MEASURED: an earlier boundary treated `:`, `;`, `,`, `'`, `"` and `)` as
    always-terminating, and rewrote six of twelve near-miss shapes — `<home>:2`
    became `~:2`, naming a path that does not exist.
    """
    real = str(Path.home())
    # Punctuation that occurs INSIDE real directory names terminates only when
    # whitespace or the end follows it.
    for text in (f"read {real}:2 failed", f"read {real};x failed", f"read {real},v failed"):
        assert fti._redact_home(text) == text, f"a real sibling was rewritten: {text}"
    # Quote and paren always terminate — ACCEPTED as the lossy side, because
    # diagnostics quote paths and requiring whitespace after the quote would
    # miss that and leak.
    for text in (f"open '{real}': denied", f'q "{real}" x', f"see ({real})"):
        out = fti._redact_home(text)
        assert real not in out, f"a quoted path leaked: {out}"


def test_the_emitter_guard_rejects_a_call_that_is_not_the_redactor():
    """The guard admits a wrapped emitter by the wrapper's NAME. A cell that
    only ever wraps with `_redact_home` cannot tell that from admitting any
    call at all."""
    assert _emitter_offenders('print(scrub(f"at {p}"))'), (
        "only _redact_home may satisfy the guard"
    )
    assert _emitter_offenders('print(str(exc))'), "a bare conversion is not redaction"
    assert not _emitter_offenders('print(_redact_home(f"at {p}"))')


def test_the_redactor_is_idempotent():
    """`cause` reaches `_reconcile_uncertain_create` already redacted from the
    create path and is redacted again on the way out. That is only safe if a
    second pass is a no-op -- a normalising helper applied twice is exactly the
    shape that bites."""
    home = str(Path.home())
    once = fti._redact_home(f"open {home}/a/b.md failed")
    assert fti._redact_home(once) == once, once


def test_an_import_error_naming_a_module_file_is_redacted():
    """MEASURED, and it corrects the note that exempted this site as carrying
    only "a module name": an ImportError of the `cannot import name X from Y`
    form renders the module's absolute __file__."""
    home = str(Path.home())
    text = (
        "cannot import name 'scan_prose' from 'genesis.contribution.sanitize' "
        f"({home}/genesis/src/genesis/contribution/sanitize.py)"
    )
    out = fti._redact_home(text)
    assert home not in out, out
    assert "~/genesis/src" in out, out


def test_a_gh_failure_does_not_write_a_home_path_to_the_refusal():
    """End to end through the real `_gh_json`, with the shape `gh` actually
    produces: a config-load error naming an absolute path under the home."""
    home = str(Path.home())

    def run(argv):
        return _proc(
            returncode=1,
            stderr=f"failed to load config: open {home}/.config/gh/config.yml: not a directory",
        )

    with pytest.raises(fti.Refused) as excinfo:
        fti._gh_json(run, ["gh", "repo", "view", "--json", "nameWithOwner"])
    msg = str(excinfo.value)
    assert home not in msg, f"the refusal leaked the home path: {msg}"
    assert "~/.config/gh/config.yml" in msg, f"the diagnostic was lost: {msg}"


def test_a_failed_create_does_not_echo_the_draft_path_from_the_home():
    """`create_issue` puts the caller-supplied --body-file into argv, and `gh`
    echoes it back on failure. The draft routinely lives under the home."""
    home = str(Path.home())
    body_path = f"{home}/tmp/drafts/body.md"

    def run(argv):
        joined = " ".join(argv)
        if "issue create" in joined:
            return _proc(returncode=1, stderr=f"could not read {body_path}")
        # The duplicate check reads NDJSON, one object per line -- an empty
        # listing is no lines at all, not "[]".
        return _proc(stdout="")

    with pytest.raises((fti.Refused, fti.Indeterminate)) as excinfo:
        fti.create_issue("Org/Repo", "a title", body_path, ["area:other"], run)
    msg = str(excinfo.value)
    assert home not in msg, f"the refusal leaked the draft path: {msg}"


# --- the sentinel contract, which nothing bound ------------------------------
#
# _INFRASTRUCTURE_DETAILS is a cross-MODULE string contract: the sentinels are
# minted in src/genesis/contribution/sanitize.py and consumed here by string
# equality. Renaming one on either side silently kills BOTH the message
# pass-through and the interpreter hint together, and the operator with the
# wrong interpreter is then told their draft contains a secret. This is the
# whole replacement for the cut venv re-exec, and it had no test at all.


def test_every_infrastructure_sentinel_is_still_minted_by_sanitize():
    """ALLOWLIST polarity against the producer, derived not copied.

    Asserts each sentinel this module keys on still appears as a `detail=`
    value in sanitize.py. A rename there fails HERE, rather than degrading a
    refusal into an unactionable one in production.
    """
    src = (
        Path(__file__).resolve().parents[2] / "src" / "genesis" / "contribution" / "sanitize.py"
    ).read_text(encoding="utf-8")
    minted = set(re.findall(r'detail="([a-z_]+)"', src))
    missing = fti._INFRASTRUCTURE_DETAILS - minted
    assert not missing, (
        f"sentinel(s) {sorted(missing)} are no longer minted by sanitize.py — "
        "the message pass-through and the interpreter hint both go dead silently"
    )


@pytest.mark.parametrize("sentinel", sorted(fti._INFRASTRUCTURE_DETAILS))
def test_each_infrastructure_sentinel_renders_its_message(sentinel):
    """The whole point of the allowlist: these carry no scanned text, so their
    message is what an operator needs. One case per sentinel, so adding one
    without a rendering decision is visible."""
    f = SimpleNamespace(
        kind=SimpleNamespace(value="secret"),
        message="a message the operator needs",
        detail=sentinel,
        scanner="detect-secrets",
        line=1,
    )
    out = fti._describe_finding(f, "body")
    assert "a message the operator needs" in out
    assert "content withheld" not in out


def test_a_content_finding_never_renders_its_message():
    """The complement, and the security half. Any detail NOT in the allowlist
    is treated as scanned text."""
    f = SimpleNamespace(
        kind=SimpleNamespace(value="portability"),
        message="Portability hit: absolute /home/<user>/genesis path",
        detail="Repro: run it from /home/someoperator/genesis",
        scanner="portability",
        line=3,
    )
    out = fti._describe_finding(f, "body")
    assert "someoperator" not in out
    assert "content withheld" in out
    assert "in the body line 3" in out


def test_the_interpreter_hint_keys_on_the_sentinel_not_the_wording():
    """Keyed on `missing_binary`, so rewording sanitize's message cannot drop
    the hint — the failure mode that made the earlier wording-based check
    fragile."""
    reworded = SimpleNamespace(
        kind=SimpleNamespace(value="secret"),
        message="completely different wording that omits the usual phrase",
        detail="missing_binary",
        scanner="detect-secrets",
        line=1,
    )
    assert ".venv/bin/python" in fti._interpreter_hint([reworded])
    other = SimpleNamespace(
        kind=SimpleNamespace(value="portability"),
        message="x",
        detail="something else",
        scanner="portability",
        line=1,
    )
    assert fti._interpreter_hint([other]) == ""


# --- the locator has to be right, because it is all that is left -------------


def test_the_reported_line_is_native_to_the_field(tmp_path, capsys):
    """Content is withheld by design, so the FIELD and the LINE carry the whole
    actionability load — and they were wrong.

    Concatenating title and body put the title on line 1 and shifted every body
    line by one, so a hit on body line 3 was reported as line 4. The author
    opens the draft, reads a clean line, and edits the wrong text. Scanning each
    field separately makes the number native to the field it names.
    """
    calls: list = []
    body = "line one is clean\nline two is clean\nRepro: /home/someoperator/genesis here"
    t, b = _file(tmp_path, "A clean title", body)
    rc = _main(t, b, _scan_runner(calls))
    err = capsys.readouterr().err
    assert rc == 2
    assert "in the body line 3" in err, err
    assert "line 4" not in err


def test_a_title_finding_is_named_as_the_title(tmp_path, capsys):
    """The other half of the same fix: a hit in the title says so, rather than
    sending the author to line 1 of the body."""
    calls: list = []
    t, b = _file(tmp_path, "Broken on /home/someoperator/genesis", "A clean body.")
    rc = _main(t, b, _scan_runner(calls))
    err = capsys.readouterr().err
    assert rc == 2
    assert "in the title" in err, err



def test_a_body_without_premise_answers_or_a_summary_is_refused(tmp_path):
    """The script calls gh from Python, which no hook sees, so it applies the
    filing hook's two checks itself, after the privacy scan and before any network
    call: nothing is posted, exit 2."""
    reason = fti.premise_refusal("Just a short note about the thing.")
    assert "## Premise checks" in reason and "plain-words summary" in reason
    assert fti.premise_refusal(_GOOD_BODY) == ""
    form_only = _GOOD_BODY.split("## Premise checks", 1)[1].join(["## Premise checks", ""])
    only = fti.premise_refusal(form_only)
    assert "plain-words summary" in only and "## Premise checks` section" not in only


def test_a_body_without_its_narrative_sections_is_refused():
    """The sections rule (owner, 2026-12-01) applies here as in the filing hook."""
    bare = _GOOD_BODY.split("## What happens", 1)[0] + "## Premise checks" + (
        _GOOD_BODY.split("## Premise checks", 1)[1]
    )
    reason = fti.premise_refusal(bare)
    assert "`## What happens` and `## Expected`" in reason
    assert "plain-words summary" not in reason
    assert fti.premise_refusal(_GOOD_BODY) == ""


def test_a_repeated_axis_flag_is_refused_not_last_one_wins(tmp_path, capsys):
    """The hook refuses two values on one axis; the script must not quietly keep the last."""
    t, b = tmp_path / "t.txt", tmp_path / "b.md"
    t.write_text("x"), b.write_text("y")
    with pytest.raises(SystemExit):
        fti.main(["--title-file", str(t), "--body-file", str(b), "--kind", "kind:defect",
                  "--kind", "kind:defect", "--area", "area:memory", "--source", "source:session",
                  "--priority", "priority:low", "--difficulty", "help wanted"], lambda argv: None)
    assert "--kind given more than once" in capsys.readouterr().err


# -- the Evidence section and Cause line (#5345; spec R-40 to R-43, R-45) -------

_NO_EVIDENCE = _GOOD_BODY.replace(
    _GOOD_BODY[_GOOD_BODY.index("## Evidence") : _GOOD_BODY.index("## Premise checks")], ""
)
_TABLED = "0123abc"


def test_evidence_a_body_without_it_is_refused_and_nothing_is_posted(tmp_path, capsys):
    t, b = _draft(tmp_path, _NO_EVIDENCE)
    calls: list = []
    assert _main(t, b, _scan_runner(calls)) == 2
    assert "no `## Evidence` section" in capsys.readouterr().err
    assert not any("issue create" in " ".join(c) for c in calls)


def test_evidence_a_defect_owes_a_cause_line(tmp_path, capsys, monkeypatch):
    body = _GOOD_BODY.replace(
        "Cause: confirmed: the guard diffs against HEAD, not the merge base (scripts/x.py)\n", ""
    )
    t, b = _draft(tmp_path, body)
    argv = [
        "--title-file", t, "--body-file", b, "--kind", "kind:defect", "--area", "area:other",
        "--source", "source:session", "--priority", "priority:normal",
        "--difficulty", "help wanted", "--dry-run",
    ]
    assert fti.main(argv, run=_scan_runner([])) == 2
    assert "needs a `Cause:` line" in capsys.readouterr().err
    t, b = _draft(tmp_path, _GOOD_BODY)
    argv[3] = b
    assert fti.main(argv, run=_scan_runner([])) == 0


def test_evidence_an_unloadable_rule_files_with_a_warning(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(fti, "_issue_evidence", lambda: None)
    t, b = _draft(tmp_path, _NO_EVIDENCE)
    assert _main(t, b, _scan_runner([])) == 0
    assert "Evidence section was not checked" in capsys.readouterr().err


def test_evidence_a_tabled_line_promotes_the_finding_after_filing(tmp_path, capsys, monkeypatch):
    seen = []
    rule = fti._issue_evidence()
    monkeypatch.setattr(rule, "promote", lambda fid, url, timeout: seen.append((fid, url)) or "done")
    body = _GOOD_BODY.replace("## Premise checks", f"Tabled: {_TABLED}\n\n## Premise checks", 1)
    t, b = _draft(tmp_path, body)
    assert _main(t, b, _scan_runner([])) == 0
    assert seen == [(_TABLED, "https://github.com/Org/Repo/issues/1")]
    assert "done" in capsys.readouterr().err


def test_evidence_a_validator_filing_only_prints_the_call(tmp_path, capsys, monkeypatch):
    rule = fti._issue_evidence()
    monkeypatch.setattr(rule, "promote", lambda *a, **k: pytest.fail("a validator wrote the DB"))
    body = _GOOD_BODY.replace("## Premise checks", f"Tabled: {_TABLED}\n\n## Premise checks", 1)
    t, b = _draft(tmp_path, body)
    assert _main(t, b, _creating_runner({}), *_VALIDATOR) == 0
    assert f'follow_up_update(follow_up_id="<the id starting {_TABLED}>"' in capsys.readouterr().err


def test_evidence_a_dry_run_promotes_nothing(tmp_path, monkeypatch):
    rule = fti._issue_evidence()
    monkeypatch.setattr(rule, "promote", lambda *a, **k: pytest.fail("a dry run promoted"))
    body = _GOOD_BODY.replace("## Premise checks", f"Tabled: {_TABLED}\n\n## Premise checks", 1)
    t, b = _draft(tmp_path, body)
    assert _main(t, b, _scan_runner([]), "--dry-run") == 0


def _reconciling_runner(found: int | None):
    """The create's response is lost (exit 1); the reconciling title lookup then
    finds issue ``found`` (the pre-create duplicate check found nothing)."""
    inner = _scan_runner([])
    lookups = []

    def run(argv):
        joined = " ".join(argv)
        if "issue create" in joined:
            return _proc(returncode=1, stderr="connection reset")
        if "gh api" in joined and "/issues?" in joined:
            lookups.append(1)
            if len(lookups) > 1 and found is not None:
                return _proc(json.dumps({"number": found, "title": "A real title"}) + "\n")
        return inner(argv)

    return run


def test_evidence_a_reconciled_filing_promotes_with_the_issue_url(tmp_path, capsys, monkeypatch):
    """A reconciled create returns display text (`Org/Repo#77 (reconciled: ...)`),
    never stored as the link: the follow-up gets issue 77's URL."""
    seen = []
    rule = fti._issue_evidence()
    monkeypatch.setattr(rule, "promote", lambda fid, url, timeout: seen.append((fid, url)) or "done")
    body = _GOOD_BODY.replace("## Premise checks", f"Tabled: {_TABLED}\n\n## Premise checks", 1)
    t, b = _draft(tmp_path, body)
    assert _main(t, b, _reconciling_runner(77)) == 0
    assert seen == [(_TABLED, "https://github.com/Org/Repo/issues/77")]
    assert "Org/Repo#77 (reconciled:" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("posted", "url"),
    [
        ("https://github.com/Org/Repo/issues/5", "https://github.com/Org/Repo/issues/5"),
        ("Org/Repo#77 (reconciled: gh exited 1, but the issue EXISTS)",
         "https://github.com/Org/Repo/issues/77"),
        ("Other/Repo#77 (reconciled: x)", None),
        ("Org/Repo#77", None),
        ("created, see the tracker", None),
    ],
)
def test_evidence_only_an_issue_url_is_ever_promoted(posted, url, capsys, monkeypatch):
    seen = []
    rule = fti._issue_evidence()
    monkeypatch.setattr(rule, "promote", lambda fid, u, timeout: seen.append(u) or "done")
    body = _GOOD_BODY.replace("## Premise checks", f"Tabled: {_TABLED}\n\n## Premise checks", 1)
    fti._promote_tabled(body, posted, "Org/Repo", validation=False)
    assert seen == ([url] if url else [])
    if url is None:
        err = capsys.readouterr().err
        assert "not completed, because the filing returned no issue URL" in err
        assert f'follow_up_update(follow_up_id="<the id starting {_TABLED}>"' in err


# -- area:gates note (owner, 2026-12-16): printed, never a refusal -------------------


def _note_run(tmp_path, capsys, area, *, extra_body=""):
    run = _label_runner(set(), [])
    t, b = _drafts(tmp_path)
    if extra_body:
        Path(b).write_text(_GOOD_BODY.replace("\n", f" {extra_body}\n", 1), encoding="utf-8")
    difficulty = [] if area == "area:gates" else ["--difficulty", "help wanted"]
    rc = fti.main(
        ["--title-file", t, "--body-file", b, "--kind", "kind:defect", "--area", area,
         "--source", "source:session", "--priority", "priority:normal", *difficulty,
         "--dry-run"],
        run,
    )
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def test_a_gate_file_filed_under_another_area_prints_the_note(tmp_path, capsys):
    rc, out, err = _note_run(
        tmp_path, capsys, "area:tooling", extra_body="See scripts/hooks/git_push_guard.py."
    )
    assert rc == 0 and "DRY RUN ok" in out
    assert "NOTE (issue area)" in err and "scripts/hooks/git_push_guard.py" in err


def test_a_gate_file_under_area_gates_prints_no_note(tmp_path, capsys):
    rc, _, err = _note_run(
        tmp_path, capsys, "area:gates", extra_body="See scripts/hooks/git_push_guard.py."
    )
    assert rc == 0 and "NOTE (issue area)" not in err


def test_a_body_naming_no_gate_file_prints_no_note(tmp_path, capsys):
    rc, _, err = _note_run(tmp_path, capsys, "area:tooling")
    assert rc == 0 and "NOTE (issue area)" not in err


def test_the_hook_and_the_filer_share_one_note():
    sys.path.insert(0, str(Path(fti.__file__).resolve().parent))
    import issue_gates_note  # noqa: PLC0415

    body = "Touches scripts/review_state.py."
    note = issue_gates_note.gates_note(["area:tooling"], "t", body, ["area:gates"])
    assert note and "scripts/review_state.py" in note
    assert issue_gates_note.gates_note(["Area:Gates"], "t", body, ["area:gates"]) is None
    assert issue_gates_note.gates_note(["area:tooling"], "t", "scripts/x.py only", ["area:gates"]) is None


@pytest.mark.parametrize(
    "text",
    [
        "./scripts/hooks/git_push_guard.py misreads it",
        "in ~/genesis/scripts/review_state.py",
        "(scripts/hooks/x.py).",
    ],
)
def test_the_note_finds_a_surface_path_inside_a_longer_token(text):
    sys.path.insert(0, str(Path(fti.__file__).resolve().parent))
    import issue_gates_note  # noqa: PLC0415

    assert issue_gates_note.gates_note(["area:tooling"], "t", text, ["area:gates"])


def test_the_note_ignores_a_surface_name_glued_to_another_word():
    sys.path.insert(0, str(Path(fti.__file__).resolve().parent))
    import issue_gates_note  # noqa: PLC0415

    assert issue_gates_note.gates_note(["area:tooling"], "t", "myscripts/hooks/x.py", ["area:gates"]) is None
