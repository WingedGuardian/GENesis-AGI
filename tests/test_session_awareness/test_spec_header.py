"""Spec files: what counts as one, the per-line header reader, and the one writer.

Spec ids (spec-tracking spec): R-2..R-18, A-4..A-8, A-19, AM-2.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from genesis.session_awareness import spec_header as sh

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def folders(tmp_path, monkeypatch):
    home = tmp_path / "home"
    out = home / "output"
    specs = out / "specs"
    specs.mkdir(parents=True)
    monkeypatch.setenv("GENESIS_HOME", str(home))
    monkeypatch.delenv("GENESIS_OUTPUT_DIR", raising=False)
    return {"home": home, "out": out, "specs": specs, "tmp": tmp_path}


def body_hash(text: str) -> str:
    """The spec-analyze body-hash recipe: header skipped, stops at ## Amendments."""
    lines = text.split("\n")
    if lines and lines[0] == "---":
        lines = lines[lines.index("---", 1) + 1 :]
    body, fence = [], ""
    for line in lines:
        m = re.match(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})(.*)$", line)
        if m and not fence:
            fence = m.group(1)
        elif (
            m
            and m.group(1)[0] == fence[0]
            and len(m.group(1)) >= len(fence)
            and not m.group(2).strip()
        ):
            fence = ""
        elif not fence and (line == "## Amendments" or line.startswith("## Spec analysis:")):
            break
        body.append(line)
    while body and not body[-1].strip():
        body.pop()
    return hashlib.sha256(("\n".join(body) + "\n").encode()).hexdigest()


SPEC = """---
spec: thing
status: approved 2026-12-01 (owner: "yes")
updated: 2026-12-02
pinned:
  main: abc1234
binds: "x: y: z"   # not valid YAML once the colon runs on
---

# Thing

## Decided

- one
"""


# ── Reading ───────────────────────────────────────────────────────────────────


def test_fields_read_per_line_survive_a_bad_yaml_line():
    # A-6: a header that fails a YAML load still yields its fields.
    bad = SPEC.replace("binds:", "binds: [unclosed\nkey: : :\nbinds2:")
    fields = sh.read_fields(bad)
    assert fields["status"].startswith("approved")
    assert fields["updated"] == "2026-12-02"
    assert "main" not in fields  # nested lines are not top-level fields


def test_first_occurrence_wins_and_quotes_strip():
    text = "---\nstatus: 'draft'\nstatus: approved\n---\n"
    assert sh.read_fields(text)["status"] == "draft"


@pytest.mark.parametrize(
    "text",
    [
        "status: approved\n# no header\n",  # no --- lines at all (A-7)
        "---\ntitle: x\n---\n\nstatus: approved\n",  # status in the body (A-7)
        "---\nstatus: approved\n",  # no closing ---
    ],
)
def test_status_outside_the_header_never_counts(text):
    assert sh.parse_status(sh.read_fields(text).get("status"))[0] is None


@pytest.mark.parametrize(
    ("value", "word", "replacement"),
    [
        ("approved 2026-12-30 (owner: ok)", "approved", None),
        ("draft", "draft", None),
        ("dropped no longer wanted", "dropped", None),
        ("dropped, no longer wanted", None, None),  # R-10: the first word, exactly
        ("Approved 2026-12-30", None, None),
        ("superseded by", "superseded", None),
        ("superseded", "superseded", None),
        ("superseded by 2026-12-31-x-design.md (reason)", "superseded", "2026-12-31-x-design.md"),
        ("superseded `2026-12-31-x-design.md`.", "superseded", "2026-12-31-x-design.md"),
        ("active", None, None),  # A-5
        ("", None, None),
        (None, None, None),
    ],
)
def test_parse_status(value, word, replacement):
    assert sh.parse_status(value) == (word, replacement)


def test_parse_verified_counts_only_with_a_real_date_and_existing_file(tmp_path):
    ev = tmp_path / "evidence.md"
    ev.write_text("x")
    ok = sh.parse_verified(f"2026-12-30 {ev}")
    assert ok.counts and ok.evidence == ev
    assert ok.deadline == datetime(2026, 12, 30, 23, 59, 59, 999999, tzinfo=UTC)
    timed = sh.parse_verified(f"2026-12-30T14:05Z {ev}")
    assert timed.counts and timed.deadline == datetime(2026, 12, 30, 14, 5, tzinfo=UTC)
    # A-8: empty, not a date, an impossible date, nothing after the date, a missing file.
    for bad in [
        "",
        "yes",
        f"2026-02-30 {ev}",
        "2026-12-30",
        f"2026-12-30 {tmp_path}/nope.md",
        f"2026-12-30T25:00Z {ev}",
        "2026-12-30 relative/path.md",
    ]:
        assert not sh.parse_verified(bad).counts, bad


def test_tilde_path_expands(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "e.md").write_text("x")
    assert sh.parse_verified("2026-12-30 ~/e.md").counts


@pytest.mark.parametrize(
    ("text", "count"),
    [
        ("## Decided\n## Ruled out\n## Acceptance\n", 3),
        ("## 3. Decided\n## ruled OUT\n", 2),
        ("### Decided\n# Ruled out\n## Acceptance\n", 1),  # only level 2 counts
        ("```\n## Decided\n## Ruled out\n## Acceptance\n```\n", 0),  # fenced
        ("~~~~\n## Decided\n~~~\n## Acceptance\n~~~~\n## Premise checks\n", 1),
        ("## Decided\n## Decided again\n", 1),
        (
            "## Definition of Verified\n## Premise checks\n## Decided\n## Acceptance\n## Ruled out\n",
            5,
        ),
    ],
)
def test_count_spec_headings(text, count):
    assert sh.count_spec_headings(text) == count


def test_classify_specs_companions_and_others():
    three = "## Decided\n## Ruled out\n## Acceptance\n"
    two = "## Decided\n## Ruled out\n"
    assert sh.classify("2026-12-30-a-design.md", None) == "spec"
    assert sh.classify("odd-name.md", three) == "spec"  # A-3
    assert sh.classify("odd-name.md", two) == "other"
    # A-4: companions are never specs, whatever they carry.
    five = three + "## Premise checks\n## Definition of Verified\n"
    assert sh.classify("2026-12-30-a-design.pre-am3.md", five) == "companion"
    assert sh.classify("2026-12-30-a-design.analysis.md", five) == "companion"
    assert sh.classify("notes.txt", five) == "other"


# ── Writing ───────────────────────────────────────────────────────────────────


def test_set_changes_only_that_line_and_keeps_the_body_hash(folders):
    path = folders["specs"] / "2026-12-30-thing-design.md"
    path.write_text(SPEC)
    os.chmod(path, 0o640)
    before = path.read_bytes()
    assert sh.set_field(path.name, "status", 'approved 2026-12-31 (owner: "go")')
    after = path.read_bytes()
    diff = [(a, b) for a, b in zip(before.split(b"\n"), after.split(b"\n"), strict=True) if a != b]
    assert diff == [
        (
            b'status: approved 2026-12-01 (owner: "yes")',
            b'status: approved 2026-12-31 (owner: "go")',
        )
    ]
    assert body_hash(after.decode()) == body_hash(before.decode())
    assert os.stat(path).st_mode & 0o777 == 0o640


def test_set_adds_a_missing_field_at_the_header_end(folders):
    path = folders["specs"] / "2026-12-30-thing-design.md"
    path.write_text(SPEC)
    sh.set_field(path.name, "parked", "until the board is on")
    lines = path.read_text().split("\n")
    assert lines[lines.index("---", 1) - 1] == "parked: until the board is on"
    assert body_hash(path.read_text()) == body_hash(SPEC)


def test_set_adds_a_header_to_a_headerless_spec_without_moving_the_body_hash(folders):
    path = folders["specs"] / "2026-12-30-bare-design.md"
    original = "# Bare\n\n## Decided\n"
    path.write_text(original)
    sh.set_field(path.name, "status", "draft")
    assert path.read_text() == "---\nstatus: draft\n---\n" + original
    assert body_hash(path.read_text()) == body_hash(original)


def test_remove_drops_every_copy_so_a_duplicate_cannot_start_counting(folders):
    path = folders["specs"] / "2026-12-30-d-design.md"
    path.write_text("---\nverified: x\nstatus: draft\nverified: y\n---\nbody\n")
    assert sh.set_field(path.name, "verified", None)
    assert path.read_text() == "---\nstatus: draft\n---\nbody\n"
    assert not sh.set_field(path.name, "parked", None)  # nothing to remove


NESTED = '---\nstatus: draft\npinned:\n  main: abc\n  prs: [1]\nissues:\n  - 12\n  - 13\nbinds: "x"\n---\nbody\n'


def test_set_replaces_a_nested_field_with_its_child_lines(folders):
    path = folders["specs"] / "2026-12-30-n-design.md"
    path.write_text(NESTED)
    sh.set_field(path.name, "pinned", "{main: def}")
    assert path.read_text() == NESTED.replace(
        "pinned:\n  main: abc\n  prs: [1]\n", "pinned: {main: def}\n"
    )
    sh.set_field(path.name, "issues", "[14]")
    assert "  - 12" not in path.read_text() and "issues: [14]\n" in path.read_text()
    assert body_hash(path.read_text()) == body_hash(NESTED)


def test_remove_drops_a_nested_field_with_its_child_lines(folders):
    path = folders["specs"] / "2026-12-30-n-design.md"
    path.write_text(NESTED)
    sh.set_field(path.name, "pinned", None)
    assert path.read_text() == NESTED.replace("pinned:\n  main: abc\n  prs: [1]\n", "")


def test_set_refuses_crlf_files_and_reading_still_works(folders):
    # PC-1: the body-hash recipe does not strip CR, so any header write on a
    # CRLF file would move the hash; the command refuses instead.
    path = folders["specs"] / "2026-12-30-crlf-design.md"
    original = b"---\r\nstatus: draft\r\n---\r\nbody\r\n"
    path.write_bytes(original)
    with pytest.raises(sh.SpecHeaderError, match="CR line endings"):
        sh.set_field(path.name, "status", "approved now")
    assert path.read_bytes() == original
    assert sh.parse_status(sh.read_fields(original.decode())["status"])[0] == "draft"


@pytest.mark.parametrize(
    ("field", "value", "why"),
    [
        ("status", "active", "status must start"),
        ("status", "approved\nstatus: x", "one line"),
        ("Bad-Field", "x", "not a header field name"),
        ("verified", "2026-12-30", "would not count"),
        ("verified", "2026-02-30 /etc/hostname", "would not count"),
    ],
)
def test_set_refuses_bad_values(folders, field, value, why):
    path = folders["specs"] / "2026-12-30-thing-design.md"
    path.write_text(SPEC)
    with pytest.raises(sh.SpecHeaderError, match=why):
        sh.set_field(path.name, field, value)
    assert path.read_text() == SPEC


def test_verified_refuses_held_and_temporary_evidence(folders, monkeypatch):
    # AM-2: a held closing document is deleted on release; temp folders are swept.
    path = folders["specs"] / "2026-12-30-thing-design.md"
    path.write_text(SPEC)
    held = folders["out"] / "pr-verifications" / "awaiting-review" / "o-r-1.json"
    held.parent.mkdir(parents=True)
    held.write_text("{}")
    cc = folders["home"] / "cc-tmp" / "e.md"
    cc.parent.mkdir()
    cc.write_text("x")
    # pytest's own tmp_path sits under /tmp, so the real list would refuse
    # every fixture path; keep the real entries that live under this home and
    # stand in a scratch folder for the machine-wide temp roots.
    scratch_tmp = folders["tmp"] / "machine-tmp"
    scratch_tmp.mkdir()
    real = sh.non_durable_places()
    stand_in = {
        "the held-verification folder": real["the held-verification folder"],
        "the Claude temp folder": real["the Claude temp folder"],
        "a temporary folder (/tmp)": scratch_tmp,
    }
    monkeypatch.setattr(sh, "non_durable_places", lambda: stand_in)
    in_tmp = scratch_tmp / "e.md"
    in_tmp.write_text("x")
    for ev, why in [(held, "held-verification"), (cc, "Claude temp"), (in_tmp, "temporary folder")]:
        with pytest.raises(sh.SpecHeaderError, match=why):
            sh.set_field(path.name, "verified", f"2026-12-30 {ev}")
    assert path.read_text() == SPEC
    good = folders["out"] / "spec-verifications" / "thing.md"
    good.parent.mkdir()
    good.write_text("evidence")
    assert sh.set_field(path.name, "verified", f"2026-12-30 {good}")
    assert sh.parse_verified(sh.read_fields(path.read_text())["verified"]).counts


def test_set_refuses_non_specs_symlinks_folders_and_unclosed_headers(folders):
    specs = folders["specs"]
    (specs / "notes.md").write_text("---\nstatus: draft\n---\n")
    with pytest.raises(sh.SpecHeaderError, match="not a spec"):
        sh.set_field("notes.md", "status", "draft")
    real = specs / "2026-12-30-real-design.md"
    real.write_text("---\nstatus: draft\n---\n")
    (specs / "2026-12-30-link-design.md").symlink_to(real)
    with pytest.raises(sh.SpecHeaderError, match="symlink"):
        sh.set_field("2026-12-30-link-design.md", "status", "approved")
    with pytest.raises(sh.SpecHeaderError, match="without a folder"):
        sh.set_field("../x/2026-12-30-real-design.md", "status", "approved")
    with pytest.raises(sh.SpecHeaderError, match="no such spec"):
        sh.set_field("2026-12-30-gone-design.md", "status", "approved")
    open_hdr = specs / "2026-12-30-open-design.md"
    open_hdr.write_text("---\nstatus: draft\nbody\n")
    with pytest.raises(sh.SpecHeaderError, match="no closing"):
        sh.set_field(open_hdr.name, "status", "approved")


def test_set_refuses_when_the_file_changes_under_it(folders, monkeypatch):
    path = folders["specs"] / "2026-12-30-thing-design.md"
    path.write_text(SPEC)
    real_write = sh._write_temp

    def racing_write(folder, name, data, mode):
        tmp = real_write(folder, name, data, mode)
        path.write_text(SPEC + "\nan edit that lands mid-write\n")
        return tmp

    monkeypatch.setattr(sh, "_write_temp", racing_write)
    with pytest.raises(sh.SpecHeaderError, match="changed while"):
        sh.set_field(path.name, "status", "draft")
    assert path.read_text().endswith("an edit that lands mid-write\n")
    assert not list(folders["specs"].glob(".*.spec-header.tmp"))


def test_two_processes_setting_two_fields_keep_both(folders):
    path = folders["specs"] / "2026-12-30-thing-design.md"
    path.write_text(SPEC)
    code = (
        "import sys; from genesis.session_awareness.spec_header import set_field;"
        "[set_field(sys.argv[1], sys.argv[2], f'v{i}') for i in range(40)]"
    )
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}
    procs = [
        subprocess.Popen([sys.executable, "-c", code, path.name, field], env=env)
        for field in ("parked", "issues")
    ]
    assert [p.wait(timeout=120) for p in procs] == [0, 0]
    fields = sh.read_fields(path.read_text())
    assert fields["parked"] == "v39" and fields["issues"] == "v39"
    assert body_hash(path.read_text()) == body_hash(SPEC)


def test_new_creates_a_draft_and_refuses_an_existing_name(folders):
    # A-19.
    path = sh.new_spec("spec-thing", "Spec thing", today=date(2026, 12, 30))
    assert path == folders["specs"] / "2026-12-30-spec-thing-design.md"
    assert path.read_text() == "---\nstatus: draft\nupdated: 2026-12-30\n---\n\n# Spec thing\n"
    assert sh.classify(path.name, None) == "spec"
    with pytest.raises(sh.SpecHeaderError, match="already exists"):
        sh.new_spec("spec-thing", "Again", today=date(2026, 12, 30))
    assert path.read_text().endswith("# Spec thing\n")
    assert sorted(p.name for p in folders["specs"].iterdir()) == [
        ".spec_header.lock",
        "2026-12-30-spec-thing-design.md",
    ]


@pytest.mark.parametrize(
    ("topic", "title"), [("Bad Topic", "t"), ("../x", "t"), ("ok", ""), ("ok", "a\nb")]
)
def test_new_refuses_bad_names_and_titles(folders, topic, title):
    with pytest.raises(sh.SpecHeaderError):
        sh.new_spec(topic, title)
    assert not [p for p in folders["specs"].iterdir() if p.suffix == ".md"]


def test_leftover_temps_older_than_a_day_are_swept(folders):
    old = folders["specs"] / ".2026-12-30-x-design.md.dead.spec-header.tmp"
    old.write_text("partial")
    os.utime(old, (0, 0))
    fresh = folders["specs"] / ".2026-12-30-y-design.md.live.spec-header.tmp"
    fresh.write_text("in use")
    sh.new_spec("z", "Z")
    assert not old.exists() and fresh.exists()


def test_cli_new_and_set(folders):
    env = {**os.environ, "GENESIS_HOME": str(folders["home"])}
    env.pop("GENESIS_OUTPUT_DIR", None)
    script = REPO / "scripts" / "spec_header.py"

    def run(*a):
        return subprocess.run(
            [sys.executable, str(script), *a], env=env, capture_output=True, text=True
        )

    made = run("new", "cli-thing", "CLI thing")
    assert made.returncode == 0, made.stderr
    name = Path(made.stdout.strip()).name
    assert name.endswith("-cli-thing-design.md")
    assert run("set", name, "status", "approved 2026-12-30 (owner: yes)").returncode == 0
    assert sh.read_fields((folders["specs"] / name).read_text())["status"].startswith("approved")
    refused = run("set", name, "status", "active")
    assert refused.returncode == 2 and "status must start" in refused.stderr
    assert run("set", name, "status", "--remove").returncode == 0
    assert "status" not in sh.read_fields((folders["specs"] / name).read_text())


def test_an_unreadable_evidence_path_is_unreadable_not_an_error(tmp_path):
    # A-8 through the shared reader: the list must mark such a line, never raise.
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "e.md").write_text("x")
    locked.chmod(0)
    try:
        if os.access(locked / "e.md", os.R_OK):
            pytest.skip("running with permissions that ignore mode bits")
        v = sh.parse_verified(f"2026-12-30 {locked}/e.md")
        assert not v.counts and v.reason == "evidence file cannot be read"
    finally:
        locked.chmod(0o700)


def test_the_older_held_document_name_is_refused(folders, monkeypatch):
    # tmp_path is under /tmp, which the folder list refuses first; this test
    # is about the older held-document NAME alone.
    monkeypatch.setattr(sh, "non_durable_places", dict)
    path = folders["specs"] / "2026-12-30-thing-design.md"
    path.write_text(SPEC)
    old = folders["out"] / "validator-runs" / "awaiting-review-o-r-7.json"
    old.parent.mkdir(parents=True)
    old.write_text("{}")
    with pytest.raises(sh.SpecHeaderError, match="held closing document"):
        sh.set_field(path.name, "verified", f"2026-12-30 {old}")


def test_a_same_size_edit_inside_one_tick_is_still_caught(folders, monkeypatch):
    path = folders["specs"] / "2026-12-30-thing-design.md"
    path.write_text(SPEC)
    stat = os.stat(path)
    real_write = sh._write_temp

    def same_size_edit(folder, name, data, mode):
        tmp = real_write(folder, name, data, mode)
        with open(path, "r+b") as fh:  # same inode, same size, mtime put back
            fh.seek(len(b"---\nspec: "))
            fh.write(b"THING")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        return tmp

    monkeypatch.setattr(sh, "_write_temp", same_size_edit)
    with pytest.raises(sh.SpecHeaderError, match="changed while"):
        sh.set_field(path.name, "status", "draft")
    assert "spec: THING" in path.read_text()


@pytest.mark.parametrize(
    ("header", "field", "value", "expected"),
    [
        # a value-less field followed by a sibling: only that line
        ("pinned:\nstatus: draft", "pinned", "{main: x}", "pinned: {main: x}\nstatus: draft"),
        # a `- ` line directly after `---` belongs to no field and is left alone
        ("- stray\nstatus: draft", "status", "approved y", "- stray\nstatus: approved y"),
        # the block is the last before `---`
        ("status: draft\nissues:\n  - 1", "issues", None, "status: draft"),
        # a `- ` line under a scalar field is not its child
        ("status: draft\n- stray", "status", "approved y", "status: approved y\n- stray"),
        # a blank line inside a nested block keeps the block together
        (
            "pinned:\n  main: a\n\n  prs: [1]\nstatus: draft",
            "pinned",
            "{main: z}",
            "pinned: {main: z}\nstatus: draft",
        ),
        # a blank line followed by a sibling ends the block
        ("pinned:\n  main: a\n\nstatus: draft", "pinned", None, "\nstatus: draft"),
    ],
)
def test_block_boundaries(header, field, value, expected):
    text = f"---\n{header}\n---\nbody\n"
    assert sh.apply_field(text, field, value) == f"---\n{expected}\n---\nbody\n"


def test_superseded_by_with_a_colon():
    assert sh.parse_status("superseded by: 2026-12-31-x-design.md") == (
        "superseded",
        "2026-12-31-x-design.md",
    )


@pytest.mark.parametrize("field", ["parked\n", "status\n", "a\nb"])
def test_set_refuses_a_field_name_with_a_newline(tmp_path, field):
    # `$` in a pattern also matches before a final newline; the check is whole-string.
    with pytest.raises(sh.SpecHeaderError):
        sh.check_value(field, "x")
    with pytest.raises(sh.SpecHeaderError):  # the --remove path checks the name too
        sh.set_field("x-design.md", field, None, folder=tmp_path)


@pytest.mark.parametrize("topic", ["trailing\n", "a\nb"])
def test_new_refuses_a_topic_with_a_newline(tmp_path, topic):
    with pytest.raises(sh.SpecHeaderError):
        sh.new_spec(topic, "Title", folder=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_verified_tells_missing_from_unreadable_whatever_is_file_does(tmp_path, monkeypatch):
    # From Python 3.14, Path.is_file() answers False for every OSError; the
    # check must not depend on it.
    evidence = tmp_path / "e.md"
    evidence.write_text("x")
    monkeypatch.setattr(Path, "is_file", lambda self: False)
    assert sh.parse_verified(f"2026-12-20 {evidence}").counts

    def denied(self, *a, **k):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(Path, "stat", denied)
    got = sh.parse_verified(f"2026-12-20 {evidence}")
    assert not got.counts and got.reason == "evidence file cannot be read"


def test_new_creates_a_missing_specs_folder_and_nothing_else(folders):
    # The first spec on an install whose specs folder does not exist yet.
    folders["specs"].rmdir()
    path = sh.new_spec("first", "First", today=date(2026, 12, 31))
    assert path == folders["specs"] / "2026-12-31-first-design.md" and path.is_file()
    assert sorted(p.name for p in folders["out"].iterdir()) == ["specs"]


def test_new_refuses_when_a_file_sits_where_the_specs_folder_goes(folders):
    folders["specs"].rmdir()
    folders["specs"].write_text("not a folder")
    with pytest.raises(sh.SpecHeaderError, match="cannot be created"):
        sh.new_spec("first", "First")
    assert folders["specs"].read_text() == "not a folder"
