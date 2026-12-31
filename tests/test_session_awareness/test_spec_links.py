"""The spec link read: search completeness, Spec: line parsing, the table swap, the record.

Spec ids (spec-tracking spec): R-20..R-27, A-20..A-23, A-27, A-28 (writer side).
The worker-level cases (A-24, A-25, A-26, AM-3) are in test_repo_pulse_worker.py.
"""

from __future__ import annotations

import importlib
import json
from datetime import date, timedelta
from pathlib import Path

import aiosqlite
import pytest

from genesis.db.crud import spec_pr_links as crud
from genesis.db.schema._tables import TABLES
from genesis.session_awareness import repo_pulse_gh as gh
from genesis.session_awareness import spec_links as sl
from tests.conftest import private_module

REPO = "owner/repo"
GATE = Path(__file__).resolve().parents[2] / "scripts" / "hooks" / "pr_open_review_gate.py"
MIGRATION = importlib.import_module("genesis.db.migrations.20261231025050_spec_pr_links")


def _item(number, state="open", body="", merged_at=None):
    return {
        "number": number,
        "state": state,
        "body": body,
        "pull_request": {"merged_at": merged_at},
    }


def search_runner(
    items, *, total=None, incomplete=False, totals=None, fail_on_page=None, per_page=100
):
    """A fake gh runner answering search/issues pages from ``items`` (oldest first).

    ``totals`` maps page -> total_count to simulate a total moving mid-read.
    """
    calls: list[list[str]] = []

    async def run(argv):
        calls.append(argv)
        if argv[:3] == ["gh", "repo", "view"]:
            return 0, REPO + "\n", ""
        fields = dict(a.split("=", 1) for a in argv if "=" in a and not a.startswith("q="))
        page = int(fields["page"])
        if fail_on_page == page:
            return 1, "", "API rate limit exceeded"
        start = (page - 1) * per_page
        body = {
            "total_count": (totals or {}).get(page, len(items) if total is None else total),
            "incomplete_results": incomplete,
            "items": items[start : start + per_page],
        }
        return 0, json.dumps(body), ""

    run.calls = calls
    return run


@pytest.fixture
async def db_path(tmp_path):
    path = tmp_path / "genesis.db"
    async with aiosqlite.connect(str(path)) as db:
        await MIGRATION.up(db)
        await db.commit()
    return path


async def _rows(db_path):
    async with aiosqlite.connect(str(db_path)) as db:
        return await crud.list_rows(db, REPO)


# ── Spec: lines ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("word", "name"),
    [
        ("2026-12-30-x-design.md", "2026-12-30-x-design.md"),
        ("`2026-12-30-x-design.md`", "2026-12-30-x-design.md"),
        ("~/.genesis/output/specs/2026-12-30-x-design.md.", "2026-12-30-x-design.md"),  # A-27
        ("2026-12-30-x-design", "2026-12-30-x-design.md"),
        ("none", None),
        ("None", None),
        ("bad|name.md", None),
        ("a" * 253 + ".md", None),  # 256 characters
        ("a" * 252 + ".md", "a" * 252 + ".md"),
        ("`", None),
    ],
)
def test_normalise(word, name):
    assert sl.normalise(word) == name


BODIES = [
    "Spec: 2026-12-30-a-design.md\n",
    "- **Spec:** `2026-12-30-b-design.md` and more\n",
    "> spec: c.md\nSpec: d-design.md\n",
    "Text Spec: not-at-line-start.md\n",
    "**Spec**: e.md\n",
    "Spec check: CLEAN f.md\n",
    "Spec:g.md\n",
    "  * Spec:   h.md trailing\r\n",
]


@pytest.mark.parametrize("body", BODIES)
def test_spec_line_regex_matches_the_pr_open_gate(body):
    gate = private_module("_gate_for_spec_link_parity", GATE)
    ours = [m.group(1) for m in sl._BODY_SPEC.finditer(body)]
    theirs = [m.group(1) for m in gate._BODY_SPEC.finditer(body)]
    assert ours == theirs


def test_links_from_body_reads_every_spec_line_once():
    body = "Spec: a-design.md\nSpec: `a-design.md`\nSpec: none (skip-list)\n- Spec: b-design\n"
    assert sl.links_from_body(body) == ["a-design.md", "b-design.md"]
    assert sl.links_from_body("") == []


# ── the search ────────────────────────────────────────────────────────────────


async def test_complete_search_pages_until_the_total():
    items = [_item(n, body=f"Spec: s{n}-design.md") for n in range(1, 251)]
    run = search_runner(items)
    out = await gh.search_spec_prs(runner=run)
    assert out["repo"] == REPO and [p["number"] for p in out["prs"]] == list(range(1, 251))
    pages = [a for a in run.calls if "search/issues" in a]
    assert len(pages) == 3
    assert all("sort=created" in a and "order=asc" in a for a in pages)


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"total": 5}, "incomplete: read 3 of 5"),  # A-21
        ({"incomplete": True}, "flagged the search result incomplete"),
        ({"totals": {1: 150, 2: 151}}, "total changed"),
        ({"fail_on_page": 1}, "search failed"),
    ],
)
async def test_incomplete_searches_are_errors(kwargs, reason):
    items = (
        [_item(n) for n in range(1, 4)]
        if "totals" not in kwargs
        else [_item(n) for n in range(1, 151)]
    )
    out = await gh.search_spec_prs(repo=REPO, runner=search_runner(items, **kwargs))
    assert reason in out["error"]


async def test_a_malformed_item_fails_the_read():
    items = [_item(1), {"number": "2", "state": "open"}]
    out = await gh.search_spec_prs(repo=REPO, runner=search_runner(items))
    assert "malformed" in out["error"]


async def test_over_the_ceiling_the_search_splits_by_creation_date():
    calls = []

    # 1,500 pull requests, pull request n created on day n after 2012-01-01, so
    # a created:lo..hi range holds exactly the ones dated inside it.
    created = {n: date(2012, 1, 1) + timedelta(days=n) for n in range(1, 1501)}

    async def run(argv):
        calls.append(argv)
        query = next(a for a in argv if a.startswith("q="))
        page = int(next(a for a in argv if a.startswith("page=")).split("=")[1])
        if "created:" in query:
            lo, hi = (date.fromisoformat(d) for d in query.split("created:")[1].split(".."))
        else:
            lo, hi = date.min, date.max
        pool = [_item(n) for n in sorted(created) if lo <= created[n] <= hi]
        chunk = pool[(page - 1) * 100 : page * 100]
        return (
            0,
            json.dumps({"total_count": len(pool), "incomplete_results": False, "items": chunk}),
            "",
        )

    out = await gh.search_spec_prs(repo=REPO, runner=run)
    assert "error" not in out, out
    assert len(out["prs"]) == 1500
    assert any("created:2008-01-01.." in a for c in calls for a in c)


async def test_a_single_day_over_the_ceiling_fails():
    async def run(argv):
        return 0, json.dumps({"total_count": 1001, "incomplete_results": False, "items": []}), ""

    out = await gh.search_spec_prs(repo=REPO, runner=run)
    assert "more than 1000 results created on" in out["error"]


async def test_no_repo_is_an_error():
    async def run(argv):
        return 1, "", "not a git repository"

    assert (await gh.search_spec_prs(runner=run)) == {"error": "repo slug resolve failed"}


# ── the read: table and record ────────────────────────────────────────────────


async def test_complete_read_replaces_rows_and_records_the_read(db_path, tmp_path):
    # A-20: open, merged, closed unmerged, and a body naming nothing.
    items = [
        _item(1, "open", "Spec: one-design.md"),
        _item(2, "closed", "Spec: one-design.md\nSpec: two-design.md", "2026-12-01T10:00:00Z"),
        _item(3, "closed", "Spec: three-design.md"),
        _item(4, "open", "no spec line here; the search matched the word spec"),
    ]
    root = tmp_path / "repo_pulse"
    out = await sl.run_link_read(db_path, root, runner=search_runner(items))
    assert out["outcome"] == "complete" and out["rows"] == 4
    rows = {(r["spec_name"], r["pr_number"]): r for r in await _rows(db_path)}
    assert rows[("one-design.md", 1)]["pr_state"] == "open"
    assert rows[("one-design.md", 2)]["pr_state"] == "merged"
    assert rows[("two-design.md", 2)]["merged_at"] == "2026-12-01T10:00:00Z"
    assert rows[("three-design.md", 3)]["pr_state"] == "closed"
    record = sl.read_record(sl.record_path(root))
    read_ids = {r["read_id"] for r in rows.values()}
    assert record["complete"]["read_id"] in read_ids and len(read_ids) == 1
    assert record["complete"]["n_rows"] == 4 and record["complete"]["n_prs"] == 4
    assert record["complete"]["db"] == str(Path(db_path).resolve())
    assert record["last"]["outcome"] == "complete"

    # A-20: closed since the last run, Spec: line changed, reopened.
    items = [
        _item(1, "closed", "Spec: one-design.md"),
        _item(2, "closed", "Spec: renamed-design.md", "2026-12-01T10:00:00Z"),
        _item(3, "open", "Spec: three-design.md"),
    ]
    await sl.run_link_read(db_path, root, runner=search_runner(items))
    rows = {(r["spec_name"], r["pr_number"]): r["pr_state"] for r in await _rows(db_path)}
    assert rows == {
        ("one-design.md", 1): "closed",
        ("renamed-design.md", 2): "merged",
        ("three-design.md", 3): "open",
    }


async def test_a_failed_read_keeps_the_table_and_the_last_complete_read(db_path, tmp_path):
    root = tmp_path / "repo_pulse"
    await sl.run_link_read(
        db_path, root, runner=search_runner([_item(1, body="Spec: a-design.md")])
    )
    before_rows = await _rows(db_path)
    before = sl.read_record(sl.record_path(root))
    out = await sl.run_link_read(db_path, root, runner=search_runner([_item(1)], total=2))  # A-21
    assert out["outcome"] == "failed"
    assert await _rows(db_path) == before_rows
    after = sl.read_record(sl.record_path(root))
    assert after["complete"] == before["complete"]
    assert after["last"]["outcome"] == "failed" and "1 of 2" in after["last"]["reason"]


async def test_no_table_writes_nothing_and_records_a_failed_read(tmp_path):
    # A-23: a worker run before the migration has applied.
    path = tmp_path / "bare.db"
    async with aiosqlite.connect(str(path)) as db:
        await db.execute("CREATE TABLE other (x)")
        await db.commit()
    root = tmp_path / "repo_pulse"
    out = await sl.run_link_read(
        path, root, runner=search_runner([_item(1, body="Spec: a-design.md")])
    )
    assert out == {
        "outcome": "failed",
        "reason": "table missing (the migration has not run here yet)",
    }
    record = sl.read_record(sl.record_path(root))
    assert record["last"]["outcome"] == "failed" and record["complete"] is None


async def test_a_failure_inside_the_swap_rolls_back(db_path, tmp_path, monkeypatch):
    # A-22: the replacement is one transaction; a failure part way leaves the old rows.
    root = tmp_path / "repo_pulse"
    await sl.run_link_read(
        db_path, root, runner=search_runner([_item(1, body="Spec: a-design.md")])
    )
    before = await _rows(db_path)
    real = aiosqlite.Connection.executemany

    async def dies_mid_insert(self, sql, params):
        if "INSERT INTO spec_pr_links" in sql:
            await self.execute(
                "INSERT INTO spec_pr_links (repo, spec_name, pr_number, pr_state, read_id) "
                "VALUES ('owner/repo', 'half-design.md', 9, 'open', 'x')"
            )
            raise RuntimeError("killed mid-swap")
        return await real(self, sql, params)

    monkeypatch.setattr(aiosqlite.Connection, "executemany", dies_mid_insert)
    out = await sl.run_link_read(
        db_path, root, runner=search_runner([_item(2, body="Spec: b-design.md")])
    )
    assert out["outcome"] == "failed" and "killed mid-swap" in out["reason"]
    assert await _rows(db_path) == before


async def test_rows_for_another_repository_are_dropped_by_the_next_complete_read(db_path, tmp_path):
    # A-28 (writer side): the table is replaced whole, so a repo change cannot leave rows behind.
    async with aiosqlite.connect(str(db_path)) as db:
        await crud.replace_all(
            db,
            [{"repo": "old/repo", "spec_name": "a-design.md", "pr_number": 1, "pr_state": "open"}],
            "old",
        )
    await sl.run_link_read(db_path, tmp_path / "rp", runner=search_runner([]))
    async with aiosqlite.connect(str(db_path)) as db:
        assert await crud.list_rows(db, "old/repo") == []


async def test_the_migration_ddl_is_the_canonical_one(tmp_path):
    path = tmp_path / "m.db"
    async with aiosqlite.connect(str(path)) as db:
        await MIGRATION.up(db)
        await MIGRATION.up(db)  # idempotent
        cur = await db.execute("SELECT sql FROM sqlite_master WHERE name='spec_pr_links'")
        (sql,) = await cur.fetchone()
    assert " ".join(sql.split()) == " ".join(TABLES["spec_pr_links"].split()).replace(
        "CREATE TABLE IF NOT EXISTS", "CREATE TABLE"
    )


async def test_split_parts_that_miss_a_pull_request_fail_the_read():
    # A pull request outside every date part (created after the top bound, or
    # under a time zone the bounds do not match) must fail the read, not drop.
    async def run(argv):
        query = next(a for a in argv if a.startswith("q="))
        page = int(next(a for a in argv if a.startswith("page=")).split("=")[1])
        if "created:" not in query:
            return (
                0,
                json.dumps({"total_count": 1001, "incomplete_results": False, "items": []}),
                "",
            )
        lo = query.split("created:")[1].split("..")[0]
        pool = [_item(n) for n in (range(1, 501) if lo == "2008-01-01" else range(501, 1001))]
        chunk = pool[(page - 1) * 100 : page * 100]
        return (
            0,
            json.dumps({"total_count": len(pool), "incomplete_results": False, "items": chunk}),
            "",
        )

    out = await gh.search_spec_prs(repo=REPO, runner=run)
    assert out["error"] == "incomplete: the date parts hold 1000 of 1001"


async def test_replace_all_refuses_an_open_transaction(db_path):
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(
            "INSERT INTO spec_pr_links VALUES ('o/r', 'x-design.md', 1, 'open', NULL, 'mine')"
        )
        assert db.in_transaction
        with pytest.raises(RuntimeError, match="no open transaction"):
            await crud.replace_all(db, [], "new")
        await db.commit()  # the caller's own pending write survives
        assert len(await crud.list_rows(db, "o/r")) == 1
