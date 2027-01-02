"""The spec list: every spec by state, the plans that carry each out, and misplaced files.

A spec is a file in the specs folder and is its own record, so nothing here
reads a store a session had to remember to write. The list is worked out on
every call from:

- the specs folder (each spec's header: ``spec_header``);
- the plans folder (each plan's ``status`` and ``spec`` header lines);
- the ``spec_pr_links`` table and the worker's record of its last read
  (``spec_links``), which say which pull requests name which spec;
- ``pr_verifications``, for the closed-verification count beside a verified spec;
- the places a misplaced spec or plan could sit.

It writes nothing and makes no network call. One caller per surface, both
through :func:`build_spec_list`: the Zero-drop tab's spec part and the
``spec_list`` MCP tool, so the two cannot disagree. The morning report does not
call it.

A STALE OR HALF-WRITTEN LINK SET IS NEVER SHOWN AS STATES. The rows are trusted
only when the worker's record of its last complete read names this database,
is younger than the worker's cache limit, and every row for its repository
carries the read id it recorded, in the count it recorded. Otherwise every
approved spec is ``unknown`` with the reason, and the count of approved specs
still includes it.
"""

from __future__ import annotations

import asyncio
import os
import re
from datetime import UTC, date, datetime
from pathlib import Path

from genesis.env import genesis_home, output_dir, plans_dir, repo_root, specs_dir
from genesis.session_awareness import spec_header as sh

# Every state, in the order the first match wins (spec R-30).
STATES = (
    "dropped or superseded",
    "status not readable",
    "draft",
    "unknown",
    "building",
    "verified",
    "merged, not verified",
    "started, PRs closed",
    "approved, not started",
)
MARK_PARKED = "parked"
MARK_VERIFIED_UNREADABLE = "verified line not readable"

_SUBAGENT_PLAN = re.compile(r"-agent-a[0-9a-f]{16}\.md$")
_STRAY_NAME_WORDS = ("spec", "design", "plan")


# ── folders ───────────────────────────────────────────────────────────────────


def _scan(folder: Path) -> tuple[str, list[os.DirEntry]]:
    """``(status, regular .md files directly in it)``: ok, absent or unknown."""
    try:
        entries = [
            e
            for e in os.scandir(folder)
            if e.name.endswith(".md") and e.is_file(follow_symlinks=False)
        ]
    except FileNotFoundError:
        return "absent", []
    except OSError:
        return "unknown", []
    return "ok", sorted(entries, key=lambda e: e.name)


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _same(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a == b


def _date_in_name(name: str) -> date | None:
    m = re.match(r"^(\d{4}-\d{2}-\d{2})-", name)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _age_days(updated: str | None, name: str, today: date) -> int | None:
    """Days since the spec's ``updated`` date, else the date in its name, else None."""
    for candidate in ((updated or "")[:10], None):
        if candidate is None:
            day = _date_in_name(name)
        else:
            try:
                day = date.fromisoformat(candidate)
            except ValueError:
                continue
        if day is not None:
            return (today - day).days
    return None


def _first_word(value: str | None) -> str | None:
    words = (value or "").split()
    if not words:
        return None
    return os.path.basename(words[0].strip("`'\"").rstrip(".,;:!?)`'\"")) or None


def _plan_entry(name: str, text: str, source: str) -> dict:
    fields = sh.read_fields(text)
    return {
        "name": name,
        "source": source,
        "status": _first_word(fields.get("status")) or "(none)",
        "spec": _first_word(fields.get("spec")) if "spec" in fields else None,
        "has_spec_field": "spec" in fields,
    }


def _scan_folders(today: date) -> dict:
    """Everything the list reads from disk, in a worker thread (about 1,600 small files).

    Every folder it reads is reported with its status (ok, absent or unknown),
    and a file it could not read is listed, so a part that could not be read
    never looks like a part that found nothing (spec R-39).
    """
    specs_folder, plans_folder = specs_dir(), plans_dir()
    out = output_dir()
    handoffs_folder = out / "handoffs"
    build_plans_folder = genesis_home() / "plans"  # the autonomy build lane's own (AM-4, AM-5)
    folder_status: dict[str, dict] = {}
    unreadable: list[str] = []
    texts: dict[str, str] = {}

    def scan(key: str, folder: Path, *, report_absent: bool = True) -> list[os.DirEntry]:
        status, entries = _scan(folder)
        if report_absent or status != "absent":
            folder_status[key] = {"path": str(folder), "status": status}
        return entries

    def read(path: str) -> str | None:
        if path in failed:
            return None
        if path not in texts:
            text = _read(path)
            if text is None:
                failed.add(path)
                unreadable.append(path)
                return None
            texts[path] = text
        return texts[path]

    failed: set[str] = set()
    stray_gap = False  # a file a stray rule needed to read could not be read
    # A file in the specs folder whose spec-ness needs its text, and could not
    # be read: which files are specs is then not known, as for an unreadable
    # folder. A -design.md name settles it without the text.
    specs_gap = False
    plans_short = False  # a plan file could not be read: the counts are short

    specs: list[dict] = []
    strays: list[dict] = []
    for e in scan("specs", specs_folder):
        kind = sh.classify(e.name, None)
        if kind == "other":
            text = read(e.path)
            stray_gap = stray_gap or text is None  # its spec-ness could not be judged
            specs_gap = specs_gap or text is None
            kind = sh.classify(e.name, text)
        if kind == "spec":
            specs.append({"name": e.name, "text": read(e.path)})
        elif kind == "other" and any(w in e.name for w in _STRAY_NAME_WORDS):
            strays.append({"path": e.path, "kind": "named like a spec in the specs folder"})

    plans: list[dict] = []
    no_header = 0
    plan_entries = scan("plans", plans_folder)
    for e in plan_entries:
        text = read(e.path)
        if text is None:
            plans_short = True
            continue
        if sh.header_bounds(text) is None:
            no_header += 1
        elif not _SUBAGENT_PLAN.search(e.name):
            plans.append(_plan_entry(e.name, text, "plans folder"))
    # The build lane's own plans (AM-5, AM-6): counted as plans, and a headerless
    # one (as the lane writes them today) in the no-header count. Skipped when the
    # plans folder IS that folder, which the loop above already read.
    build_entries: list[os.DirEntry] = []
    build_scanned = not _same(build_plans_folder, plans_folder)
    if build_scanned:
        build_entries = scan("build lane plans", build_plans_folder, report_absent=False)
    for e in build_entries:
        if not e.name.startswith("build-"):
            continue
        text = read(e.path)
        if text is None:
            plans_short = True
            continue
        if sh.header_bounds(text) is None:
            no_header += 1
        else:
            plans.append(_plan_entry(e.name, text, "build lane"))

    # Kind 2: three spec section headings in a .md directly in these folders (AM-1).
    stray_folders = [
        ("plans", plan_entries),
        ("handoffs", scan("handoffs", handoffs_folder)),
        ("output", scan("output", out)),
    ]
    for key, entries in stray_folders:
        for e in entries:
            text = read(e.path)
            stray_gap = stray_gap or text is None
            if text and sh.count_spec_headings(text) >= sh.SPEC_HEADING_THRESHOLD:
                strays.append({"path": e.path, "kind": f"spec-shaped file in the {key} folder"})

    # Kind 1: any .md in a folder named specs or plans under these roots, other
    # than the specs and plans folders and the build lane's own plans (AM-4).
    try:
        superpowers = repo_root() / "docs" / "superpowers"
    except Exception:  # noqa: BLE001 — no checkout here: that root is simply not searched
        superpowers = None
    roots = [("output", out), ("genesis home", genesis_home())]
    roots += [("docs/superpowers", superpowers)] if superpowers else []
    for label, root in roots:
        for sub in ("specs", "plans"):
            folder = root / sub
            if _same(folder, specs_folder) or _same(folder, plans_folder):
                continue
            build_lane = _same(folder, build_plans_folder)
            entries = (
                build_entries
                if build_lane and build_scanned
                else scan(f"{sub} under {label}", folder, report_absent=False)
            )
            for e in entries:
                if build_lane and e.name.startswith("build-"):
                    continue
                strays.append({"path": e.path, "kind": f"in a {sub} folder outside the one place"})

    strays.sort(key=lambda s: s["path"])
    # Plans come from two folders now (AM-5); either one unreadable makes the
    # plan counts unknown rather than short.
    plans_status = folder_status["plans"]["status"]
    if plans_short or folder_status.get("build lane plans", {}).get("status") == "unknown":
        plans_status = "unknown"
    return {
        "folders": folder_status,
        "specs_status": folder_status["specs"]["status"],
        "specs_complete": folder_status["specs"]["status"] != "unknown" and not specs_gap,
        "specs": specs,
        "plans_status": plans_status,
        "plans": plans,
        "plans_no_header": no_header,
        "strays": strays,
        # Complete only when every folder searched could be read (the specs
        # folder too: kind 3 searches it) and every file in them could be read.
        "strays_complete": all(f["status"] != "unknown" for f in folder_status.values())
        and not stray_gap,
        "unreadable": sorted(unreadable),
    }


# ── links ─────────────────────────────────────────────────────────────────────


async def _db_file(db) -> str | None:
    try:
        cur = await db.execute("PRAGMA database_list")
        for _seq, name, path in await cur.fetchall():
            if name == "main" and path:
                return str(Path(path).resolve())
    except Exception:  # noqa: BLE001
        return None
    return None


async def _links(db, now: datetime) -> dict:
    """The trusted link rows, or why there are none (spec R-31)."""
    from genesis.session_awareness import repo_pulse_config as pulse_cfg
    from genesis.session_awareness.spec_links import RECORD_VERSION, read_record, record_path
    from genesis.session_awareness.zero_drop import FUTURE_SKEW_TOLERANCE

    record = read_record(record_path())
    last = record.get("last") if isinstance(record, dict) else None
    complete = record.get("complete") if isinstance(record, dict) else None
    out = {
        "trusted": False,
        "reason": None,
        "last_read": last if isinstance(last, dict) else None,
        "last_complete": None,
        "rows": [],
    }

    def untrusted(reason: str) -> dict:
        out["reason"] = reason
        return out

    # Checked first, in the plan's order: before the migration has run, the
    # reason to show is the missing table, not an absent read.
    try:
        cur = await db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'spec_pr_links'"
        )
        has_table = await cur.fetchone() is not None
    except Exception as exc:  # noqa: BLE001 — an unreadable database is not zero links
        return untrusted(f"the link table could not be read: {type(exc).__name__}")
    if not has_table:
        return untrusted("the link table does not exist yet (the migration has not run)")
    if record is None:
        return untrusted(
            "no read recorded yet (the repo-pulse worker has not run its link read here)"
        )
    if record.get("version") != RECORD_VERSION:
        return untrusted(
            f"the read record is version {record.get('version')!r}, which this code does not read"
        )
    if not isinstance(complete, dict):
        return untrusted("no complete read yet")
    out["last_complete"] = {k: complete.get(k) for k in ("at", "repo", "n_rows", "n_prs")}
    db_file = await _db_file(db)
    if not db_file or complete.get("db") != db_file:
        return untrusted("the last complete read was written for another database")
    try:
        at = datetime.fromisoformat(str(complete.get("at")))
    except ValueError:
        return untrusted("the last complete read has no readable time")
    if at.tzinfo is None:
        return untrusted("the last complete read has no time zone")
    age_s = (now - at).total_seconds()
    if age_s < -FUTURE_SKEW_TOLERANCE.total_seconds():
        return untrusted("the last complete read is dated in the future")
    ttl_s = pulse_cfg.pulse_cache_ttl_s(pulse_cfg.load_config())
    if age_s > ttl_s:
        return untrusted(f"the last complete read is older than {ttl_s // 3600} hours")
    try:
        cur = await db.execute(
            "SELECT spec_name, pr_number, pr_state, merged_at, read_id FROM spec_pr_links WHERE repo = ?",
            (complete.get("repo"),),
        )
        rows = await cur.fetchall()
    except Exception as exc:  # noqa: BLE001 — a missing table or a locked database is not zero links
        if "no such table" in str(exc):
            return untrusted("the link table does not exist yet (the migration has not run)")
        return untrusted(f"the link table could not be read: {type(exc).__name__}")
    if len(rows) != complete.get("n_rows") or any(r[4] != complete.get("read_id") for r in rows):
        return untrusted("the link table does not match the last complete read")
    out["trusted"] = True
    out["rows"] = [
        {"spec_name": r[0], "pr_number": r[1], "pr_state": r[2], "merged_at": r[3]} for r in rows
    ]
    return out


async def _closed_verifications(db, repo: str | None) -> set[int] | None:
    if not repo:
        return None
    try:
        cur = await db.execute(
            "SELECT pr_number FROM pr_verifications WHERE repo = ? AND status = 'closed'", (repo,)
        )
        return {r[0] for r in await cur.fetchall()}
    except Exception:  # noqa: BLE001 — no table on this install: the count is unknown, not zero
        return None


# ── states ────────────────────────────────────────────────────────────────────


def _parse_merged(value: str | None) -> datetime | None:
    """A merge time, or None when absent, unreadable or without a time zone.

    None counts as later than any verified time, the safe direction.
    """
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def _issue_numbers(value: str | None) -> list[int] | None:
    """The issue numbers in an ``issues`` header line; never its other text (R-59).

    Only ``#N`` numbers count, or, with none of those, the bare numbers of a
    plain list (``[12, 34]``). Free text in the value carries dates and section
    numbers that are not issues (measured: 4 of 41 real values), so a bare
    number elsewhere never counts.
    """
    v = re.split(r"\s#(?![0-9])", value or "", maxsplit=1)[0]  # a trailing YAML comment
    marked = re.findall(r"(?<![\w/])#([0-9]+)\b", v)
    if not marked:
        m = re.fullmatch(r"\s*\[(.*)\]\s*", v)
        items = [x.strip(" '\"") for x in m.group(1).split(",")] if m else []
        # ASCII digits only: isdigit() alone passes "²", which int() refuses.
        marked = [x for x in items if x.isascii() and x.isdigit()]
    return sorted({int(n) for n in marked}) or None


def _state(
    status_word: str | None, verified: sh.Verified | None, links_trusted: bool, prs: dict
) -> str:
    if status_word in ("dropped", "superseded"):
        return "dropped or superseded"
    if status_word is None:
        return "status not readable"
    if status_word == "draft":
        return "draft"
    if not links_trusted:
        return "unknown"
    if prs["open"]:
        return "building"
    if verified is not None and verified.counts:
        merged_after = [
            p
            for p in prs["merged"]
            if (t := _parse_merged(p["merged_at"])) is None or t > verified.deadline
        ]
        if not merged_after:
            return "verified"
    if prs["merged"]:
        return "merged, not verified"
    if prs["closed"]:
        return "started, PRs closed"
    return "approved, not started"


async def build_spec_list(db, *, now: datetime | None = None, state: str | None = None) -> dict:
    """The whole list, or one state's specs when ``state`` is given (counts stay whole)."""
    now = now or datetime.now(UTC)
    scanned = await asyncio.to_thread(_scan_folders, now.date())
    plans_known = scanned["plans_status"] != "unknown"
    links = await _links(db, now)

    by_spec: dict[str, dict[str, list[dict]]] = {}
    for row in links["rows"]:
        bucket = by_spec.setdefault(row["spec_name"], {"open": [], "merged": [], "closed": []})
        bucket[row["pr_state"]].append({"number": row["pr_number"], "merged_at": row["merged_at"]})
    repo = (links.get("last_complete") or {}).get("repo")
    closed_verifications = await _closed_verifications(db, repo) if links["trusted"] else None

    plans_by_spec: dict[str, list[dict]] = {}
    spec_names = {s["name"] for s in scanned["specs"]}
    unlinked: dict[str, int] = {}
    neither = 0
    for plan in scanned["plans"]:
        if plan["spec"] in spec_names:
            plans_by_spec.setdefault(plan["spec"], []).append(
                {"name": plan["name"], "status": plan["status"]}
            )
            continue
        unlinked[plan["status"]] = unlinked.get(plan["status"], 0) + 1
        if not plan["has_spec_field"]:
            neither += 1

    specs: list[dict] = []
    for spec in scanned["specs"]:
        text = spec["text"]
        fields = sh.read_fields(text) if text is not None else {}
        word, replacement = sh.parse_status(fields.get("status"))
        verified = sh.parse_verified(fields["verified"]) if "verified" in fields else None
        prs = by_spec.get(spec["name"], {"open": [], "merged": [], "closed": []})
        st = _state(word, verified, links["trusted"], prs)
        marks = []
        if fields.get("parked", "").strip():
            marks.append(MARK_PARKED)
        if verified is not None and not verified.counts:
            marks.append(MARK_VERIFIED_UNREADABLE)
        entry = {
            "name": spec["name"],
            "state": st,
            "marks": marks,
            "age_days": _age_days(fields.get("updated"), spec["name"], now.date()),
            # None, not empty lists, when the links cannot be trusted (R-31).
            "prs": (
                {k: sorted(p["number"] for p in v) for k, v in prs.items()}
                if links["trusted"]
                else None
            ),
            "issues": _issue_numbers(fields.get("issues")),
            "plans": plans_by_spec.get(spec["name"], []) if plans_known else None,
        }
        if st == "dropped or superseded" and replacement:
            entry["replaced_by"] = replacement
        if st == "verified":
            merged = entry["prs"]["merged"]
            entry["verifications_closed"] = (
                None
                if closed_verifications is None
                else {"closed": sum(n in closed_verifications for n in merged), "of": len(merged)}
            )
        specs.append(entry)

    # Counts, orphan names and plans without a listed spec all compare against
    # the set of specs, so all are unknown while that set is (R-39).
    specs_known = scanned["specs_complete"]
    counts = (
        {s: sum(1 for x in specs if x["state"] == s) for s in STATES} | {"total": len(specs)}
        if specs_known
        else None
    )
    orphans = (
        sorted({r["spec_name"] for r in links["rows"]} - spec_names)
        if links["trusted"] and specs_known
        else None
    )
    return {
        "computed_at": now.isoformat(),
        # The display order of `counts`: a JSON object's keys get sorted on the
        # way out (Flask's default), so the order travels as its own list.
        "states": list(STATES),
        "folders": scanned["folders"],
        "links": {k: links[k] for k in ("trusted", "reason", "last_read", "last_complete")},
        "counts": counts,
        # False when the specs folder, or a file in it whose spec-ness needs its
        # text, could not be read: counts and the names-based fields are then null.
        "specs_complete": specs_known,
        "specs": [s for s in specs if state is None or s["state"] == state],
        "plans": {
            "total": len(scanned["plans"]) if plans_known else None,
            "without_a_listed_spec": unlinked if plans_known and specs_known else None,
            "neither_spec_form": neither if plans_known else None,
            "no_header": scanned["plans_no_header"] if plans_known else None,
        },
        "orphan_spec_names": orphans,
        "strays": scanned["strays"],
        "strays_complete": scanned["strays_complete"],
        "unreadable_files": scanned["unreadable"],
    }
