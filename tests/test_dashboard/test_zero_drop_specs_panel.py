"""The Zero-drop tab's "Specs and plans" panel against the payloads the assembler builds.

There is no browser in the suite, so the panel's Alpine expressions are run in
node: the panel's HTML is parsed into a tree, and a walker evaluates every
``x-text``, ``x-show`` and ``:key`` under the ``x-if`` and ``x-for`` scopes they sit
in. The payloads come from ``build_spec_list`` on temporary folders, so a change
to the assembler's shape that the panel does not follow fails here: trusted and
untrusted links, an unreadable specs folder (counts unknown), and the route's
``unavailable`` reply, each with the refresh failing and not. A control mutation
proves the walker reaches the per-spec rows.
"""

from __future__ import annotations

import importlib
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

import aiosqlite
import pytest

from genesis.db.crud import spec_pr_links as crud
from genesis.session_awareness import spec_links as sl
from genesis.session_awareness import spec_list as lst

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "src/genesis/dashboard/templates/partials/tabs/zero_drop.html"
LINKS = importlib.import_module("genesis.db.migrations.20261231025050_spec_pr_links")
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
THREE_HEADINGS = "\n## Decided\n\n## Ruled out\n\n## Acceptance\n"

WALKER = r"""
const fs = require("fs");
const tree = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const payloads = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
let evaluated = 0;
function run(expr, scope) {
  const names = Object.keys(scope);
  evaluated++;
  return new Function(...names, "return (" + expr + ");")(...names.map((n) => scope[n]));
}
function walk(node, scope) {
  const a = node.attrs || {};
  if ("x-data" in a) scope = { ...scope, v: () => scope.$store.genesisDashboard.specListView };
  if ("x-if" in a && !run(a["x-if"], scope)) return;
  if ("x-for" in a) {
    const m = a["x-for"].match(/^\s*(\[[^\]]*\]|[\w$]+)\s+in\s+([\s\S]+)$/);
    for (const item of run(m[2], scope) || []) {
      const inner = { ...scope };
      if (m[1].startsWith("[")) {
        m[1].slice(1, -1).split(",").map((s) => s.trim()).forEach((n, i) => { inner[n] = item[i]; });
      } else {
        inner[m[1]] = item;
      }
      if (":key" in a) run(a[":key"], inner);
      for (const c of node.children) walk(c, inner);
    }
    return;
  }
  for (const k of ["x-text", "x-show", ":key", ":disabled"]) if (k in a) run(a[k], scope);
  for (const c of node.children) walk(c, scope);
}
const failures = [];
for (const [name, payload] of Object.entries(payloads)) {
  for (const failing of [false, true]) {
    const store = {
      specListView: payload,
      fetchState: { specList: { state: "ok", error: null } },
      refreshFailing: () => failing,
      fetchSpecList() {},
    };
    try {
      walk(tree, { $store: { genesisDashboard: store } });
    } catch (e) {
      failures.push(name + " refreshFailing=" + failing + ": " + e.message);
    }
  }
}
console.log(JSON.stringify({ evaluated, failures }));
"""


class _Tree(HTMLParser):
    VOID = {"br", "img", "input", "hr", "meta", "link"}

    def __init__(self):
        super().__init__()
        self.root = {"tag": "root", "attrs": {}, "children": []}
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = {"tag": tag, "attrs": dict(attrs), "children": []}
        self.stack[-1]["children"].append(node)
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_endtag(self, tag):
        while len(self.stack) > 1:
            if self.stack.pop()["tag"] == tag:
                break


def _panel_tree(html: str) -> dict:
    panel = html[html.index("Panel: Specs and plans") :]
    tree = _Tree()
    tree.feed(panel[panel.index("-->") + 3 :])
    return tree.root


@pytest.fixture
async def payloads(tmp_path, monkeypatch):
    home = tmp_path / "home"
    specs = home / "output" / "specs"
    specs.mkdir(parents=True)
    (home / "output" / "handoffs").mkdir()
    plans = tmp_path / "plans"
    plans.mkdir()
    monkeypatch.setenv("GENESIS_HOME", str(home))
    monkeypatch.delenv("GENESIS_OUTPUT_DIR", raising=False)
    monkeypatch.setenv("GENESIS_PLANS_DIR", str(plans))
    monkeypatch.setattr(lst, "repo_root", lambda: tmp_path)
    evidence = home / "output" / "e.md"
    evidence.write_text("x")
    (specs / "2026-12-01-a-design.md").write_text(
        "---\nstatus: approved\nissues: [12]\nparked: later\n---\n"
    )
    (specs / "2026-12-01-b-design.md").write_text(
        f"---\nstatus: approved\nverified: 2026-12-20 {evidence}\n---\n"
    )
    (specs / "2026-12-01-c-design.md").write_text(
        "---\nstatus: superseded by 2026-12-02-d-design.md\n---\n"
    )
    (specs / "2026-12-01-e-design.md").write_text("# no header\n")
    (specs / "notes-spec.md").write_text("# named like one\n")
    (plans / "p.md").write_text("---\nstatus: active\nspec: 2026-12-01-a-design.md\n---\n")
    (plans / "q.md").write_text("---\nstatus: done\n---\n")
    db_path = tmp_path / "g.db"
    async with aiosqlite.connect(str(db_path)) as db:
        await LINKS.up(db)
        rows = [
            {
                "repo": "o/r",
                "spec_name": "2026-12-01-a-design.md",
                "pr_number": 1,
                "pr_state": "open",
            },
            {
                "repo": "o/r",
                "spec_name": "2026-12-01-b-design.md",
                "pr_number": 2,
                "pr_state": "merged",
                "merged_at": "2026-12-19T10:00:00Z",
            },
            {"repo": "o/r", "spec_name": "gone-design.md", "pr_number": 3, "pr_state": "closed"},
        ]
        await crud.replace_all(db, rows, "r1")
        at = (NOW - timedelta(hours=1)).isoformat()
        record = {
            "version": sl.RECORD_VERSION,
            "last": {"at": at, "outcome": "failed", "reason": "incomplete: read 3 of 5"},
            "complete": {
                "at": at,
                "repo": "o/r",
                "read_id": "r1",
                "n_rows": 3,
                "n_prs": 3,
                "db": str(db_path.resolve()),
            },
        }
        sl.record_path().parent.mkdir(parents=True, exist_ok=True)
        sl.record_path().write_text(json.dumps(record))
        trusted = await lst.build_spec_list(db, now=NOW)
        # A file that is a spec only by its headings, and cannot be read: which
        # files are specs is then unknown while the links are still trusted.
        (specs / "notes.md").write_text("---\nstatus: approved\n---\n" + THREE_HEADINGS)
        real_read = lst._read
        monkeypatch.setattr(
            lst, "_read", lambda p: None if p.endswith("/notes.md") else real_read(p)
        )
        file_gap = await lst.build_spec_list(db, now=NOW)
        monkeypatch.setattr(lst, "_read", real_read)
        (specs / "notes.md").unlink()
    async with aiosqlite.connect(":memory:") as mem:
        untrusted = await lst.build_spec_list(mem, now=NOW)
        real_scan = lst._scan
        monkeypatch.setattr(lst, "_scan", lambda f: ("unknown", []) if f == specs else real_scan(f))
        blind = await lst.build_spec_list(mem, now=NOW)
    assert (
        trusted["links"]["trusted"]
        and not untrusted["links"]["trusted"]
        and blind["counts"] is None
        and file_gap["counts"] is None
        and file_gap["links"]["trusted"]
        and file_gap["specs"]
    )
    return {
        "trusted": trusted,
        "untrusted": untrusted,
        "specs_unreadable": blind,
        "a_specs_file_unreadable": file_gap,
        "unavailable": {"status": "unavailable", "reason": "runtime not bootstrapped"},
    }


def _walk(tmp_path, html: str, payloads: dict) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    (tmp_path / "tree.json").write_text(json.dumps(_panel_tree(html)))
    (tmp_path / "payloads.json").write_text(json.dumps(payloads, default=str))
    (tmp_path / "walk.js").write_text(WALKER)
    out = subprocess.run(
        [
            node,
            str(tmp_path / "walk.js"),
            str(tmp_path / "tree.json"),
            str(tmp_path / "payloads.json"),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out.stdout)


async def test_every_panel_expression_evaluates_against_every_payload_shape(tmp_path, payloads):
    result = _walk(tmp_path, TEMPLATE.read_text(), payloads)
    assert result["failures"] == []
    assert result["evaluated"] > 200


async def test_the_walker_reaches_the_per_spec_rows(tmp_path, payloads):
    # Control: a wrong field inside the per-spec loop must fail, or the walker
    # is evaluating nothing.
    html = TEMPLATE.read_text()
    assert html.count('x-text="spec.name"') == 1
    result = _walk(
        tmp_path, html.replace('x-text="spec.name"', 'x-text="spec.nope.name"'), payloads
    )
    assert any("trusted" in f for f in result["failures"])


def test_states_render_in_the_assemblers_order_not_alphabetically():
    # Flask sorts JSON object keys, so the order travels as `states`.
    html = TEMPLATE.read_text()
    assert 'x-for="state in v().states"' in html
    assert "Object.keys(v().counts)" not in html


def test_specs_stay_listed_when_counts_are_unknown():
    # R-39: what depends on an unreadable input is never dropped from the list,
    # so the per-state rows do not sit behind the counts.
    html = TEMPLATE.read_text()
    panel = html[html.index("Panel: Specs and plans") :]
    assert '<template x-if="v().counts !== null">' not in panel
    assert "Object.entries(v().plans.without_a_listed_spec)" in panel
    assert "v().plans.without_a_listed_spec === null" in panel
