"""Shared fixtures for inline hook tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest


def _push_guard_instances(test_module) -> list[types.ModuleType]:
    """Every copy of ``git_push_guard`` the test module holds in its globals.

    Each test file loads its OWN copy, under its own name (``git_push_guard``,
    ``round_request_guard``, ``gpg_uut`` …) and mostly without registering it in
    ``sys.modules``, so a ``sys.modules`` lookup misses them. The test module's
    globals hold the copy it actually calls, whatever it is named."""
    if test_module is None:
        return []
    found = []
    for value in vars(test_module).values():
        path = getattr(value, "__file__", None) if isinstance(value, types.ModuleType) else None
        if (
            path
            and os.path.basename(path) == "git_push_guard.py"
            and hasattr(value, "_merge_deadline")
        ):
            found.append(value)
    return found


@pytest.fixture(autouse=True)
def _disarm_push_guard_deadline(request):
    """Start and end every hook test with no merge deadline armed (#2904).

    ``git_push_guard`` keeps its shared merge-path deadline in a module global.
    ``main()`` disarms it on exit, but tests also call gates such as
    ``_check_codex_round_escalation`` directly, and those arm it outside
    ``main()``. A deadline left armed expires ~45 s later and makes every later
    gh-backed call in that file raise, failing whichever test happens to run
    then. Reads the test module's globals; imports nothing."""
    guards = _push_guard_instances(getattr(request, "module", None))
    for guard in guards:
        guard._merge_deadline = None
    yield
    for guard in guards:
        guard._merge_deadline = None


@pytest.fixture(autouse=True)
def _fresh_proactive_writer():
    """Give every test its own BoundedStdout for the proactive memory hook.

    That hook holds its writer in a module-level singleton, which is right in
    PRODUCTION (one hook invocation per process) and wrong under pytest, where
    one module is imported once and every test would then share — and slowly
    spend — a single 9,800-character budget. The failure is the nastiest kind:
    the test that happens to run when the budget runs out sees its output CUT
    and fails for a reason that has nothing to do with what it asserts, and
    which test that is depends on collection order.

    Reset rather than reconstruct, so a test asserting on ``_writer()`` state
    (emitted totals, whether a cut happened) starts from zero.

    READS ``sys.modules``; DOES NOT IMPORT. An autouse fixture runs for every
    test in this directory, and importing the hook is not free: the module is an
    executable script whose import-time body calls ``load_dotenv`` on the real
    ``secrets.env`` and then ``sys.exit(0)`` when ``GENESIS_CC_SESSION=1``.
    MEASURED: with that variable set — which is exactly what a dispatched
    background session exports — importing here turned
    ``tests/test_hooks/test_file_context_hook.py`` from 5 passed into 5 ERRORS,
    in a file that has nothing to do with this hook. ``SystemExit`` does not
    inherit from ``Exception``, so no plausible ``except`` around the import
    would have contained it either.

    Looking the module up instead is not a weaker version of the same thing: a
    test module that needs the writer has already imported it AT COLLECTION,
    which happens before any fixture runs, so the lookup finds it whenever it
    matters. When it is absent there is no writer to reset and nothing to warn
    about — the previous revision warned on that path, which was noise for every
    test in this directory that legitimately never touches the hook.
    """
    pmh = sys.modules.get("proactive_memory_hook")
    if pmh is None:
        yield
        return
    pmh._OUT = None
    yield
    pmh._OUT = None


@pytest.fixture(autouse=True)
def _no_session_markers_inherited(monkeypatch):
    """Delete the session markers for EVERY hook test.

    The gates read who is present from these markers (``_session_kind``): a
    dispatched session carries ``GENESIS_CC_SESSION``, an owner-attended one adds
    ``GENESIS_SESSION_SUPERVISED``, and a detached slot builder exports
    ``GENESIS_BUILDER_KEY``. A gate's remedy text and its refusals change with
    them, so a test that pins either would otherwise pass or fail by who runs
    the suite: a builder running these tests would see every remedy in its
    owner-absent form. A test that wants a marker sets it and wins; a hook run
    as a subprocess inherits the scrubbed environment."""
    for var in ("GENESIS_CC_SESSION", "GENESIS_SESSION_SUPERVISED", "GENESIS_BUILDER_KEY"):
        monkeypatch.delenv(var, raising=False)
    yield


@pytest.fixture(autouse=True)
def _scrub_actions_self_workflow(monkeypatch):
    """Delete the Actions job-identity vars for EVERY hook test.

    ``_pr_ci_status`` drops rollup entries from the RUNNING workflow/job when it
    detects ``GITHUB_ACTIONS``+``GITHUB_WORKFLOW``/``GITHUB_JOB`` (the
    self-exclusion that keeps the gate's own check-run from deadlocking on
    itself, issue #1670). Hook tests run INSIDE the repo's CI workflow, where
    those vars mean "CI"/"test" — so a fixture rollup carrying
    ``workflowName: "CI"`` or a check named ``test`` would be filtered out by
    the very env the test cannot see, and green/absent verdicts would flip on
    the Actions environment and nowhere else. Scrub them: tests for the
    exclusion setenv the vars themselves and win. Local runs had none of them →
    unchanged."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_WORKFLOW", raising=False)
    monkeypatch.delenv("GITHUB_JOB", raising=False)
    yield


@pytest.fixture(autouse=True)
def _pin_required_ci_workflows(monkeypatch):
    """Pin the merge gate's required-CI-workflow identity policy to the shipped
    default ("CI") for EVERY hook test. The required set is config-driven from the
    host's ``~/.genesis/config/genesis.yaml`` (see git_push_guard.
    _required_ci_workflows), so without this pin any test that seeds a green CI
    rollup would have its green-vs-incomplete verdict depend on the dev box's local
    config and go non-deterministic — a flaky-by-environment security-gate test is
    how a real regression gets waved through as "known flake". Config-path behavior
    has its own tests (TestRequiredCiWorkflowsConfig), which delete this seam;
    per-test overrides (e.g. "CodeQL") simply setenv later and win."""
    monkeypatch.setenv("_TEST_REQUIRED_CI_WORKFLOWS", "CI")
    yield


@pytest.fixture(autouse=True)
def _pin_hook_ask_policy(monkeypatch):
    """Pin the install-local ask policy to "nothing declared" for EVERY hook test.

    ``hook_ask_policy`` reads the host's ``~/.genesis/config/genesis.yaml``, so a
    developer who silences a prompt on their own box silently changes what these
    tests assert. MEASURED 2026-09-25, and this fixture exists because of it:
    setting ``hooks.asks.secrets_env: off`` on one install turned six passing
    ``test_secrets_env_access_guard`` assertions red — the guard (in an earlier
    shape of this knob) was correctly returning an ``allow`` the tests had no
    idea was possible; today it returns no decision, which reddens them the
    same way. The
    suite had passed on that same box an hour earlier, before the config line
    was written, so nothing about the test run itself signalled the dependency.

    The exposure is wider than the tests that assert an ask. These guards are
    driven through ``subprocess.run`` in several files, and a child inherits the
    parent's environment — so pinning the seam here reaches the subprocess tests
    too, which patching individual call sites would not do for the next file
    someone adds. "Absent in CI" is true of a GitHub runner and false of a
    self-hosted install running its own suite, which is this repo's documented
    dev workflow.

    Empty string, not unset: the reader treats a SET-but-empty seam as "no policy
    declared" and skips the config file entirely, whereas unsetting it would send
    the reader back to the host's real file. Tests that exercise the config-file
    path (the ``config_file`` fixture in ``test_hook_ask_policy``) delete this seam and redirect
    the module's path constant at a tmp file; per-test overrides simply setenv
    later and win.
    """
    monkeypatch.setenv("_TEST_HOOK_ASK_POLICY", "")
    yield


@pytest.fixture(autouse=True)
def _hermetic_commit_lookup(monkeypatch):
    """Give EVERY hook test an empty repo-wide commit lookup by default.

    The freshness gate resolves a clean Codex signal's abbreviated id across the
    repository; without this pin a test that never mentions commits would make a
    live ``gh`` call. Empty resolves nothing, so no clean signal is accepted and
    every test keeps the verdict it was written against. Tests of the clean signal
    set ``_TEST_GH_COMMIT_AT_PREFIX`` themselves."""
    monkeypatch.setenv("_TEST_GH_COMMIT_AT_PREFIX", "")
    monkeypatch.setenv("_TEST_GH_CODEX_SIGNAL", "")
    yield


#: A readable base-change history with no base change: the GraphQL answer
#: ``_base_change_ready_at`` parses as "the base never changed".
NO_BASE_CHANGE = json.dumps(
    {"data": {"repository": {"pullRequest": {"timelineItems": {"filteredCount": 0, "nodes": []}}}}}
)


@pytest.fixture(autouse=True)
def _hermetic_base_changes(monkeypatch, request):
    """Give EVERY hook test a PR whose base never changed, and a fresh memo.

    The freshness gate and the substitute lookup read the PR's base-change history
    before accepting a review (a retarget voids reviews posted before its
    cool-down). Unpinned, each accepting test would make a live GraphQL call. A
    VALID empty answer, not an empty string: an unreadable history refuses, which
    would flip every passing freshness test. The memo is keyed by this seam's value
    too, but is cleared on every guard copy the test module holds so a test that
    drives the live path starts cold. Tests of the rule set the seam themselves."""
    monkeypatch.setenv("_TEST_GH_BASE_CHANGES", NO_BASE_CHANGE)
    guards = _push_guard_instances(getattr(request, "module", None))
    for guard in guards:
        cache = getattr(guard, "_BASE_CHANGE_CACHE", None)
        if cache is not None:
            cache.clear()
    yield
    for guard in guards:
        cache = getattr(guard, "_BASE_CHANGE_CACHE", None)
        if cache is not None:
            cache.clear()


@pytest.fixture(autouse=True)
def _hermetic_edit_history(monkeypatch):
    """Give EVERY hook test reviewer comments that nobody edited (#5001).

    The inline scan reads the edit history of every reviewer comment; without
    this pin a test carrying a bot comment would make a live GraphQL call.
    Tests of the edit check set ``_TEST_GH_EDIT_HISTORY`` themselves."""
    monkeypatch.setenv("_TEST_GH_EDIT_HISTORY", "clean")
    yield


@pytest.fixture(autouse=True)
def _hermetic_e2e_declaration(monkeypatch):
    """Keep the ADVISORY E2E read hermetic for EVERY hook test (§8.12).

    The reader shells out to ``gh pr view`` for the body and for ``createdAt``, so
    without this pin each test that drives the merge arm or its report would make a
    LIVE call: green on a dev box with gh authenticated and PR "1" answering, red in
    CI, and in both cases testing the network rather than the thing under test.

    Since 2026-09-06 the E2E reader is advisory, so ITS verdict cannot fail a merge
    and what this prevents for that gate is NOTE noise, not a false block.

    But do not read that as "nothing here can fail a merge" — an earlier version of
    this docstring said exactly that and it is FALSE. ``_TEST_GH_PR_BODY`` is a
    SHARED seam: ``_check_pin_receipts`` reads the same body via ``_pr_body_text``
    and DOES block. MEASURED 2026-09-06 — feeding it this fixture's body with a
    forward pin returns blocked=True ("CC pin moves FORWARD … but the PR body is
    missing 2 required gate receipt(s)"). So changing or deleting the default here
    silently changes what every pin-gate test in this directory is fed; edit it only
    with those tests in view.

    Still the hermetic default rather than a waiver: the E2E reader's own behaviour
    (every classification, both report directions, the cutoff, the degraded path) is
    exercised in tests/test_hooks/test_e2e_plan_gate.py, which overrides these per
    case; a later ``monkeypatch.setenv`` in any test wins over this one."""
    monkeypatch.setenv("_TEST_GH_PR_BODY", "E2E: none — hermetic default for hook tests\n")
    monkeypatch.setenv("_TEST_GH_PR_CREATED_AT", "2099-01-01T00:00:00Z")
    yield


@pytest.fixture(autouse=True)
def _hermetic_review_bodies(monkeypatch):
    """Give EVERY hook test an EMPTY review-body set by default.

    The inline finding scan reads a SECOND endpoint (``pulls/N/reviews``) for the
    outside-diff channel. Without this pin the fetch falls through to the shared
    paginated helper and is answered by whatever the test's ``subprocess.run``
    mock returns — which for the existing suites is the INLINE comments payload,
    a shape that happens to parse to zero findings. Those tests would then pass
    for an accidental reason and would start failing the day an unrelated fixture
    changed its payload.

    Empty is the honest default: a test that says nothing about outside-diff
    findings should see none. The channel's own behaviour — every severity, both
    fail directions, dedupe, and the dismissed-review rule — is exercised in
    tests/test_hooks/test_outside_diff_findings.py, which overrides this per case."""
    monkeypatch.setenv("_TEST_GH_PR_REVIEW_BODIES", "")
    yield


@pytest.fixture(autouse=True)
def _hermetic_check_runs(monkeypatch):
    """Pin the substitute lookup's check-run read (#4927) for EVERY hook test.

    ``_substitute_reviewers_at_head`` also asks GitHub for a reviewer's check run
    at the head. Unpinned, every substitute test would spawn a real ``gh`` call.
    No check runs is the honest default: a test that says nothing about them sees
    none. tests/test_hooks/test_check_run_substitute.py overrides it per case."""
    monkeypatch.setenv("_TEST_GH_CHECK_RUNS", '{"total_count": 0, "check_runs": []}')
    yield


@pytest.fixture(autouse=True)
def _hermetic_rounds_row(monkeypatch):
    """Pin the ``--check-pr`` ``rounds`` row for EVERY hook test.

    The row asks ``review_budget.evaluate_pr``, which reads GitHub over GraphQL.
    ``check_pr_report`` is driven 59 times across 8 hook test files, two of them
    as a SUBPROCESS, so the pin is an environment variable those children
    inherit. Without it each report test makes a live call: green on a dev box
    with gh authenticated, red in CI. The row's own rendering is tested in
    tests/test_hooks/test_review_rounds.py, which clears this per case."""
    monkeypatch.setenv("_TEST_ROUNDS_ROW", "hermetic (test pin)")
    yield


@pytest.fixture(autouse=True)
def _hermetic_terminal_budget(monkeypatch):
    """Pin the budget the past-terminal merge check reads (the merge arm and the
    ``terminal-head`` row of ``--check-pr``) to a readable one below terminal, for
    the reason above: unpinned, every merge test makes a live GraphQL call. The
    check itself is tested in tests/test_hooks/test_past_terminal_merge.py, which
    sets this per case."""
    monkeypatch.setenv(
        "_TEST_TERMINAL_BUDGET",
        '{"status": "ok", "terminal_state": "below", "terminal_head": null}',
    )
    yield


@pytest.fixture(autouse=True)
def _hermetic_route_lookups(monkeypatch):
    """Pin the past-terminal route lookups (a push destination's open PRs, and
    whether a PR or a comment's PR is open) to "none", for the reason above: the
    push path and every comment delete or edit would otherwise call gh live.
    tests/test_hooks/test_past_terminal_routes.py sets them per case."""
    monkeypatch.setenv("_TEST_GH_BRANCH_PRS", "{}")
    monkeypatch.setenv("_TEST_GH_PR_STATE", "{}")
    yield


@pytest.fixture(autouse=True)
def _hermetic_delivery_row(monkeypatch):
    """Pin the ``--check-pr`` ``delivery`` row for EVERY hook test, for the reason
    above: the row reads the PR's comments and a GraphQL timeline, and report tests
    run as subprocesses too. tests/test_hooks/test_delivery_row.py clears it per case."""
    monkeypatch.setenv("_TEST_DELIVERY_ROW", "hermetic (test pin)")
    yield


@pytest.fixture(autouse=True)
def _hermetic_main_settled(monkeypatch):
    """Pin the ``main-settled`` row for EVERY hook test, for the reason above: the row
    reads main's CI runs and history, and report tests run as subprocesses too.
    tests/test_hooks/test_main_settled.py clears it per case."""
    monkeypatch.setenv("_TEST_MAIN_SETTLED", "ok (hermetic test pin)")
    yield


@pytest.fixture(autouse=True)
def _hermetic_squash_body_file(monkeypatch):
    """Keep ``--check-pr`` from writing its squash body file for EVERY hook test.

    When every gate passes, the report writes the body under ``~/tmp/merge-bodies``
    in the REAL home directory, and reads the PR body and commits to build it.
    Report tests whose commit seam includes their head would otherwise leave files
    in the install (MEASURED: one did). tests/test_hooks/test_squash_body_trailer.py
    clears this per case, with a temporary HOME."""
    monkeypatch.setenv("_TEST_SQUASH_BODY_FILE", "off")
    yield


@pytest.fixture(autouse=True)
def _hermetic_main_ci_note(monkeypatch):
    """Skip the ``--check-pr`` red-base NOTE's reads for EVERY hook test.

    The NOTE reads the PR's base ref and the base branch's CI runs; report tests
    run as subprocesses too, hence an environment variable. The NOTE is advisory
    and never moves a verdict. Its own behaviour is tested in
    tests/test_hooks/test_merge_gate_main_ci_note.py, which clears this per case."""
    monkeypatch.setenv("_TEST_MAIN_CI_NOTE", "off")
    yield


@pytest.fixture(autouse=True)
def _hermetic_main_reverts(monkeypatch):
    """Pin the ``--check-pr`` ``main-reverts`` row's commit read for EVERY hook test.

    The row reads ``pulls/N/commits`` first, so without this pin every test that
    drives ``check_pr_report`` makes a live call (some as a subprocess, hence an
    environment variable the children inherit). One NON-merge commit resolves the
    row to ``n/a`` before any further read, so no other seam is consulted and no
    existing verdict moves — the row is advisory and never counts toward one. Its
    own behaviour is tested in tests/test_hooks/test_merge_gate_main_reverts.py,
    which overrides this per case."""
    monkeypatch.setenv("_TEST_GH_PR_COMMITS", '{"sha": "' + "0" * 40 + '", "parents": 1}')
    yield


@pytest.fixture(autouse=True)
def _hermetic_stale_base_note(monkeypatch):
    """Switch off the ``--check-pr`` stale-base NOTE for EVERY hook test.

    The NOTE reads the PR head's CI runs, the base's commits and their files, so
    without this every test that drives ``check_pr_report`` would make live calls
    (some as a subprocess, hence an environment variable the children inherit). It
    is advisory and never moves a verdict. Its own behaviour is tested in
    tests/test_hooks/test_merge_gate_stale_base_note.py, which clears this per case."""
    monkeypatch.setenv("_TEST_STALE_BASE_NOTE", "off")
    yield


@pytest.fixture(autouse=True)
def _hermetic_rework(monkeypatch):
    """Pin the BLOCKING ``rework`` gate's sent-back list EMPTY for EVERY hook test.

    The gate reads ``gh pr list --label needs-rework`` (and the architecture label)
    first, in both the ``--check-pr`` report and the merge arm, so without this pin
    every test driving either one makes a live call (some as a subprocess, hence an
    environment variable the children inherit). An empty list makes every PR ``n/a``
    unless its body declares a replacement: a declared reference then falls to a
    timeline read, whose seam is pinned empty here so it reads as UNREADABLE rather
    than reaching the network. No existing test body declares one. The gate's own
    behaviour is tested in tests/test_hooks/test_rework_gate.py, which overrides
    these per case."""
    monkeypatch.setenv("_TEST_GH_REWORK_SENT_BACK", "")
    monkeypatch.setenv("_TEST_GH_REWORK_TIMELINE", "{}")
    monkeypatch.setenv("_TEST_GH_REWORK_ACK", "{}")
    # The rebuild's author, read only for a non-maintainer acknowledgement: unreadable
    # unless a test names one, so nothing reaches the network.
    monkeypatch.setenv("_TEST_GH_PR_AUTHOR", "")
    yield


@pytest.fixture(autouse=True)
def _hermetic_outside_contribution(monkeypatch):
    """Pin the leaks exemption's PR read to a FAILED read for every hook test.

    The scheduled-review gate asks whether a PR missing its leaks marker is an
    outside contribution, which is a live GraphQL call without this seam. A failed
    read means "not exempt", the gate's answer before the exemption existed, so no
    existing verdict moves. tests/test_hooks/test_leaks_outside_contribution.py
    overrides it per case."""
    monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", "__error__")
    yield


@pytest.fixture(autouse=True)
def _hermetic_base_advance(monkeypatch):
    """Hermetic defaults for the base-advance refinement of the freshness gate.

    When the raw ``reviewed...head`` compare reads SUBSTANTIAL, the gate now asks
    a second question — did the BRANCH change, or did its base advance under it?
    — which reads the base tip and the PR's own contribution. Without a seam both
    are LIVE ``gh`` calls: green on a dev box with gh authenticated, red in CI,
    and slow either way, so every existing freshness test would be testing the
    network.

    The contribution seam defaults to ``{}``, which resolves to None for any
    revision pair → the refinement declines to rescue → existing tests keep the
    exact verdicts they were written for. That is the fail-CLOSED direction, so
    the default cannot mask a regression by accidentally allowing something.
    Cases that exercise the refinement set both seams themselves and win."""
    monkeypatch.setenv("_TEST_GH_BASE_OID", "ba5e" * 10)
    monkeypatch.setenv("_TEST_GH_CONTRIBUTION", "{}")
    yield


class OffDiffLock:
    """Per-test record of whether a review finding was DISCOUNTED as off-diff.

    ``expected()`` is the opt-in for a test whose subject IS off-diff routing.
    """

    #: The one prefix that means "this finding was silently not scored".
    #: All three of ``_check_inline_review_findings``' discount lanes print it —
    #: CodeRabbit Critical/Major, Codex P1, Codex P2. Line numbers are
    #: deliberately omitted: they rot, and the lane LABELS are the durable
    #: anchor. ``TestOffDiffLockItself`` parametrizes over all three against the
    #: guard's real output, so a reworded label fails there rather than here.
    #:
    #: Deliberately NOT `[outside-diff `: that label belongs to the review-body
    #: channel on PR #1847, which is OPEN and unmerged as of 2026-09-08, and it
    #: prints for in-diff Majors too. (Checked on that branch: it adds no new
    #: `[off-diff ` lane, so this marker stays complete once it lands.) Also NOT
    #: the scoping-unavailable NOTE, whose path SCORES everything — the stricter
    #: direction, so it cannot manufacture a passing not-block assertion.
    MARKER = "[off-diff "

    def __init__(self) -> None:
        self._chunks: list[str] = []
        self._declared = False

    def expected(self) -> None:
        """Declare that off-diff routing is what this test is FOR."""
        self._declared = True

    def record(self, err: str) -> None:
        self._chunks.append(err)

    @property
    def declared(self) -> bool:
        return self._declared

    @property
    def routed_off_diff(self) -> bool:
        return self.MARKER in self.captured

    @property
    def captured(self) -> str:
        """Everything the guard wrote to stderr during this test."""
        return "".join(self._chunks)


@pytest.fixture(autouse=True)
def offdiff_lock(capsys, monkeypatch):
    """FAIL a hook test that silently discounted a finding as outside the diff.

    THE DEFECT THIS EXISTS FOR. The merge gate scores a review finding only when
    its path is in the PR's changed-file set; a finding on any other path is
    routed to the off-diff lane, surfaced as a NOTE and never scored
    (``_off_diff``, checked BEFORE the doc-path lever on both the P1 branch and
    the P2 branch). Tests pin that changed-file set with a FIXED allowlist
    (``_TEST_GH_PR_FILES``). So a test anchoring a finding on a path the
    allowlist forgot does not fail — it quietly routes off-diff, and a bare
    ``assert not block`` then passes VACUOUSLY, proving nothing about the
    exemption it is named for. Measured live on PR #1690.

    Until this fixture, the only defence was PROSE — a fixture docstring and a
    standing comment asking every not-block test to also assert its lane marker
    — and 3 tests already did not. A rule every call site must REMEMBER is a
    convention; this makes forgetting fail.

    MECHANISM, and why it is this one. The lane writes to stderr, and
    ``_check_inline_review_findings`` returns only ``(should_block, message)``,
    so the routing is invisible to the assertion. Reading ``capsys`` after
    ``yield`` does NOT work: ~20 of the exposed tests call ``readouterr()`` in
    the body, which DRAINS the buffer. Wrapping ``sys.stderr`` does not work
    either — MEASURED at 0 of 4 chunks recorded, because pytest reinstalls
    ``sys.stdout``/``sys.stderr`` per test PHASE, discarding a fixture-setup
    wrap before the call phase runs. Wrapping ``readouterr`` itself is what
    survives both: every drain is recorded, and a final drain at teardown
    catches what a test never read.

    THREE LIMITS, stated rather than papered over — and note the first is the
    only one that fails SILENTLY, which is why it is first:

    * **It fails OPEN.** A ``MARKER`` that no longer matches the guard's labels,
      or a pytest change that breaks the ``readouterr`` wrap, makes this fixture
      pass everything and say nothing — the exact shape it exists to stop, one
      layer up. That is the right trade (failing closed would break every hook
      test on any capture hiccup), but it means the lock's value rests entirely
      on ``TestOffDiffLockItself`` in test_merge_review_gate.py staying honest.
      Treat those tests as load-bearing machinery, not as coverage: they are all
      that stands between this fixture working and this fixture being inert.
    * It cannot see a guard run in a CHILD process — ``_run_guard``'s subprocess
      tests capture the child's stderr into a ``CompletedProcess``, which never
      passes through ``capsys``. No path-anchored finding lives there today, so
      the gap is currently empty; it is a gap all the same. Fails closed in the
      sense that matters: those tests are simply not covered, not wrongly passed.
    * Requesting ``capsys`` here makes it active for EVERY hook test, and pytest
      refuses ``capsys`` and ``capfd`` in one test — loudly, as a setup ERROR.
      Measured 0 uses of ``capfd``/``capsysbinary`` in all of ``tests/`` when
      this landed, so a future test needing ``capfd`` is what will collide, and
      the fix then is to narrow this fixture's scope, not to delete the opt-in.
    """
    lock = OffDiffLock()
    original = capsys.readouterr

    def _recording():
        result = original()
        lock.record(result.err)
        return result

    monkeypatch.setattr(capsys, "readouterr", _recording)
    yield lock
    # Whatever the test never drained is still the guard's output. Read it
    # through the ORIGINAL, which is valid whether or not the patch is undone.
    lock.record(original().err)
    if lock.routed_off_diff and not lock.declared:
        pytest.fail(
            "A review finding was routed to the OFF-DIFF lane, so it was never "
            "scored — any 'does not block' assertion in this test passed for "
            "that reason, not for the one the test is named for.\n"
            "  * If the finding is meant to be IN the PR's diff: add its path to "
            "the changed-file allowlist this test uses (_TEST_GH_PR_FILES).\n"
            "  * If off-diff routing IS this test's subject: call "
            "`offdiff_lock.expected()`.\n"
            f"stderr carrying the marker:\n{lock.captured.strip()}"
        )


def _load_settings() -> dict:
    """Load .claude/settings.json from the repo root."""
    here = Path(__file__).resolve()
    for ancestor in here.parents:
        candidate = ancestor / ".claude" / "settings.json"
        if candidate.exists():
            return json.loads(candidate.read_text())
    raise FileNotFoundError("Could not find .claude/settings.json in any parent directory")


def _find_hook_command(settings: dict, matcher: str) -> str:
    """Extract the command for a PreToolUse hook by matcher name.

    Handles both inline hooks (``bash -c '...'``) and external script paths.
    """
    pre_tool_hooks = settings.get("hooks", {}).get("PreToolUse", [])
    for entry in pre_tool_hooks:
        if entry.get("matcher") == matcher:
            hooks = entry.get("hooks", [])
            for hook in hooks:
                if hook.get("type") == "command":
                    cmd = hook["command"]
                    # Inline hooks start with "bash -c"; external scripts don't.
                    return cmd
    raise ValueError(f"No hook command found for matcher '{matcher}' in settings.json")


@pytest.fixture(scope="session")
def settings() -> dict:
    """Parsed .claude/settings.json."""
    return _load_settings()


@pytest.fixture(scope="session")
def bash_hook_command(settings: dict) -> str:
    """The inline bash -c command string for the Bash PreToolUse hook."""
    return _find_hook_command(settings, "Bash")


@pytest.fixture(scope="session")
def rm_rf_hook_command() -> str:
    """Command to run the destructive_command_guard.py script directly.

    The rm-rf guard is a separate Python script (not the inline bash hook).
    This fixture resolves the script path and returns a shell command that
    invokes it via the venv Python, matching how genesis-hook runs it.
    """
    here = Path(__file__).resolve()
    for ancestor in here.parents:
        script = ancestor / "scripts" / "hooks" / "destructive_command_guard.py"
        if script.exists():
            venv_python = ancestor / ".venv" / "bin" / "python"
            python = str(venv_python) if venv_python.exists() else "python3"
            return f"{python} {script}"
    raise FileNotFoundError("Could not find destructive_command_guard.py")


@pytest.fixture(scope="session")
def webfetch_hook_command(settings: dict) -> str:
    """The raw bash -c command string for the WebFetch PreToolUse hook."""
    return _find_hook_command(settings, "WebFetch")


def run_hook(
    hook_command: str, tool_input: dict, *, tool_name: str = "Bash"
) -> subprocess.CompletedProcess:
    """Run an inline hook command with the real CC payload on stdin.

    Mirrors how current Claude Code invokes PreToolUse hooks: the full payload
    (``{"tool_name": ..., "tool_input": {...}}``) is delivered as JSON on
    **stdin**, NOT via a ``CLAUDE_TOOL_INPUT`` env var (which CC no longer sets).
    The legacy env var is scrubbed so a stray value can't mask a regression.

    Args:
        hook_command: The full "bash -c '...'" command from settings.json.
        tool_input: The tool-input dict (nested under ``tool_input`` in the payload).
        tool_name: The tool name for the payload envelope (default "Bash").

    Returns:
        CompletedProcess with returncode, stdout, stderr.
    """
    payload = json.dumps(
        {"hook_event_name": "PreToolUse", "tool_name": tool_name, "tool_input": tool_input}
    )
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_TOOL_INPUT"}
    result = subprocess.run(
        hook_command,
        shell=True,
        input=payload,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return result
