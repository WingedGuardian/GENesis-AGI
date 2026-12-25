"""The merge gate's override sigils are advertised as "(logged)" — make that true.

Before this module, the gate told the operator that appending `# ci-override` was
"(logged)" and nothing anywhere wrote a record. The claim was false on every
surface: no writer under scripts/ or src/genesis/, and nothing on disk but the
hook-surface evidence directory.

Two constraints are inherited rather than invented, both from
``git_discard_guard.py`` (which is now the same writer — ``audit_jsonl``):

* The row is METADATA ONLY. ``_record_snapshots``' docstring refuses to persist
  the command because "the Bash payload can carry credentials … and this log is
  durable". An override sigil IS a trailing comment on a Bash command, so the
  only free text available here is command-line text. It never reaches the log.
* Records are own-user-only, created without a umask window. One file per
  flush, so there is no shared file to serialise and no lock.
"""

import importlib.util
import json
import os
import stat
import time
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_session_markers(monkeypatch):
    """The gate reads who is present from these markers. A test that wants one sets
    it; otherwise the run must not inherit the markers of the session running
    pytest, or the verdicts depend on who runs the suite."""
    for var in ("GENESIS_CC_SESSION", "GENESIS_SESSION_SUPERVISED", "GENESIS_BUILDER_KEY"):
        monkeypatch.delenv(var, raising=False)

_HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"
_spec = importlib.util.spec_from_file_location("git_push_guard_ovl", _HOOKS / "git_push_guard.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

HEAD = "a" * 40
OTHER = "c" * 40


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    p = tmp_path / "sub" / "merge_overrides"  # parent does NOT exist
    monkeypatch.setenv("GENESIS_MERGE_OVERRIDE_DIR", str(p))
    return p


def _files(directory):
    """Every record file, oldest first — the order the pruner also uses.

    REGULAR files only, without following links: a reader of this store must skip
    anything else, exactly as ``trim_dir_by_size`` does. A plain glob would try to
    read a symlink or FIFO planted in the directory, which is the very thing the
    writer's ``O_EXCL|O_NOFOLLOW`` refuses to write through.
    """
    if not directory.exists():
        return []
    return sorted(f for f in directory.glob("*.jsonl") if f.is_file() and not f.is_symlink())


def _rows(directory):
    """Every row across every file in the store, in file order then line order."""
    return [
        json.loads(line)
        for f in _files(directory)
        for line in f.read_text().splitlines()
        if line.strip()
    ]


def _note_and_flush(outcome="allowed", **kw):
    _mod._PENDING_OVERRIDES.clear()
    kw.setdefault("session_id", None)
    _mod._note_override(kw.pop("sigil", "ci-override"), **kw)
    _mod._flush_overrides(outcome)


SID = "5f1c2e3a-0b4d-4c5e-9f60-7a8b9c0d1e2f"


class TestWriter:
    def test_records_a_row(self, log_dir):
        _note_and_flush(waived="ci:red", pr="1525", repo="o/r", head=HEAD)
        (row,) = _rows(log_dir)
        assert row["sigil"] == "ci-override"
        assert row["pr"] == "1525"
        assert row["head"] == HEAD
        assert row["waived"] == "ci:red"
        assert row["outcome"] == "allowed"
        assert row["ts"]

    def test_creates_a_missing_parent_directory(self, log_dir):
        """A missing parent silently made the whole feature a no-op in the first cut."""
        assert not log_dir.parent.exists()
        _note_and_flush(waived="ci:red", pr="1", repo="o/r")
        assert len(_rows(log_dir)) == 1

    def test_appends_rather_than_truncates(self, log_dir):
        _note_and_flush(waived="ci:red", pr="1", repo="o/r")
        _note_and_flush(sigil="stale-review-override", waived="codex", pr="2", repo="o/r")
        assert [r["pr"] for r in _rows(log_dir)] == ["1", "2"]

    def test_one_row_per_sigil_on_a_multi_sigil_merge(self, log_dir):
        """A merge routinely carries several sigils; per-sigil rates must stay countable."""
        _mod._PENDING_OVERRIDES.clear()
        _mod._note_override(
            "stale-review-override", waived="codex", pr="9", repo="o/r", session_id=None
        )
        _mod._note_override(
            "scheduled-review-override", waived="sched", pr="9", repo="o/r", session_id=None
        )
        _mod._flush_overrides("allowed")
        assert sorted(r["sigil"] for r in _rows(log_dir)) == [
            "scheduled-review-override",
            "stale-review-override",
        ]

    def test_rejects_a_sigil_outside_the_closed_set(self, log_dir):
        """The sigil field is a closed set (shell_parse._KNOWN_SIGILS), never free text."""
        _note_and_flush(sigil="not-a-sigil", waived="ci")
        assert _rows(log_dir) == []

    def test_never_raises_on_an_unwritable_path(self, tmp_path, monkeypatch, capsys):
        """Best-effort: a logging failure must never break a merge — but it is LOUD."""
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("")
        monkeypatch.setenv("GENESIS_MERGE_OVERRIDE_DIR", str(blocker / "sub"))
        _note_and_flush(waived="ci:red", pr="1", repo="o/r")
        assert "[audit-log]" in capsys.readouterr().err

    def test_files_and_directory_are_own_user_only(self, log_dir):
        """The store sits in ``~/.genesis`` beside secrets, so both levels matter.

        Records carry local repo paths, branch names and PR numbers. The directory
        must not be listable by others and the files must not be readable by them.
        """
        _note_and_flush(waived="ci:red", pr="1", repo="o/r")
        assert stat.S_IMODE(log_dir.stat().st_mode) == 0o700
        for f in _files(log_dir):
            assert stat.S_IMODE(f.stat().st_mode) == 0o600, f

    def test_the_store_is_never_resolved_by_NAME_a_second_time(self, log_dir):
        """The property that survives the rewrite, and the reason for its shape.

        The design this replaces held a verified descriptor and then re-resolved the
        same path to inspect it — the generator behind most of its defects, because
        a name can be swapped between two resolutions. One file per flush removes the
        need entirely: the single open CREATES the file. Nothing here can be asserted
        behaviourally (both designs write identical bytes), so the property is
        asserted directly. Opening by DESCRIPTOR is fine and is the point.
        """
        import builtins

        real_open = builtins.open
        by_name: list[str] = []

        def only_by_fd(file, *a, **kw):
            if not isinstance(file, int):  # an int is a descriptor, not a name
                by_name.append(str(file))
            return real_open(file, *a, **kw)

        builtins.open = only_by_fd
        try:
            _note_and_flush(waived="ci:red", pr="1", repo="o/r")
        finally:
            builtins.open = real_open
        reopened = [p for p in by_name if p.startswith(str(log_dir))]
        assert not reopened, f"the log was resolved by name a second time: {reopened}"
        assert len(_rows(log_dir)) == 1, "the row itself must still be written"

    def test_a_planted_name_cannot_redirect_or_hang_the_write(self, log_dir):
        """The whole hazard class, in one test, against the shape that removes it.

        The previous design opened ONE well-known name, so a symlink planted there
        redirected the write and a FIFO there blocked the caller in the KERNEL —
        before any timeout could bound it, which on a verdict path is a fail-open.

        Here the open is ``O_CREAT|O_EXCL|O_NOFOLLOW``, so a name that already
        exists — as a symlink, a FIFO, or anything else — cannot be opened at all:
        it yields ``EEXIST`` and the next candidate name is tried. Both plants are
        placed at the first two candidates the writer will try, so it must step
        over both, touch neither, and still record the row promptly.
        """
        victim = log_dir.parent / "victim.txt"
        victim.parent.mkdir(parents=True, exist_ok=True)
        victim.write_text("untouched")
        log_dir.mkdir(parents=True, exist_ok=True)

        import audit_jsonl

        stamp, pid = audit_jsonl._stamp(), os.getpid()
        monkey = pytest.MonkeyPatch()
        monkey.setattr(audit_jsonl, "_stamp", lambda: stamp)
        try:
            (log_dir / f"{stamp}Z-{pid}-0.jsonl").symlink_to(victim)
            os.mkfifo(log_dir / f"{stamp}Z-{pid}-1.jsonl")
            started = time.monotonic()
            _note_and_flush(waived="ci:red", pr="1", repo="o/r")
            elapsed = time.monotonic() - started
        finally:
            monkey.undo()

        assert elapsed < 2.0, "a planted FIFO blocked the caller"
        assert victim.read_text() == "untouched", "the write was redirected through a symlink"
        (row,) = _rows(log_dir)
        assert row["pr"] == "1", "the row must still be recorded, at a later candidate name"

    def test_the_file_is_CREATED_restrictive_not_chmodded_afterwards(self, log_dir):
        """Pins the umask WINDOW, which a mode check structurally cannot see.

        A file created 0644 and chmodded to 0600 ends up at the same observable
        mode as one created 0600 — they differ only for the instants between the
        two calls, which is exactly the exposure ``open()``+``chmod`` has and
        ``os.open`` does not. Asserting the end state therefore passes on the
        insecure version, so this asserts the CREATE mode itself.

        This writer never chmods at all: the mode is applied at create and there is
        no second call, so the window does not exist. That makes the property
        cheaper to hold and this test the thing that keeps it true.
        """
        import audit_jsonl

        seen = {}
        real_open = audit_jsonl.os.open

        def spy(path, flags, mode=0o777):
            # O_CREAT only — a non-creating open carries a mode the kernel never
            # applies, and recording it would overwrite the create record.
            if flags & os.O_CREAT:
                seen[str(path)] = mode
            return real_open(path, flags, mode)

        audit_jsonl.os.open = spy
        try:
            _note_and_flush(waived="ci:red", pr="1", repo="o/r")
        finally:
            audit_jsonl.os.open = real_open
        # Keyed on the RECORD FILE's own INODE, not merely "some open happened":
        # recording only modes once let a sibling file satisfy this while the record
        # was insecure. The record is published by hard-linking the staging name, so
        # the record and its scrap ARE one inode — which is why the create mode
        # applies to the record even though the record's name was never opened. Map
        # by name so a sibling file still cannot stand in for it.
        created = _files(log_dir)
        assert created, "no record file was created"
        for f in created:
            staged = str(f)[: -len(".jsonl")] + audit_jsonl._STAGING_SUFFIX
            assert staged in seen, f"{f} was never created by an os.open: {sorted(seen)}"
            assert seen[staged] == 0o600, oct(seen[staged])
            # The end state too — the create mode is only the interesting half if the
            # publish did not relax it on the way through.
            assert stat.S_IMODE(f.stat().st_mode) == 0o600, oct(f.stat().st_mode)

    def test_the_SECOND_writer_of_waived_cannot_bypass_the_shape_check(self, log_dir):
        """Validation belongs at the chokepoint, not at each call site.

        ``waived`` has two writers — ``_note_override`` and ``_amend_note`` — and the
        shape check was originally added to the first one only, so the second wrote
        an unbounded string straight to a durable row. That is the same generator
        that produced this feature's round-over-round defects: a rule enforced per
        call site is a rule the next call site does not have.
        """
        _mod._PENDING_OVERRIDES.clear()
        _mod._note_override("ci-override", waived="ci:red", pr="1", repo="o/r", session_id=None)
        _mod._amend_note("ci-override", waived="x" * 300 + " 'token-shaped'")
        _mod._flush_overrides("allowed")
        (row,) = _rows(log_dir)
        assert row["waived"] == "", "an unvalidated waived reached a durable record"

    def test_a_valid_amended_waived_still_survives(self, log_dir):
        """The positive control: the chokepoint must not reject legitimate values."""
        _mod._PENDING_OVERRIDES.clear()
        _mod._note_override("ci-override", waived="ci", pr="1", repo="o/r", session_id=None)
        _mod._amend_note("ci-override", waived="ci:red")
        _mod._flush_overrides("allowed")
        assert _rows(log_dir)[0]["waived"] == "ci:red"

    def test_pending_rows_do_not_leak_between_flushes(self, log_dir):
        _note_and_flush(waived="ci:red", pr="1", repo="o/r")
        _mod._flush_overrides("allowed")  # nothing pending
        assert len(_rows(log_dir)) == 1


class TestOutcomeTagging:
    """A sigil that was typed and a sigil that let a merge through are different facts."""

    @pytest.mark.parametrize("outcome", ["allowed", "asked", "blocked", "error"])
    def test_outcome_is_recorded(self, log_dir, outcome):
        _note_and_flush(outcome, waived="ci:red", pr="1", repo="o/r")
        assert _rows(log_dir)[0]["outcome"] == outcome

    def test_an_outcome_outside_the_closed_set_is_refused(self, log_dir):
        """The tuple is enforcement, not documentation — same as ``sigil``."""
        _note_and_flush("probably-fine", waived="ci:red", pr="1", repo="o/r")
        assert _rows(log_dir) == []


class TestNoCredentialLeak:
    """The load-bearing test. A durable log must not persist command text."""

    def test_row_carries_no_command_or_comment_text(self, log_dir):
        secret = "ghp_EXAMPLETOKENVALUE1234567890"
        _note_and_flush(
            waived="ci:red",
            pr="1",
            repo="o/r",
            # A caller passing command text must not get it persisted, even by
            # accident — the writer builds the row from a fixed field set.
            **{"raw": f"gh pr merge 1 -H 'Authorization: {secret}'  # ci-override"},
        )
        text = "".join(f.read_text() for f in _files(log_dir))
        assert secret not in text
        assert "Authorization" not in text
        assert "gh pr merge" not in text

    def test_actor_cannot_be_forged_by_the_audited_command(self, log_dir, monkeypatch):
        """`actor` is the one field whose entire job is saying who did it.

        `getpass.getuser()` looks right and is wrong: it reads $LOGNAME/$USER
        FIRST and only then passwd. MEASURED with that version — `LOGNAME=...`
        set by the very command being audited was written into the row, so a
        merge could forge its own attribution.
        """
        monkeypatch.setenv("LOGNAME", "someone-else")
        monkeypatch.setenv("USER", "someone-else")
        _note_and_flush(waived="ci-status", pr="1", repo="o/r")
        assert _rows(log_dir)[0]["actor"] != "someone-else"

    def test_waived_is_a_closed_shape(self, log_dir):
        """MEASURED before the check: a 311-char `waived` carrying quotes and a
        token-shaped string was written to the row, while the docstring claimed
        every field was shape-checked. It names a gate class, so it is closed."""
        _note_and_flush(waived="X" * 300 + " ghp_secret", pr="1", repo="o/r")
        assert _rows(log_dir)[0]["waived"] == ""

    def test_a_real_gate_class_survives(self, log_dir):
        """Positive control: the shape must not reject the values production sends."""
        # The stale override's amended labels (#5028b-2): an earlier verdict stood
        # in (the longest label, 51 characters), or only the base was waived.
        earlier = "codex-freshness:earlier-" + "0123456789ab" + "+base-invariant"
        at_head = "codex-freshness:at-head-" + "0123456789ab" + "+base-invariant"
        for w in ("ci-status", "ci:red", "codex-freshness+base-invariant", earlier,
                  "base-invariant", at_head):
            _note_and_flush(waived=w, pr="1", repo="o/r")
        assert [r["waived"] for r in _rows(log_dir)] == [
            "ci-status",
            "ci:red",
            "codex-freshness+base-invariant",
            earlier,
            "base-invariant",
            at_head,
        ]

    def test_field_set_is_closed(self, log_dir):
        """The expected names are LITERAL here, deliberately.

        Comparing the row against ``_OVERRIDE_LOG_FIELDS`` compares production to
        production: adding ``reason`` to the tuple and populating it — the
        realistic way command text would ever reach this log — keeps that version
        green. Widening the row must fail a test and be a conscious edit here.
        """
        _note_and_flush(waived="ci:red", pr="1", repo="o/r")
        assert set(_rows(log_dir)[0]) == {
            "ts",
            "sigil",
            "outcome",
            "waived",
            "pr",
            "repo",
            "head",
            "actor",
            "session",
            "session_id",
        }

    @pytest.mark.parametrize(
        ("env", "kind"),
        [
            ({}, "terminal"),
            ({"GENESIS_CC_SESSION": "1"}, "dispatched"),
            ({"GENESIS_CC_SESSION": "1", "GENESIS_SESSION_SUPERVISED": "1"}, "attended"),
            ({"GENESIS_BUILDER_KEY": "b-1"}, "builder"),
        ],
    )
    def test_each_row_records_who_could_have_approved_it(self, log_dir, monkeypatch, env, kind):
        """Without this field the log could not tell an unattended session's
        override from the owner's (every row carried the same OS user)."""
        for var in ("GENESIS_CC_SESSION", "GENESIS_SESSION_SUPERVISED", "GENESIS_BUILDER_KEY"):
            monkeypatch.delenv(var, raising=False)
        for var, val in env.items():
            monkeypatch.setenv(var, val)
        _note_and_flush(waived="ci:red", pr="1", repo="o/r")
        assert _rows(log_dir)[0]["session"] == kind

    @pytest.mark.parametrize(
        ("value", "stored"),
        [
            ("5f1c2e3a-0b4d-4c5e-9f60-7a8b9c0d1e2f", "5f1c2e3a-0b4d-4c5e-9f60-7a8b9c0d1e2f"),
            ("ghp_notAnIdButATokenShapedString12345", ""),
            ("", ""),
        ],
    )
    def test_session_id_is_shape_checked(self, log_dir, monkeypatch, value, stored):
        monkeypatch.setenv("GENESIS_SESSION_ID", value)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        _note_and_flush(waived="ci:red", pr="1", repo="o/r")
        assert _rows(log_dir)[0]["session_id"] == stored

    def test_head_and_repo_are_shape_checked(self, log_dir):
        """`head` is whatever followed --match-head-commit — arbitrary typed text."""
        _note_and_flush(
            waived="ci:red",
            pr="1",
            repo='own\nrep/x"}{',
            head="ghp_notAShaButATokenShapedString12345",
        )
        row = _rows(log_dir)[0]
        assert row["head"] == ""
        assert row["repo"] == ""

    def test_pr_is_bounded_and_ascii(self, log_dir):
        """`pr` was the one field with no bound, and `str.isdigit()` was the wrong
        check twice: it accepts non-ASCII digits and imposes no length. That made an
        arbitrarily long row — and therefore a log-erasing trim — reachable."""
        _note_and_flush(waived="ci-status", pr="9" * 3000, repo="o/r")
        assert _rows(log_dir)[0]["pr"] == "", "an unbounded pr must not be stored"
        _mod._PENDING_OVERRIDES.clear()
        _mod._note_override(
            "ci-override", waived="ci-status", pr="١٢٣٤٥", repo="o/r", session_id=None
        )
        _mod._flush_overrides("allowed")
        assert _rows(log_dir)[1]["pr"] == "", "non-ASCII digits must not be stored"

    def test_a_real_pr_number_survives(self, log_dir):
        """Positive control: the bound must not reject the values production sends."""
        _note_and_flush(waived="ci-status", pr="1553", repo="o/r")
        assert _rows(log_dir)[0]["pr"] == "1553"

    def test_a_valid_head_and_repo_survive(self, log_dir):
        """Positive control: the shape check must not reject real values."""
        _note_and_flush(waived="ci:red", pr="1", repo="owner/repo-name.x", head=HEAD)
        row = _rows(log_dir)[0]
        assert row["head"] == HEAD
        assert row["repo"] == "owner/repo-name.x"


class TestWiredIntoTheMergePath:
    """E2E: the CALL SITES fire, not just the helper.

    A helper that works and is never called is indistinguishable from no helper at
    all — and that is exactly the state this change found the gate in. These drive
    the real ``main()`` with a real merge command.
    """

    def _drive(
        self,
        monkeypatch,
        command,
        *,
        ci="SUCCESS",
        mergeable="MERGEABLE",
        rounds=1,
        session_id=None,
    ):
        monkeypatch.delenv("CLAUDE_TOOL_INPUT", raising=False)
        monkeypatch.setenv("_TEST_GH_HEAD_SHA", HEAD)
        monkeypatch.setenv("_TEST_GH_BASE_REF", "main")
        monkeypatch.setenv("_TEST_GH_DEFAULT_BRANCH", "main")
        # NETWORK-FREE BY CONSTRUCTION. Without these three seams the Codex
        # freshness and scheduled-review gates issue live `gh api` reads against
        # the real repo, so these tests were both flaky and MEASURING SOMETHING
        # ELSE: four of them blocked on a real PR's review state while their
        # docstrings claimed to exercise "a real merge". Mirrors the seam set in
        # test_merge_gate_characterization.py, which is network-free by design.
        # ONE JSON OBJECT PER LINE, per `_codex_reviews`' documented seam contract.
        # `rounds` is the REAL round count (#2378): one review per DISTINCT head,
        # the last at HEAD so the merge path's freshness gate (which reads the
        # same seam) still sees a review at head, plus the `_TEST_REVIEW_BUDGET_*`
        # seams the evaluator reads, so `evaluate_pr` computes a budget instead of
        # degrading to `unknown`. The records carry no timestamp, so they count
        # under the pre-cutover rule: every head the primary reviewed.
        heads = [f"{n:040x}" for n in range(1, rounds)] + [HEAD]
        monkeypatch.setenv(
            "_TEST_GH_CODEX_REVIEWS",
            "\n".join(
                json.dumps(
                    {"login": "chatgpt-codex-connector[bot]", "commit_id": h, "state": "COMMENTED"}
                )
                for h in heads
            ),
        )
        monkeypatch.setenv("_TEST_REVIEW_BUDGET_HEAD", HEAD)
        # The review-request gate derives the repo with `gh repo view` unless
        # pinned: unauthenticated (a CI runner) that read fails, `evaluate_pr` is
        # never called, and the test silently measures the degrade path again.
        monkeypatch.setenv("_TEST_GH_DERIVED_REPO", "owner/repo")
        monkeypatch.setenv(
            "_TEST_REVIEW_BUDGET_COMMITS", "\n".join(json.dumps({"sha": h}) for h in heads)
        )
        monkeypatch.setenv("_TEST_REVIEW_BUDGET_FILES", json.dumps({"filename": "src/x.py"}))
        monkeypatch.setenv("_TEST_GH_CODEX_COMMENTS", "")
        monkeypatch.setenv(
            "_TEST_GH_SCHEDULED_COMMENTS",
            json.dumps(
                {
                    "login": "owner",
                    "author_association": "OWNER",
                    "body": "VERDICT: PASS\n"
                    f"<!-- genesis-scheduled-review: head={HEAD} kind=code-review -->\n"
                    f"<!-- genesis-scheduled-review: head={HEAD} kind=leaks -->",
                }
            ),
        )
        monkeypatch.setenv(
            "_TEST_GH_CI_ROLLUP",
            json.dumps([{"name": "t", "workflowName": "CI", "conclusion": ci}]),
        )
        monkeypatch.setattr(_mod, "_check_mergeable", lambda n, repo=None: mergeable)
        monkeypatch.setattr(
            _mod, "_check_pr_review_findings", lambda n, force=False, repo=None: (False, "")
        )
        monkeypatch.setattr(
            _mod, "_check_inline_review_findings", lambda n, force=False, repo=None, uncounted_out=None, head=None, **_kw: (False, "")
        )
        monkeypatch.setattr(
            _mod,
            "read_payload",
            lambda: {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": command},
                **({"session_id": session_id} if session_id else {}),
            },
        )
        return _mod.main()

    def test_a_broken_store_never_costs_the_verdict(self, monkeypatch, tmp_path):
        """The one property whose violation is catastrophic, asserted not argued.

        ``_flush_overrides`` runs in ``main()``'s ``finally``, so anything it raises
        escapes into ``run_guard`` — which fails CLOSED and converts an ALLOW into a
        BLOCK. The rewrite made that path structurally more fragile by moving the
        write into a store whose directory can fail in new ways, and the old suite's
        coverage of it was deleted with the lock it tested. Three failure modes, and
        the verdict must be identical in all of them.
        """
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("")
        cmd = f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}  # ci-override"

        monkeypatch.setenv("GENESIS_MERGE_OVERRIDE_DIR", str(tmp_path / "fine"))
        baseline = self._drive(monkeypatch, cmd, ci="FAILURE")

        monkeypatch.setenv("GENESIS_MERGE_OVERRIDE_DIR", str(blocker / "sub"))
        assert self._drive(monkeypatch, cmd, ci="FAILURE") == baseline, (
            "an unwritable store changed the guard's verdict"
        )

        monkeypatch.setattr(_mod, "audit_jsonl", None)
        assert self._drive(monkeypatch, cmd, ci="FAILURE") == baseline, (
            "a missing writer module changed the guard's verdict"
        )

    def test_a_broken_store_preserves_a_BLOCK_too(self, monkeypatch, tmp_path):
        """The other direction: a block must stay a block, not decay to an allow."""
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("")
        monkeypatch.setenv("GENESIS_MERGE_OVERRIDE_DIR", str(blocker / "sub"))
        rc = self._drive(
            monkeypatch,
            f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}  # ci-override",
            mergeable="CONFLICTING",
        )
        assert rc == 2, "a broken audit store turned a BLOCK into something else"

    def test_ci_override_on_a_real_merge_is_recorded(self, monkeypatch, log_dir):
        self._drive(
            monkeypatch,
            f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}  # ci-override",
            ci="FAILURE",
        )
        (row,) = _rows(log_dir)
        assert row["sigil"] == "ci-override"
        assert row["pr"] == "77"
        assert row["waived"].startswith("ci:")

    def test_the_row_carries_the_payload_session_id(self, monkeypatch, log_dir):
        """The merge arm passes the hook payload's id: the session actually running
        the command, which an inherited variable may not name."""
        for var in ("GENESIS_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
            monkeypatch.delenv(var, raising=False)
        self._drive(
            monkeypatch,
            f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}  # ci-override",
            ci="FAILURE",
            session_id=SID,
        )
        assert _rows(log_dir)[0]["session_id"] == SID

    def test_the_row_carries_the_head_the_merge_is_bound_to(self, monkeypatch, log_dir):
        """Production passed no head at all in the first cut, so the store could not
        answer the first question anyone would ask it: which commit merged?"""
        self._drive(
            monkeypatch,
            f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}  # ci-override",
            ci="FAILURE",
        )
        assert _rows(log_dir)[0]["head"] == HEAD

    def test_review_override_on_a_real_merge_is_recorded(self, monkeypatch, log_dir):
        """The sigil the closing-session skill documents as logged. It is read
        off merge_seg.override, so enumerating has_trailing_override's call sites —
        how the first cut chose its population — missed it entirely."""
        self._drive(
            monkeypatch,
            f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}  # review-override",
        )
        assert "review-override" in [r["sigil"] for r in _rows(log_dir)]

    def test_a_blocked_command_is_tagged_blocked(self, monkeypatch, log_dir):
        """The distortion that made the live file useless: rows fired on ATTEMPTS
        with no way to tell them from overrides that took effect. Here the sigil
        waives CI, but the merge is still blocked by the head-binding gate."""
        rc = self._drive(
            monkeypatch,
            f"gh pr merge 77 --squash --admin --match-head-commit {OTHER}  # ci-override",
            ci="FAILURE",
        )
        assert rc == 2
        assert [r["outcome"] for r in _rows(log_dir)] == ["blocked"]

    def test_a_sigil_is_recorded_even_when_an_EARLIER_gate_blocks(self, monkeypatch, log_dir):
        """Noting at each gate's own site recorded NOTHING when a gate upstream of
        it blocked — dropping exactly the attempts this log exists to count.
        MEASURED then: a CONFLICTING mergeable with three sigils wrote zero rows.
        """
        rc = self._drive(
            monkeypatch,
            f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}"
            "  # ci-override stale-review-override scheduled-review-override",
            mergeable="CONFLICTING",
        )
        assert rc == 2
        rows = _rows(log_dir)
        assert sorted(r["sigil"] for r in rows) == [
            "ci-override",
            "scheduled-review-override",
            "stale-review-override",
        ]
        assert {r["outcome"] for r in rows} == {"blocked"}
        # The CI gate never ran, so the row keeps the gate CLASS, not a verdict.
        ci = next(r for r in rows if r["sigil"] == "ci-override")
        assert ci["waived"] == "ci-status"

    # ── a fork PR that changes CI-defining files (see _fork_ci_edit) ─────────

    _WORKFLOW = ".github/workflows/ci.yml"

    def _fork_ci_pr(self, monkeypatch, *, fork=True):
        monkeypatch.setenv(
            "_TEST_GH_PR_FILES",
            json.dumps({"filename": self._WORKFLOW, "previous_filename": None}),
        )
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", json.dumps({"isCrossRepository": fork}))

    def test_a_fork_ci_edit_blocks_a_green_merge(self, monkeypatch, capsys):
        self._fork_ci_pr(monkeypatch)
        rc = self._drive(
            monkeypatch, f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}"
        )
        err = capsys.readouterr().err
        assert rc == 2
        assert "define CI" in err and self._WORKFLOW in err
        assert "CI override" in err

    def test_control_the_same_files_from_this_repository_do_not_block(self, monkeypatch, capsys):
        self._fork_ci_pr(monkeypatch, fork=False)
        self._drive(monkeypatch, f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}")
        assert "define CI" not in capsys.readouterr().err

    def test_a_red_fork_ci_edit_names_both_in_one_block(self, monkeypatch, capsys):
        self._fork_ci_pr(monkeypatch)
        rc = self._drive(
            monkeypatch,
            f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}",
            ci="FAILURE",
        )
        err = capsys.readouterr().err
        assert rc == 2
        assert self._WORKFLOW in err and "CI RED" in err
        # One remedy line, and it names both things the override would waive.
        remedy = [ln for ln in err.splitlines() if "CI override" in ln]
        assert len(remedy) == 1
        assert "reading those changes" in remedy[0] and "CI RED" in remedy[0]

    @pytest.mark.parametrize(("ci", "state"), [("SUCCESS", "green"), ("FAILURE", "red")])
    def test_the_override_waives_it_and_the_row_says_what(
        self, monkeypatch, log_dir, capsys, ci, state
    ):
        self._fork_ci_pr(monkeypatch)
        self._drive(
            monkeypatch,
            f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}  # ci-override",
            ci=ci,
        )
        (row,) = _rows(log_dir)
        assert row["waived"] == f"ci:{state}+fork-ci-edit"
        err = capsys.readouterr().err
        assert self._WORKFLOW in err and "Merging under the owner's CI override" in err

    def test_an_unreadable_fork_flag_blocks_as_could_not_check(self, monkeypatch, capsys):
        self._fork_ci_pr(monkeypatch)
        monkeypatch.setenv("_TEST_GH_OUTSIDE_PR", "__error__")
        rc = self._drive(
            monkeypatch, f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}"
        )
        assert rc == 2
        err = capsys.readouterr().err
        assert "could not check" in err
        # A failed read is retried; there are no changes to read yet.
        assert "Retry first" in err and "after reading those changes" not in err

    def _list_changes_once_the_head_is_bound(self, monkeypatch):
        """The ci row reads the file list before the head is bound. Make the list
        show a CI-defining path only on the SECOND ask, as it would if the first
        read described an earlier head."""
        answers = iter([("no", [], "")])

        def fake(pr_num, repo, facts=None):
            return next(answers, ("yes", [self._WORKFLOW], ""))

        monkeypatch.setattr(_mod, "_fork_ci_edit", fake)

    def test_a_ci_path_seen_only_at_the_bound_head_still_blocks(self, monkeypatch, capsys):
        self._list_changes_once_the_head_is_bound(monkeypatch)
        rc = self._drive(
            monkeypatch, f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}"
        )
        err = capsys.readouterr().err
        assert rc == 2
        assert "define CI" in err and self._WORKFLOW in err and "CI override" in err

    def test_the_override_covers_a_ci_path_seen_only_at_the_bound_head(
        self, monkeypatch, log_dir
    ):
        self._list_changes_once_the_head_is_bound(monkeypatch)
        self._drive(
            monkeypatch,
            f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}  # ci-override",
        )
        (row,) = _rows(log_dir)
        assert row["waived"] == "ci:green+fork-ci-edit"

    def test_an_override_that_TAKES_EFFECT_is_recorded_as_allowed(self, monkeypatch, log_dir):
        """The distinction the whole outcome field exists for, asserted E2E.

        Every other wired test asserted `blocked` or `asked`, or asserted no
        outcome at all — so mislabelling every EFFECTIVE override as "asked"
        (i.e. as still-undecided) left the whole suite green.
        """
        rc = self._drive(
            monkeypatch,
            f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}  # ci-override",
            ci="FAILURE",
        )
        assert rc == 0, "the sigil should have let this through"
        assert [r["outcome"] for r in _rows(log_dir)] == ["allowed"]

    def test_command_scoped_acks_are_not_logged_at_all(self, monkeypatch, log_dir):
        """The command-scoped acks are OUT of this store's scope — the pin for a
        decision, not an oversight. Two DIFFERENT reasons, kept distinct.

        `merge-to-main-override` waives a gate that short-circuits BEFORE the
        branch is resolved, so a row asserts a waiver that was never consulted,
        with every identifying field empty. MEASURED on a repo checked out at a
        feature branch — where the gate would have allowed the merge anyway — the
        row still claimed a local-merge-into-main waiver.

        The round-cap acks (`escalation-ack`, `final-round-accept`) are a SCOPE
        decision, not an impossibility. Under the bare short-circuit this branch
        was written against, attribution was hopeless: `escalation-ack` on
        `git commit`, `git status` and `pytest` each claimed the round cap was
        waived; after narrowing, `git commit … # escalation-ack && gh pr comment 5
        …` recorded the COMMIT gate's ack against PR 5. #1680 retired that
        short-circuit — both sigils are now honoured inside
        `_check_codex_round_escalation`'s scan loop, where the PR NUMBER and the
        real round count are resolved (`repo` only when the command carries
        `--repo` or a PR URL) — so a row naming a waiver that actually happened is
        writable today. Whether this store should carry ack-class sigils is a
        separate decision; this test pins the CURRENT answer (it does not), so a
        future change to it is deliberate rather than accidental.

        It pins that **the override scan writes no row for these sigils**. The cap
        branches themselves are pinned by
        `test_the_review_request_reaches_the_real_cap_comparisons` below, which
        drives the real budget through `_drive`'s seams (#2378), and by
        `tests/test_hooks/test_git_push_guard_escalation.py`.
        """
        for cmd in (
            'git commit -m "wip"  # escalation-ack',
            "git status  # escalation-ack",
            'gh pr comment 5 --body "@codex review"  # escalation-ack',
            'git commit -m "x"  # escalation-ack && gh pr comment 5 --body "@codex review"',
            'gh pr comment 5 --body "@codex review"  # final-round-accept',
        ):
            self._drive(monkeypatch, cmd)
            assert _rows(log_dir) == [], f"{cmd!r} produced a row"

        # Two trailing `_drive` calls used to sit here, labelled THE HONOUR POINTS on
        # the belief that `rounds=` put the count ON each cap. Both are DELETED, and
        # neither deletion costs coverage:
        #
        #   * the `escalation-ack` one re-ran the identical command the first loop
        #     already drives, at a `rounds=` value measured inert — a duplicate
        #     assertion, and the sole reader of a dead re-export in the guard;
        #   * the `final-round-accept` one used a retired constant, and its branch
        #     (the retired-sigil NOTE in `_check_codex_round_escalation`) is keyed on
        #     the SIGIL rather than on any count, so the first loop covers it too.
        #
        # What remains is the honest claim: the scan writes no row for an ack-class
        # sigil on the review-request path.

    def test_the_review_request_reaches_the_real_cap_comparisons(self, monkeypatch, log_dir):
        """#2378: `_drive`'s `rounds` reaches the evaluator as a REAL count. Below
        the ordinary limit a review request is allowed; at it, it asks. Spied
        rather than inferred, so a degraded `unknown` (which also asks) cannot
        pass this test, and a broken cap comparison flips the verdict."""
        seen: list[tuple[object, ...]] = []
        evaluate = _mod._review_budget.evaluate_pr
        decide = _mod._check_codex_round_escalation

        def spy_evaluate(*a, **k):
            result = evaluate(*a, **k)
            seen.append(("budget", result["status"], result["count"]))
            return result

        def spy_decide(*a, **k):
            decision = decide(*a, **k)
            seen.append(("decision", decision[0]))
            return decision

        monkeypatch.setattr(_mod._review_budget, "evaluate_pr", spy_evaluate)
        monkeypatch.setattr(_mod, "_check_codex_round_escalation", spy_decide)
        limit = _mod._review_budget.STANDING_REVIEWED_HEAD_LIMIT
        for rounds, verdict in ((limit - 1, "allow"), (limit, "ask")):
            seen.clear()
            self._drive(monkeypatch, 'gh pr comment 5 --body "@codex review"', rounds=rounds)
            assert ("budget", "ok", rounds) in seen, seen
            assert ("decision", verdict) in seen, seen
        assert _rows(log_dir) == []

    def test_no_sigil_writes_nothing(self, monkeypatch, log_dir):
        """Positive control's twin: an ordinary merge must not log."""
        self._drive(monkeypatch, f"gh pr merge 77 --squash --admin --match-head-commit {HEAD}")
        assert _rows(log_dir) == []

    def test_merge_command_text_never_reaches_the_log(self, monkeypatch, log_dir):
        """The credential guard, exercised through the real path rather than the helper."""
        secret = "ghp_EXAMPLETOKENVALUE1234567890"
        self._drive(
            monkeypatch,
            f"GH_TOKEN={secret} gh pr merge 77 --squash --admin "
            f"--match-head-commit {HEAD}  # ci-override",
            ci="FAILURE",
        )
        text = "".join(f.read_text() for f in _files(log_dir))
        assert secret not in text
        assert "GH_TOKEN" not in text

    def test_a_local_merge_ack_writes_nothing(self, monkeypatch, tmp_path, log_dir):
        """`merge-to-main-override` is out of scope — see the class-scoped test
        above. Pinned here too because this is the path that produced the fiction:
        the ack short-circuits before the branch is resolved, so on a feature
        branch (where the gate would have allowed the merge anyway) the row still
        claimed a waiver, with pr, repo and head all empty."""
        monkeypatch.setattr(
            _mod,
            "read_payload",
            lambda: {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {
                    "command": "git merge feature  # merge-to-main-override",
                    "cwd": str(tmp_path),
                },
            },
        )
        _mod.main()
        assert _rows(log_dir) == []


#: The default, spelled out ONCE. Asserting only the SUFFIX was measured vacuous
#: for the property these tests claim: a mutant returning
#: `os.path.abspath(".genesis/merge_overrides")` puts the store INSIDE the
#: repo worktree — exactly "committed" — and still ends with that suffix.
_EXPECTED_DEFAULT = os.path.expanduser("~/.genesis/merge_overrides")


def test_the_live_default_path_is_outside_any_repo(monkeypatch):
    """The log must survive worktree removal and never be committed."""
    monkeypatch.delenv("GENESIS_MERGE_OVERRIDE_DIR", raising=False)
    assert _mod._override_log_dir() == _EXPECTED_DEFAULT


def test_a_relative_env_override_is_refused(monkeypatch):
    """A relative path resolves against the hook's cwd — the repo — putting a
    durable audit file inside the working tree where it can be committed."""
    monkeypatch.setenv("GENESIS_MERGE_OVERRIDE_DIR", "merge_overrides")
    assert _mod._override_log_dir() == _EXPECTED_DEFAULT


class TestOneRuleForEveryWriterAndEveryOwnerSigil:
    """Contract (#5640 round 1): the owner-presence test and the session id were
    first added to the merge arm alone, and the PR-open gate kept its own copies.
    These read the source, so a new writer or a new refusal that skips the shared
    rule fails here rather than shipping."""

    SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

    def _calls(self, name):
        import ast

        for path in sorted(self.SCRIPTS.rglob("*.py")):
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    f = node.func
                    called = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
                    if called == name:
                        yield path, node

    def test_every_override_log_writer_passes_the_session_id(self):
        calls = list(self._calls("_note_override"))
        assert len(calls) >= 3  # the merge arm and both PR-open rows
        missing = [
            f"{p.name}:{n.lineno}"
            for p, n in calls
            if not any(k.arg == "session_id" for k in n.keywords)
        ]
        assert missing == []

    def test_the_pr_open_gate_refuses_its_owner_sigils_on_owner_presence(self):
        import ast

        path = self.SCRIPTS / "hooks" / "pr_open_review_gate.py"
        tree = ast.parse(path.read_text())
        called = [
            n.func.attr
            for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        ]
        assert "_is_dispatched" not in called and "_session_kind" not in called

        # Each refusal of a TYPED sigil (the waiver, the departure) is an
        # `if guard._owner_absent():` whose body returns a refusal naming that sigil.
        def refuses_typed_sigil(node) -> str | None:
            test = node.test
            if not (
                isinstance(test, ast.Call)
                and isinstance(test.func, ast.Attribute)
                and test.func.attr == "_owner_absent"
            ):
                return None
            for stmt in node.body:
                for inner in ast.walk(stmt):
                    if isinstance(inner, ast.JoinedStr) and len(inner.values) > 1:
                        head, slot = inner.values[0], inner.values[1]
                        if (
                            isinstance(head, ast.Constant)
                            and head.value == "BLOCKED: `# "
                            and isinstance(slot, ast.FormattedValue)
                        ):
                            return ast.unparse(slot.value)
            return None

        refused = sorted(
            s for n in ast.walk(tree) if isinstance(n, ast.If) and (s := refuses_typed_sigil(n))
        )
        assert refused == ["DEPARTURE_SIGIL", "SIGIL"]

        # And every refusal builder is told who is present: exactly the three calls
        # (_refusal, _departure_refusal, _unverified_refusal) pass
        # `owner_absent=guard._owner_absent()`.
        passed = [
            kw
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            for kw in n.keywords
            if kw.arg == "owner_absent" and ast.unparse(kw.value) == "guard._owner_absent()"
        ]
        assert len(passed) == 3

    def test_the_pr_open_list_names_the_gate_s_own_sigils(self):
        import re

        gate = (self.SCRIPTS / "hooks" / "pr_open_review_gate.py").read_text()
        own = set(re.findall(r'^(?:DEPARTURE_)?SIGIL = "([a-z-]+)"$', gate, re.M))
        assert own == set(_mod._OWNER_ONLY_PR_OPEN_SIGILS)

    def test_a_writer_without_the_session_id_fails_loudly(self):
        with pytest.raises(TypeError):
            _mod._note_override("ci-override", waived="ci", pr="1", repo="o/r")
