"""The Evidence section and Cause line rule (spec R-40 to R-43; #5345)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import private_module

ev = private_module("issue_evidence", "scripts/issue_evidence.py")

_HEAD = (
    "A summary of what is wrong, in plain words.\n\n## What happens\n\nx\n\n## Expected\n\ny\n\n"
)
_ID = "0123abc"


def _body(*lines: str, heading: str = "## Evidence") -> str:
    return _HEAD + heading + "\n" + "\n".join(lines) + "\n\n## Premise checks\n1. Observed: x\n"


def _problems(*lines: str, defect: bool = False, **kw) -> list[str]:
    found = ev.problems(_body(*lines, **kw), defect=defect)
    assert found is not None
    return found


@pytest.mark.parametrize(
    "lines",
    [
        ("Seen in operation: a CI run on main at abc123",),
        ("Seen in operation: no", "Reachable because: every gh issue create with a heredoc body"),
        ("Seen in operation: no", "Exempt: owner"),
        ("Seen in operation: NO", "Exempt: Security"),
        ("- **Seen in operation:** a live run", "- Tabled: " + _ID),
        ("Seen in operation: no.", "Exempt: owner"),
    ],
)
def test_valid_forms_pass(lines):
    assert _problems(*lines) == []


def test_a_level_three_heading_counts():
    assert _problems("Seen in operation: a live run", heading="### Evidence") == []


def test_no_section_is_refused():
    found = ev.problems(_HEAD + "## Premise checks\n1. Observed: x\n")
    assert found == ["the body has no `## Evidence` section"]


def test_a_quoted_section_does_not_count():
    body = _HEAD + "```\n## Evidence\nSeen in operation: a live run\n```\n"
    assert ev.problems(body) == ["the body has no `## Evidence` section"]


def test_before_expected_is_refused():
    body = "Summary.\n\n## Evidence\nSeen in operation: a run\n\n## What happens\n\nx\n\n## Expected\n\ny\n"
    assert any("after `## Expected`" in p for p in ev.problems(body))


def test_without_an_expected_heading_order_is_not_judged():
    """A bug-form body has no Expected heading; the sections rule covers the rest."""
    body = "### Description\n\nx\n\n### Evidence\n\nSeen in operation: a real session\n"
    assert ev.problems(body) == []


@pytest.mark.parametrize("lines", [(), ("Seen in operation:",)])
def test_a_missing_or_empty_seen_line_is_refused(lines):
    assert any("Seen in operation" in p for p in _problems(*lines))


def test_no_alone_is_below_the_bar_and_prints_the_tabling_call():
    found = _problems("Seen in operation: no")
    assert len(found) == 1
    assert "below the filing bar" in found[0]
    assert 'work_state="deferred_cold"' in found[0] and "dedup_key=" in found[0]
    # A validator's follow_up_create refuses dedup_key, so the call names its key.
    assert "(a validator passes request_key=" in found[0] and "in place of dedup_key)" in found[0]
    assert "Tabled: <the first 7 characters of that id>" in found[0]


@pytest.mark.parametrize(
    "extra",
    [
        ("Exempt: owner", "Exempt: security"),
        ("Reachable because: every heredoc filing", "Exempt: owner"),
        ("Reachable because: every heredoc filing", "Reachable because: every gh api filing"),
    ],
)
def test_two_reasons_are_refused(extra):
    found = _problems("Seen in operation: no", *extra)
    assert found and all("exactly one reason" in p for p in found), found


@pytest.mark.parametrize("value", ["me", "user", ""])
def test_an_exempt_value_other_than_owner_or_security_is_refused(value):
    found = _problems("Seen in operation: no", f"Exempt: {value}")
    assert any("is not a reason" in p for p in found)


def test_a_one_word_reachable_reason_is_refused():
    found = _problems("Seen in operation: no", "Reachable because: yes")
    assert any("must name the path" in p for p in found)


@pytest.mark.parametrize(
    "seen", ["no (code reading only)", "not yet", "none", "never", "n/a", "N/A", "unknown"]
)
def test_not_seen_spelled_another_way_is_refused(seen):
    found = _problems(f"Seen in operation: {seen}", "Exempt: owner")
    assert any("reads as not seen" in p for p in found), found


def test_a_seen_value_that_merely_starts_with_those_letters_passes():
    assert _problems("Seen in operation: nightly CI run 42") == []
    assert _problems("Seen in operation: notification log on a real install") == []


def test_a_repeated_field_is_refused():
    found = _problems("Seen in operation: a run", "Seen in operation: another")
    assert any("appears 2 times" in p for p in found)


@pytest.mark.parametrize("value", ["abc", _ID + "0", "0123456789abcdef0123456789abcdef", "#5345"])
def test_a_tabled_value_that_is_not_an_id_is_refused(value):
    found = _problems("Seen in operation: a run", f"Tabled: {value}")
    assert any("not the first 7 characters" in p for p in found)


def test_a_defect_owes_a_cause_line():
    assert any(
        "needs a `Cause:` line" in p for p in _problems("Seen in operation: a run", defect=True)
    )
    assert _problems("Seen in operation: a run", defect=False) == []


def test_a_verification_section_makes_it_a_defect():
    body = _HEAD + "## Evidence\nSeen in operation: a run\n\n## Verification\n1. x\n"
    assert any("Cause" in p for p in ev.problems(body))


@pytest.mark.parametrize(
    "cause",
    [
        "confirmed: the guard diffs against HEAD",
        "suspected, 70%: falsified if the lock is never held",
        "Suspected, 5 %: falsified by a clean rerun",
    ],
)
def test_valid_cause_forms_pass(cause):
    assert _problems("Seen in operation: a run", f"Cause: {cause}", defect=True) == []


@pytest.mark.parametrize(
    "cause",
    ["probably the lock", "suspected: the lock", "suspected, 0%: x is wrong", "confirmed:", ""],
)
def test_other_cause_forms_are_refused(cause):
    found = _problems("Seen in operation: a run", f"Cause: {cause}", defect=True)
    assert any("Cause" in p for p in found), found


def test_a_cause_on_a_non_defect_is_allowed_but_still_checked():
    assert _problems("Seen in operation: a run", "Cause: confirmed: the log shows it") == []
    assert _problems("Seen in operation: a run", "Cause: a guess")


def test_tabled_id_reads_only_the_evidence_section():
    assert ev.tabled_id(_body("Seen in operation: a run", "Tabled: " + _ID.upper())) == _ID
    assert ev.tabled_id(_HEAD + "Tabled: " + _ID + "\n") is None
    assert ev.tabled_id(_body("Seen in operation: a run", "Tabled: nope")) is None


def test_the_message_carries_the_format():
    text = ev.message(["the body has no `## Evidence` section"])
    assert "Seen in operation:" in text and "Cause:" in text and "after `## Expected`" in text


# -- promotion of a filed tabled finding (spec R-45), on the real schema ---------

_URL = "https://github.com/acme/widget/issues/9"


async def _tabled(file_db, *, kind="tabled", pinned=False, fid=None):
    from genesis.db.crud import follow_ups

    return await follow_ups.create(
        file_db, source="t", content="a finding", reason="below the bar",
        strategy="user_input_needed", kind=kind, pinned=pinned, id=fid,
        dedup_key=None,
    )


async def _row(file_db, fid):
    from genesis.db.crud import follow_ups

    return await follow_ups.get_by_id(file_db, fid)


async def test_promote_completes_the_tabled_row_with_the_issue(file_db, tmp_path, monkeypatch):
    monkeypatch.setenv("GENESIS_DB_PATH", str(tmp_path / "genesis.db"))
    fid = await _tabled(file_db)
    note = ev.promote(fid[:7], _URL, timeout=2.0)
    assert note == f"Tabled {fid}: completed, filed as {_URL}."
    row = await _row(file_db, fid)
    assert row["status"] == "completed" and row["escalated_to"] == _URL
    assert _URL in row["resolution_notes"] and row["completed_at"]


@pytest.mark.parametrize(
    ("setup", "expect"),
    [
        ("pinned", "pinned"),
        ("hot", "not tabled"),
        ("done", "already completed"),
        ("unknown", "no follow-up id starts with it"),
    ],
)
async def test_promote_leaves_other_rows_alone(file_db, tmp_path, monkeypatch, setup, expect):
    monkeypatch.setenv("GENESIS_DB_PATH", str(tmp_path / "genesis.db"))
    from genesis.db.crud import follow_ups

    fid = await _tabled(
        file_db, pinned=setup == "pinned", kind="follow_up" if setup == "hot" else "tabled"
    )
    if setup == "done":
        await follow_ups.update_status(file_db, fid, status="completed", resolution_notes="x")
    before = await _row(file_db, fid)
    prefix = "fffffff" if setup == "unknown" and not fid.startswith("fffffff") else fid[:7]
    note = ev.promote(prefix, _URL, timeout=2.0)
    assert expect in note
    assert await _row(file_db, fid) == before
    if setup in ("pinned", "unknown"):
        assert "follow_up_update(" in note or "check the `Tabled:` line" in note


async def test_promote_an_ambiguous_prefix_completes_nothing(file_db, tmp_path, monkeypatch):
    monkeypatch.setenv("GENESIS_DB_PATH", str(tmp_path / "genesis.db"))
    a = await _tabled(file_db, fid="abcdef0" + "0" * 25)
    b = await _tabled(file_db, fid="abcdef0" + "1" * 25)
    note = ev.promote("abcdef0", _URL, timeout=2.0)
    assert "2 tabled follow-ups start with it" in note and "follow_up_update(" in note
    assert (await _row(file_db, a))["status"] == (await _row(file_db, b))["status"] == "pending"


def test_promote_without_a_database_creates_none(tmp_path, monkeypatch):
    path = tmp_path / "absent.db"
    monkeypatch.setenv("GENESIS_DB_PATH", str(path))
    note = ev.promote("0123abc", _URL, timeout=2.0)
    assert "no Genesis database here" in note and "follow_up_update(" in note
    assert not path.exists()


async def test_promote_on_a_fenced_database_writes_nothing(file_db, tmp_path, monkeypatch):
    monkeypatch.setenv("GENESIS_DB_PATH", str(tmp_path / "genesis.db"))
    fid = await _tabled(file_db)
    import db_admission_check

    monkeypatch.setattr(db_admission_check, "database_is_fenced", lambda _db: True)
    assert "fenced" in ev.promote(fid[:7], _URL, timeout=2.0)
    assert (await _row(file_db, fid))["status"] == "pending"


def test_a_tabled_prefix_never_trips_the_filing_scan(tmp_path):
    """The filing script's privacy scan runs ``detect-secrets scan --string=<line>``
    per line (``genesis.contribution.sanitize``). Its high-entropy check fires at
    entropy 3.0 or more under default settings, and what the scan sees depends on
    the working directory's settings (MEASURED: the same 8-hex line flagged from an
    empty directory and not from the repo). So the rule rests on the bound, not on
    one environment: 7 hex characters have at most log2(7) < 3.0 bits each, and the
    worst case, all 7 distinct, passes from either directory."""
    import math
    import subprocess

    from genesis.contribution.sanitize import _resolve_detect_secrets

    assert math.log2(7) < 3.0 <= math.log2(8)  # the bound the 7 is chosen by
    ds = _resolve_detect_secrets()
    if ds is None:
        pytest.skip("detect-secrets is not installed")
    repo = Path(__file__).resolve().parents[2]
    for cwd in (tmp_path, repo):
        out = subprocess.run([ds, "scan", "--string=Tabled: 0123abc"], capture_output=True,
                             text=True, timeout=60, check=True, cwd=cwd).stdout
        verdicts = [row.partition(":")[2].strip().lower() for row in out.splitlines() if ":" in row]
        assert verdicts and not any(v.startswith("true") for v in verdicts), (cwd, out)


@pytest.mark.parametrize(
    "lines",
    [
        ("**Seen in operation**: a live run",),
        ("Seen in operation: no", "Exempt: owner."),
        ("Seen in operation: no", "Exempt: owner (asked for it on 2026-12-01)"),
        ("Seen in operation: no", "**Exempt**: security"),
    ],
)
def test_common_markdown_spellings_pass(lines):
    assert _problems(*lines) == []


def test_nowhere_reads_as_not_seen():
    assert any("reads as not seen" in p for p in _problems("Seen in operation: nowhere", "Exempt: owner"))


@pytest.mark.parametrize("state", ["failed", "blocked", "scheduled", "escalated"])
async def test_promote_leaves_a_closed_or_escalated_row_alone(file_db, tmp_path, monkeypatch, state):
    """As the automatic absorb: only an open row, never one that already points elsewhere."""
    monkeypatch.setenv("GENESIS_DB_PATH", str(tmp_path / "genesis.db"))
    from genesis.db.crud import follow_ups

    fid = await _tabled(file_db)
    if state == "escalated":
        await follow_ups.escalate(file_db, fid, "https://github.com/acme/widget/issues/1")
    else:
        await file_db.execute("UPDATE follow_ups SET status = ? WHERE id = ?", (state, fid))
        await file_db.commit()
    before = await _row(file_db, fid)
    note = ev.promote(fid[:7], _URL, timeout=2.0)
    assert "left as it is" in note and "follow_up_update(" in note
    assert await _row(file_db, fid) == before


# -- a field is read as it renders ------------------------------------------------


@pytest.mark.parametrize("no", ["`no`", "**no**", "__no__", "*no*"])
def test_a_formatted_no_is_a_no(no):
    """Formatting never changes the answer: a formatted `no` still owes a reason,
    and with one it passes (no closing marker is left in the value)."""
    assert any("below the filing bar" in p for p in _problems(f"Seen in operation: {no}"))
    assert _problems(f"Seen in operation: {no}", "Exempt: owner") == []


def test_a_whole_bold_line_reads_like_a_plain_one():
    assert _problems("**Seen in operation: no**", "Exempt: owner") == []
    assert ev.tabled_id(_body("Seen in operation: a run", "Tabled: `" + _ID + "`")) == _ID


def test_check_reads_the_body_once(monkeypatch):
    calls = []
    real = ev.read
    monkeypatch.setattr(ev, "read", lambda body: calls.append(1) or real(body))
    found, tabled = ev.check(_body("Seen in operation: a run", "Tabled: " + _ID))
    assert (found, tabled, len(calls)) == ([], _ID, 1)


# -- the database the server uses (genesis.env.genesis_db_path) -----------------


def test_the_database_follows_the_runtime_path_rules(tmp_path, monkeypatch):
    monkeypatch.delenv("GENESIS_DB_PATH", raising=False)
    monkeypatch.setenv("GENESIS_REPO_ROOT", str(tmp_path / "elsewhere"))
    assert ev._db_path() == tmp_path / "elsewhere" / "data" / "genesis.db"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GENESIS_DB_PATH", "~/override.db")
    assert ev._db_path() == tmp_path / "override.db"


def test_from_a_linked_worktree_the_database_is_the_main_checkouts(tmp_path, monkeypatch):
    """A filing from a worktree reaches the serving install, even when the
    worktree holds a stray database of its own."""
    import subprocess

    main = tmp_path / "main"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q", str(main)], check=True)
    subprocess.run([*git, "-C", str(main), "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    linked = tmp_path / "linked"
    subprocess.run([*git, "-C", str(main), "worktree", "add", "-q", str(linked)], check=True)
    (linked / "scripts").mkdir()
    (linked / "data").mkdir()
    (linked / "data" / "genesis.db").write_bytes(b"")  # a stray copy
    monkeypatch.delenv("GENESIS_DB_PATH", raising=False)
    monkeypatch.delenv("GENESIS_REPO_ROOT", raising=False)
    monkeypatch.setattr(ev, "__file__", str(linked / "scripts" / "issue_evidence.py"))
    assert ev._db_path() == main / "data" / "genesis.db"
    monkeypatch.setattr(ev, "__file__", str(tmp_path / "plain" / "scripts" / "issue_evidence.py"))
    assert ev._db_path() == tmp_path / "plain" / "data" / "genesis.db"  # outside git


def test_promote_bounds_the_database_lookup_by_its_timeout(monkeypatch):
    """The git lookup shares the promotion's budget; one that does not answer in
    time completes nothing and gives the call, rather than guessing a path."""
    import subprocess

    seen = []

    def stalled(argv, **kw):
        seen.append(kw["timeout"])
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.delenv("GENESIS_DB_PATH", raising=False)
    monkeypatch.delenv("GENESIS_REPO_ROOT", raising=False)
    monkeypatch.setattr(subprocess, "run", stalled)
    note = ev.promote(_ID, _URL, timeout=0.3)
    assert seen == [0.3]
    assert "not found in time" in note and "follow_up_update(" in note


async def test_promote_reaches_a_database_whose_path_holds_uri_characters(
    tmp_path, monkeypatch
):
    """`?` and `#` in a directory name are part of the path, not a query. The
    directory is real, not a symlink, so resolve() keeps both characters."""
    from genesis.db.connection import get_db
    from genesis.db.schema import create_all_tables, seed_data

    odd = tmp_path / "a?b#c"
    odd.mkdir()
    conn = await get_db(odd / "genesis.db")
    try:
        await create_all_tables(conn)
        await seed_data(conn)
        await conn.commit()
        fid = await _tabled(conn)
        monkeypatch.setenv("GENESIS_DB_PATH", str(odd / "genesis.db"))
        assert ev.promote(fid[:7], _URL, timeout=2.0) == f"Tabled {fid}: completed, filed as {_URL}."
        assert (await _row(conn, fid))["escalated_to"] == _URL
    finally:
        await conn.close()


def test_only_field_lines_are_rendered(monkeypatch):
    """Rendering stays one inline parse per field line, never one per line of a
    long Evidence section."""
    plan_doc = ev._plan_doc()
    real = plan_doc._parser
    calls = []

    def counting():
        md = real()
        inner = md.parseInline
        md.parseInline = lambda src, env=None: calls.append(src) or inner(src, env)
        return md

    monkeypatch.setattr(plan_doc, "_parser", counting)
    filler = ["*a " * 50] * 200
    found = ev.problems(_body("Seen in operation: **no**", *filler, "- __Exempt__: owner"))
    assert found == []
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("labels", "body", "defect"),
    [
        (["kind:defect"], "x", True),
        (["bug", "kind:gap"], "x", True),
        (["kind:gap"], "### Description\n\nx\n\n### Steps to reproduce\n\ny\n", False),
        (["area:other"], "### Description\n\nx\n\n### Steps to reproduce\n\ny\n", True),
        (["area:other"], "A summary.\n\n## What happens\n\nx\n", False),
    ],
)
def test_is_defect_is_the_pre_filing_rule(labels, body, defect):
    assert ev.is_defect(labels, body) is defect


async def test_promote_reaches_a_relocated_install(file_db, tmp_path, monkeypatch):
    """An install outside ~/genesis, named only by GENESIS_REPO_ROOT, as the
    server resolves it."""
    (tmp_path / "data").symlink_to(tmp_path)  # <root>/data/genesis.db is the fixture's
    monkeypatch.delenv("GENESIS_DB_PATH", raising=False)
    monkeypatch.setenv("GENESIS_REPO_ROOT", str(tmp_path))
    fid = await _tabled(file_db)
    assert ev.promote(fid[:7], _URL, timeout=2.0) == f"Tabled {fid}: completed, filed as {_URL}."
