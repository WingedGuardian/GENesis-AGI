"""The spec list: states, marks, plans, strays, folders, and when links are trusted.

Spec ids (spec-tracking spec): R-28..R-39, R-42, R-43, A-1..A-4, A-9..A-18, A-28, A-29.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite
import pytest

from genesis.db.crud import spec_pr_links as crud
from genesis.session_awareness import spec_links as sl
from genesis.session_awareness import spec_list as lst
from tests.test_session_awareness.conftest import build_pr_verifications

LINKS = importlib.import_module("genesis.db.migrations.20261231025050_spec_pr_links")
REPO = "owner/repo"
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
THREE = "\n## Decided\n\n## Ruled out\n\n## Acceptance\n"


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "output" / "specs").mkdir(parents=True)
    (home / "output" / "handoffs").mkdir()
    plans = tmp_path / "plans"
    plans.mkdir()
    repo = tmp_path / "checkout"
    repo.mkdir()
    monkeypatch.setenv("GENESIS_HOME", str(home))
    monkeypatch.delenv("GENESIS_OUTPUT_DIR", raising=False)
    monkeypatch.setenv("GENESIS_PLANS_DIR", str(plans))
    monkeypatch.setattr(lst, "repo_root", lambda: repo)
    return {
        "home": home,
        "specs": home / "output" / "specs",
        "plans": plans,
        "out": home / "output",
        "repo": repo,
    }


@pytest.fixture
async def db(tmp_path):
    path = tmp_path / "genesis.db"
    async with aiosqlite.connect(str(path)) as conn:
        await LINKS.up(conn)
        await build_pr_verifications(conn)
        await conn.commit()
        yield conn


def spec(folder: Path, name: str, status: str | None, **fields) -> Path:
    lines = ["---"]
    if status is not None:
        lines.append(f"status: {status}")
    lines += [f"{k}: {v}" for k, v in fields.items()] + ["---", "", "# A spec", ""]
    path = folder / name
    path.write_text("\n".join(lines))
    return path


async def links(
    db, rows, *, at=NOW - timedelta(hours=1), read_id="r1", repo=REPO, n_rows=None, db_file=None
):
    """Write link rows and the worker's record of the read that wrote them."""
    await crud.replace_all(db, [{"repo": repo, **r} for r in rows], read_id)
    cur = await db.execute("PRAGMA database_list")
    main = next(p for _s, name, p in await cur.fetchall() if name == "main")
    record = {
        "version": sl.RECORD_VERSION,
        "last": {"at": at.isoformat(), "outcome": "complete", "reason": None},
        "complete": {
            "at": at.isoformat(),
            "repo": repo,
            "read_id": read_id,
            "n_rows": len(rows) if n_rows is None else n_rows,
            "n_prs": len({r["pr_number"] for r in rows}),
            "db": db_file or str(Path(main).resolve()),
        },
    }
    path = sl.record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record))


def link(name, number, state, merged_at=None):
    return {"spec_name": name, "pr_number": number, "pr_state": state, "merged_at": merged_at}


def by_name(view):
    return {s["name"]: s for s in view["specs"]}


async def test_each_state_and_its_count_beside_the_total(home, db):
    # A-1 and A-10.
    s = home["specs"]
    evidence = home["out"] / "spec-verifications" / "v.md"
    evidence.parent.mkdir()
    evidence.write_text("all items met")
    spec(s, "2026-12-01-dropped-design.md", "dropped no longer wanted")
    spec(s, "2026-12-01-odd-design.md", "active")
    spec(s, "2026-12-01-draft-design.md", "draft")
    spec(s, "2026-12-01-building-design.md", "approved 2026-12-01")
    spec(s, "2026-12-01-verified-design.md", "approved", verified=f"2026-12-20 {evidence}")
    spec(s, "2026-12-01-merged-design.md", "approved", updated="2026-12-21")
    spec(s, "2026-12-01-closed-design.md", "approved")
    spec(s, "2026-12-01-waiting-design.md", "approved")
    await links(
        db,
        [
            link("2026-12-01-building-design.md", 1, "open"),
            link("2026-12-01-verified-design.md", 2, "merged", "2026-12-19T10:00:00Z"),
            link("2026-12-01-merged-design.md", 3, "merged", "2026-12-02T10:00:00Z"),
            link("2026-12-01-merged-design.md", 4, "closed"),
            link("2026-12-01-closed-design.md", 5, "closed"),
        ],
    )
    view = await lst.build_spec_list(db, now=NOW)
    states = {n: e["state"] for n, e in by_name(view).items()}
    assert states == {
        "2026-12-01-dropped-design.md": "dropped or superseded",
        "2026-12-01-odd-design.md": "status not readable",  # A-5
        "2026-12-01-draft-design.md": "draft",
        "2026-12-01-building-design.md": "building",
        "2026-12-01-verified-design.md": "verified",
        "2026-12-01-merged-design.md": "merged, not verified",
        "2026-12-01-closed-design.md": "started, PRs closed",
        "2026-12-01-waiting-design.md": "approved, not started",
    }
    assert view["counts"]["total"] == 8 and view["counts"]["unknown"] == 0
    assert all(view["counts"][st] == 1 for st in lst.STATES if st != "unknown")
    merged = by_name(view)["2026-12-01-merged-design.md"]
    assert merged["prs"] == {"open": [], "merged": [3], "closed": [4]}
    assert merged["age_days"] == 10  # from `updated`, not the name
    assert by_name(view)["2026-12-01-waiting-design.md"]["age_days"] == 30  # from the name
    assert view["links"]["trusted"] and view["orphan_spec_names"] == []


async def test_a_spec_is_listed_the_moment_it_is_saved(home, db):
    # A-2, A-3, A-4.
    s = home["specs"]
    (s / "2026-12-30-bare-design.md").write_text("# no header\n")
    (s / "notes-three.md").write_text("# x\n" + THREE)
    (s / "notes-two.md").write_text("# x\n## Decided\n## Ruled out\n")
    five = THREE + "## Premise checks\n## Definition of Verified\n"
    (s / "2026-12-30-bare-design.pre-am3.md").write_text(five)
    (s / "2026-12-30-bare-design.analysis.md").write_text(five)
    view = await lst.build_spec_list(db, now=NOW)
    names = by_name(view)
    assert names["2026-12-30-bare-design.md"]["state"] == "status not readable"
    assert names["notes-three.md"]["state"] == "status not readable"
    assert "notes-two.md" not in names
    assert not any("pre-am3" in n or "analysis" in n for n in names)
    assert not any("pre-am3" in s["path"] or "analysis" in s["path"] for s in view["strays"])


async def test_verified_moves_with_later_pull_requests(home, db):
    # A-9: date-only covers its UTC day; a time covers up to that minute.
    s = home["specs"]
    evidence = home["out"] / "e.md"
    evidence.write_text("x")
    name = "2026-12-01-v-design.md"
    timed = "2026-12-01-t-design.md"
    spec(s, name, "approved", verified=f"2026-12-20 {evidence}")
    spec(s, timed, "approved", verified=f"2026-12-20T10:00Z {evidence}")

    async def state(rows):
        await links(db, rows)
        return {n: e["state"] for n, e in by_name(await lst.build_spec_list(db, now=NOW)).items()}

    assert (await state([]))[name] == "verified"
    assert (await state([link(name, 1, "open")]))[name] == "building"
    assert (await state([link(name, 1, "merged", "2026-12-21T00:00:01Z")]))[
        name
    ] == "merged, not verified"
    same_day = await state(
        [
            link(name, 1, "merged", "2026-12-20T23:59:00Z"),
            link(timed, 2, "merged", "2026-12-20T10:05:00Z"),
        ]
    )
    assert same_day[name] == "verified"
    assert same_day[timed] == "merged, not verified"


async def test_marks_and_the_verification_count(home, db):
    s = home["specs"]
    evidence = home["out"] / "e.md"
    evidence.write_text("x")
    spec(s, "2026-12-01-p-design.md", "approved", parked="until the board is on")
    spec(s, "2026-12-01-bad-design.md", "approved", verified="2026-02-30 /nope")
    spec(s, "2026-12-01-v-design.md", "approved", verified=f"2026-12-20 {evidence}")
    spec(s, "2026-12-01-old-design.md", "superseded by 2026-12-02-new-design.md")
    await links(
        db,
        [
            link("2026-12-01-v-design.md", 7, "merged", "2026-12-01T00:00:00Z"),
            link("2026-12-01-v-design.md", 8, "merged", "2026-12-02T00:00:00Z"),
        ],
    )
    await db.execute(
        "INSERT INTO pr_verifications (repo, pr_number, merged_at, status, created_at) VALUES (?, 7, ?, 'closed', ?)",
        (REPO, "2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z"),
    )
    await db.commit()
    view = by_name(await lst.build_spec_list(db, now=NOW))
    assert view["2026-12-01-p-design.md"]["marks"] == ["parked"]
    assert view["2026-12-01-p-design.md"]["state"] == "approved, not started"
    assert view["2026-12-01-bad-design.md"]["marks"] == ["verified line not readable"]  # A-8
    assert view["2026-12-01-bad-design.md"]["state"] == "approved, not started"
    assert view["2026-12-01-v-design.md"]["verifications_closed"] == {"closed": 1, "of": 2}
    assert view["2026-12-01-old-design.md"]["replaced_by"] == "2026-12-02-new-design.md"


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        ("no_record", "no read recorded"),
        ("stale", "older than"),
        ("future", "in the future"),
        ("other_db", "another database"),
        ("mismatch", "does not match"),
        ("wrong_version", "version"),
        ("restored", "does not match"),  # same count, rows from another read
    ],
)
async def test_untrusted_links_make_every_approved_spec_unknown(home, db, setup, reason):
    # A-11: with the reason named, and the approved count still including them.
    s = home["specs"]
    spec(s, "2026-12-01-a-design.md", "approved")
    spec(s, "2026-12-01-b-design.md", "approved")
    spec(s, "2026-12-01-d-design.md", "draft")
    if setup != "no_record":
        kw = {
            "stale": {"at": NOW - timedelta(days=3)},
            "future": {"at": NOW + timedelta(hours=2)},
            "other_db": {"db_file": "/elsewhere/genesis.db"},
            "mismatch": {"n_rows": 5},
            "wrong_version": {},
            "restored": {},
        }[setup]
        await links(db, [link("2026-12-01-a-design.md", 1, "open")], **kw)
        if setup == "wrong_version":
            data = json.loads(sl.record_path().read_text())
            data["version"] = 99
            sl.record_path().write_text(json.dumps(data))
        if setup == "restored":
            await db.execute("UPDATE spec_pr_links SET read_id = 'from-a-backup'")
            await db.commit()
    view = await lst.build_spec_list(db, now=NOW)
    assert not view["links"]["trusted"] and reason in view["links"]["reason"]
    states = {n: e["state"] for n, e in by_name(view).items()}
    assert states["2026-12-01-a-design.md"] == states["2026-12-01-b-design.md"] == "unknown"
    assert states["2026-12-01-d-design.md"] == "draft"
    assert view["counts"]["unknown"] == 2 and view["counts"]["total"] == 3


async def test_a_missing_link_table_is_unknown_not_zero(home, tmp_path):
    # A-11, A-13: no table, no record, no GitHub: statuses still listed, nothing raised.
    spec(home["specs"], "2026-12-01-a-design.md", "approved")
    async with aiosqlite.connect(str(tmp_path / "bare.db")) as bare:
        no_record = await lst.build_spec_list(bare, now=NOW)
        await links(bare, [])  # a record of a complete read, but no table
        no_table = await lst.build_spec_list(bare, now=NOW)
    assert by_name(no_record)["2026-12-01-a-design.md"]["state"] == "unknown"
    assert by_name(no_table)["2026-12-01-a-design.md"]["state"] == "unknown"
    assert "does not exist" in no_table["links"]["reason"]


async def test_a_failed_read_after_a_complete_one_keeps_the_complete_states(home, db):
    # A-12.
    spec(home["specs"], "2026-12-01-a-design.md", "approved")
    await links(db, [link("2026-12-01-a-design.md", 1, "open")])
    data = json.loads(sl.record_path().read_text())
    data["last"] = {"at": NOW.isoformat(), "outcome": "failed", "reason": "incomplete: read 3 of 5"}
    sl.record_path().write_text(json.dumps(data))
    view = await lst.build_spec_list(db, now=NOW)
    assert by_name(view)["2026-12-01-a-design.md"]["state"] == "building"
    assert view["links"]["last_read"]["outcome"] == "failed"
    assert view["links"]["last_complete"]["at"] == (NOW - timedelta(hours=1)).isoformat()


async def test_rows_for_another_repository_are_ignored(home, db):
    # A-28.
    spec(home["specs"], "2026-12-01-a-design.md", "approved")
    await links(db, [link("2026-12-01-a-design.md", 1, "open")])
    await db.execute(
        "INSERT INTO spec_pr_links VALUES ('old/repo', '2026-12-01-a-design.md', 9, 'merged', NULL, 'r0')"
    )
    await db.commit()
    view = await lst.build_spec_list(db, now=NOW)
    assert view["links"]["trusted"]
    assert by_name(view)["2026-12-01-a-design.md"]["prs"]["merged"] == []


async def test_plans_under_their_spec_and_counted(home, db):
    # A-16.
    spec(home["specs"], "2026-12-01-a-design.md", "approved")
    p = home["plans"]
    (p / "carry.md").write_text("---\nstatus: active\nspec: `2026-12-01-a-design.md`\n---\n")
    (p / "pathy.md").write_text(
        "---\nstatus: done\nspec: ~/.genesis/output/specs/2026-12-01-a-design.md\n---\n"
    )
    (p / "none.md").write_text("---\nstatus: active\nspec: none skip-list docs only\n---\n")
    (p / "bare.md").write_text("---\nstatus: stalled\n---\n")
    (p / "noheader.md").write_text("# just notes\n")
    (p / "x-agent-a0123456789abcdef.md").write_text("---\nstatus: active\n---\n")
    view = await lst.build_spec_list(db, now=NOW)
    plans = by_name(view)["2026-12-01-a-design.md"]["plans"]
    assert sorted((x["name"], x["status"]) for x in plans) == [
        ("carry.md", "active"),
        ("pathy.md", "done"),
    ]
    assert view["plans"] == {
        "total": 4,
        "without_a_listed_spec": {"active": 1, "stalled": 1},
        "neither_spec_form": 1,
        "no_header": 1,
    }


async def test_each_stray_kind_is_reported_and_others_are_not(home, db):
    # A-17, AM-1.
    s, p, out, h = home["specs"], home["plans"], home["out"], home["home"]
    (s / "fable-leverage-spec.md").write_text("# a spec by another name\n")  # kind 3
    (s / "Thing-Spec.md").write_text("# capitalised: R-7, compared exactly\n")
    (s / "notes.md").write_text("# nothing spec-like\n")
    (p / "fetch-guard.md").write_text("---\nstatus: active\n---\n" + THREE)  # kind 2
    (out / "handoffs" / "2026-12-27-x-spec.md").write_text(THREE)  # kind 2
    (out / "loose.md").write_text(THREE)  # kind 2
    (out / "loose.txt").write_text(THREE)  # AM-1: .md only
    (out / "plans").mkdir()
    (out / "plans" / "p.md").write_text("x")  # kind 1
    (h / "specs").mkdir()
    (h / "specs" / "s.md").write_text("x")  # kind 1
    sup = home["repo"] / "docs" / "superpowers" / "specs"
    sup.mkdir(parents=True)
    (sup / "d.md").write_text("x")  # kind 1
    view = await lst.build_spec_list(db, now=NOW)
    paths = {Path(x["path"]).relative_to(home["home"].parent).as_posix() for x in view["strays"]}
    assert paths == {
        "home/output/specs/fable-leverage-spec.md",
        "plans/fetch-guard.md",
        "home/output/handoffs/2026-12-27-x-spec.md",
        "home/output/loose.md",
        "home/output/plans/p.md",
        "home/specs/s.md",
        "checkout/docs/superpowers/specs/d.md",
    }


async def test_missing_and_unreadable_folders(home, db, monkeypatch, tmp_path):
    # A-18.
    monkeypatch.setenv("GENESIS_PLANS_DIR", str(tmp_path / "no-such-plans"))
    spec(home["specs"], "2026-12-01-a-design.md", "approved")
    view = await lst.build_spec_list(db, now=NOW)
    assert view["folders"]["plans"] == {"path": str(tmp_path / "no-such-plans"), "status": "absent"}
    assert view["plans"]["total"] == 0
    real_scan = lst._scan
    monkeypatch.setattr(
        lst, "_scan", lambda f: ("unknown", []) if f == home["specs"] else real_scan(f)
    )
    view = await lst.build_spec_list(db, now=NOW)
    assert view["folders"]["specs"]["status"] == "unknown"
    assert view["counts"] is None and view["specs"] == []


async def test_the_state_filter_narrows_the_listing_only(home, db):
    spec(home["specs"], "2026-12-01-a-design.md", "draft")
    spec(home["specs"], "2026-12-01-b-design.md", "approved")
    await links(db, [])
    view = await lst.build_spec_list(db, now=NOW, state="draft")
    assert [x["name"] for x in view["specs"]] == ["2026-12-01-a-design.md"]
    assert view["counts"]["total"] == 2


def _snapshot(root: Path) -> dict:
    snap = {}
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            p = Path(dirpath) / f
            snap[str(p)] = (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
    return snap


async def test_the_list_writes_nothing(home, tmp_path):
    # A-15: a read-only connection, and every folder it reads unchanged.
    path = tmp_path / "ro.db"
    async with aiosqlite.connect(str(path)) as rw:
        await LINKS.up(rw)
        await build_pr_verifications(rw)
        await rw.commit()
        spec(home["specs"], "2026-12-01-a-design.md", "approved")
        await links(rw, [link("2026-12-01-a-design.md", 1, "merged", "2026-12-01T00:00:00Z")])
    (home["plans"] / "p.md").write_text("---\nstatus: active\n---\n")
    before = _snapshot(tmp_path)
    async with aiosqlite.connect(f"file:{path}?mode=ro", uri=True) as ro:
        view = await lst.build_spec_list(ro, now=NOW)
    assert by_name(view)["2026-12-01-a-design.md"]["state"] == "merged, not verified"
    assert _snapshot(tmp_path) == before


async def test_unreadable_stray_folders_and_plans_are_unknown_not_empty(home, db, monkeypatch):
    # R-39 (review S-1): every folder read is reported; unknown is never shown as none.
    spec(home["specs"], "2026-12-01-a-design.md", "approved")
    await links(db, [])
    real_scan = lst._scan
    blind = {home["out"], home["plans"]}
    monkeypatch.setattr(lst, "_scan", lambda f: ("unknown", []) if f in blind else real_scan(f))
    view = await lst.build_spec_list(db, now=NOW)
    assert view["folders"]["output"]["status"] == "unknown"
    assert view["strays_complete"] is False
    assert view["plans"]["total"] is None
    assert by_name(view)["2026-12-01-a-design.md"]["plans"] is None


async def test_issues_carry_numbers_only_and_untrusted_links_carry_no_pr_lists(home, db):
    # R-33/R-59 (review S-2) and R-31 (review S-4).
    spec(
        home["specs"],
        "2026-12-01-a-design.md",
        "approved",
        issues='["#3492", "#2978 (C2 arms live; waits for D2)", 12]',
    )
    view = await lst.build_spec_list(db, now=NOW)  # no record: links untrusted
    entry = by_name(view)["2026-12-01-a-design.md"]
    assert entry["issues"] == [2978, 3492]  # with #N numbers present, a bare 12 is not one
    assert entry["prs"] is None and entry["state"] == "unknown"


async def test_build_lane_plans_are_plans_not_strays(home, db):
    # AM-4, AM-5.
    spec(home["specs"], "2026-12-01-a-design.md", "approved")
    build = home["home"] / "plans"
    build.mkdir()
    (build / "build-abc123.md").write_text(
        "---\nstatus: active\nspec: 2026-12-01-a-design.md\n---\n"
    )
    (build / "other.md").write_text("x")
    await links(db, [])
    view = await lst.build_spec_list(db, now=NOW)
    plans = by_name(view)["2026-12-01-a-design.md"]["plans"]
    assert plans == [{"name": "build-abc123.md", "status": "active"}]
    names = {Path(s["path"]).name for s in view["strays"]}
    assert "other.md" in names and "build-abc123.md" not in names


async def test_a_subagent_plan_with_no_header_counts_as_no_header(home, db):
    # R-36: every .md in the plans folder with no header is counted.
    (home["plans"] / "x-agent-a0123456789abcdef.md").write_text("# no header\n")
    view = await lst.build_spec_list(db, now=NOW)
    assert view["plans"]["no_header"] == 1


async def test_a_merge_time_with_no_zone_counts_as_later_than_verified(home, db):
    evidence = home["out"] / "e.md"
    evidence.write_text("x")
    name = "2026-12-01-v-design.md"
    spec(home["specs"], name, "approved", verified=f"2026-12-20 {evidence}")
    await links(db, [link(name, 1, "merged", "2026-12-01T10:00:00")])
    assert by_name(await lst.build_spec_list(db, now=NOW))[name]["state"] == "merged, not verified"


async def test_a_record_naming_no_database_is_not_trusted(home):
    spec(home["specs"], "2026-12-01-a-design.md", "approved")
    async with aiosqlite.connect(":memory:") as mem:  # a database with no file path
        await LINKS.up(mem)
        await links(mem, [])
        data = json.loads(sl.record_path().read_text())
        del data["complete"]["db"]  # a record naming no database
        sl.record_path().write_text(json.dumps(data))
        view = await lst.build_spec_list(mem, now=NOW)
    assert not view["links"]["trusted"] and "another database" in view["links"]["reason"]


async def test_a_missing_table_is_named_even_with_no_record(home, tmp_path):
    # The plan's order: the missing table is the reason, not the absent read.
    spec(home["specs"], "2026-12-01-a-design.md", "approved")
    async with aiosqlite.connect(str(tmp_path / "bare.db")) as bare:
        view = await lst.build_spec_list(bare, now=NOW)
    assert "does not exist" in view["links"]["reason"]


@pytest.mark.parametrize(
    ("value", "numbers"),
    [
        ("none found (gh pr/issue search ..., 2026-11-07)", None),
        (
            "#4734 (closed by PR 1), #4572 (part 2 delivered by PR 3), filed 2026-11-20",
            [4572, 4734],
        ),
        ("none filed yet; from section 11. Related: #4602", [4602]),
        ("unchecked  # see Premise 4", None),
        ("[12, 34]", [12, 34]),
        ("[12] # see #9", [12]),
        ('"#12  #34"', [12, 34]),
        ('["#3492", "#2978 (waits)"]', [2978, 3492]),
        ("", None),
    ],
)
def test_issue_numbers_take_only_issue_numbers(value, numbers):
    # R-33/R-59: dates, section numbers and PR ordinals in free text are not issues.
    assert lst._issue_numbers(value) == numbers


async def test_an_unreadable_specs_folder_or_file_makes_the_stray_search_incomplete(
    home, db, monkeypatch
):
    real_scan = lst._scan
    monkeypatch.setattr(
        lst, "_scan", lambda f: ("unknown", []) if f == home["specs"] else real_scan(f)
    )
    assert (await lst.build_spec_list(db, now=NOW))["strays_complete"] is False
    monkeypatch.setattr(lst, "_scan", real_scan)
    (home["out"] / "x.md").write_text("x")
    real_read = lst._read
    monkeypatch.setattr(lst, "_read", lambda p: None if p.endswith("/x.md") else real_read(p))
    view = await lst.build_spec_list(db, now=NOW)
    assert view["strays_complete"] is False
    assert view["unreadable_files"] == [str(home["out"] / "x.md")]  # listed once


async def test_a_headerless_build_lane_plan_counts_as_no_header(home, db):
    # AM-6: the build lane writes its plans with no header today.
    build = home["home"] / "plans"
    build.mkdir()
    (build / "build-abc.md").write_text("# Build: something\n")
    view = await lst.build_spec_list(db, now=NOW)
    assert view["plans"]["no_header"] == 1
    assert not any("build-abc" in s["path"] for s in view["strays"])


async def test_an_unreadable_build_lane_folder_makes_plan_counts_unknown(home, db, monkeypatch):
    build = home["home"] / "plans"
    build.mkdir()
    real_scan = lst._scan
    monkeypatch.setattr(lst, "_scan", lambda f: ("unknown", []) if f == build else real_scan(f))
    view = await lst.build_spec_list(db, now=NOW)
    assert view["plans"]["total"] is None


async def test_an_unreadable_plan_makes_plan_counts_unknown_and_a_named_spec_does_not_block_strays(
    home, db, monkeypatch
):
    # R-39: a short plan count is unknown, not a number; an unreadable -design.md
    # is a spec by its name, so no stray rule needed to read it.
    (home["plans"] / "a.md").write_text("---\nstatus: active\n---\n")
    (home["plans"] / "b.md").write_text("---\nstatus: active\n---\n")
    (home["specs"] / "2026-12-01-x-design.md").write_text("---\nstatus: draft\n---\n")
    real_read = lst._read
    monkeypatch.setattr(
        lst, "_read", lambda p: None if p.endswith("-x-design.md") else real_read(p)
    )
    view = await lst.build_spec_list(db, now=NOW)
    assert view["strays_complete"] is True  # its name settled it: no stray rule read it
    assert by_name(view)["2026-12-01-x-design.md"]["state"] == "status not readable"
    monkeypatch.setattr(lst, "_read", lambda p: None if p.endswith("/b.md") else real_read(p))
    view = await lst.build_spec_list(db, now=NOW)
    assert view["plans"]["total"] is None
    # The plans folder is also a stray-search place, so b.md might have been one.
    assert view["strays_complete"] is False


@pytest.mark.parametrize("value", ["[12, two]", "[12, ²]", "[12, ①]", "[12, ١٢]"])
def test_issue_numbers_never_raise_on_unicode_digits(value):
    # A header value aborting the whole listing would hide every spec.
    assert lst._issue_numbers(value) == [12]


async def _one_spec_linked_and_planned(home, db, name):
    await links(db, [link(name, 7, "open")])
    (home["plans"] / "p.md").write_text(f"---\nstatus: active\nspec: {name}\n---\n")


async def test_an_unreadable_specs_folder_makes_orphans_and_unlinked_plans_unknown(
    home, db, monkeypatch
):
    spec(home["specs"], "2026-12-01-a-design.md", "approved")
    await _one_spec_linked_and_planned(home, db, "2026-12-01-a-design.md")
    view = await lst.build_spec_list(db, now=NOW)
    assert view["orphan_spec_names"] == [] and view["plans"]["without_a_listed_spec"] == {}
    real_scan = lst._scan
    monkeypatch.setattr(
        lst, "_scan", lambda f: ("unknown", []) if f == home["specs"] else real_scan(f)
    )
    view = await lst.build_spec_list(db, now=NOW)
    assert view["counts"] is None
    assert view["orphan_spec_names"] is None
    assert view["plans"]["without_a_listed_spec"] is None
    # Counts that never compare against the set of specs stay numbers.
    assert view["plans"]["total"] == 1 and view["plans"]["neither_spec_form"] == 0


async def test_an_unreadable_file_that_only_its_text_makes_a_spec_makes_counts_unknown(
    home, db, monkeypatch
):
    (home["specs"] / "notes.md").write_text("---\nstatus: approved\n---\n" + THREE)
    await _one_spec_linked_and_planned(home, db, "notes.md")
    view = await lst.build_spec_list(db, now=NOW)
    assert view["counts"]["total"] == 1 and view["orphan_spec_names"] == []
    real_read = lst._read
    monkeypatch.setattr(lst, "_read", lambda p: None if p.endswith("/notes.md") else real_read(p))
    view = await lst.build_spec_list(db, now=NOW)
    assert view["folders"]["specs"]["status"] == "ok"
    assert view["specs_complete"] is False
    assert view["counts"] is None
    assert [s["name"] for s in view["specs"]] == []  # the unreadable one cannot be listed
    assert view["orphan_spec_names"] is None
    assert view["plans"]["without_a_listed_spec"] is None
    assert view["unreadable_files"] == [str(home["specs"] / "notes.md")]


async def test_an_unreadable_design_file_still_counts_as_a_spec(home, db, monkeypatch):
    # Its name makes it a spec, so the set of specs is still known.
    spec(home["specs"], "2026-12-01-a-design.md", "approved")
    await links(db, [link("2026-12-01-a-design.md", 7, "open")])
    real_read = lst._read
    monkeypatch.setattr(
        lst, "_read", lambda p: None if p.endswith("/2026-12-01-a-design.md") else real_read(p)
    )
    view = await lst.build_spec_list(db, now=NOW)
    assert view["specs_complete"] is True
    assert view["counts"]["total"] == 1
    assert view["counts"]["status not readable"] == 1
    assert view["links"]["trusted"] and view["orphan_spec_names"] == []
