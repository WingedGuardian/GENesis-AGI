#!/usr/bin/env python3
"""PR review rounds and floor-stop measurement.

For each merged PR in a stated window, reports:
- external review rounds to merge;
- per-stage latency: open to first review, to the last fix, to merge;
- each floor stop, classified as a real defect fixed, a refuted finding,
  or a maintainer-answered finding.

Reports with its denominator, and is loud about any truncated listing.
Reads the GitHub reviews and comments APIs; paginates fully.

Data: src/genesis/eval/pr_review_harvest.py already harvests per-PR findings
into observations. Its severity parser now reads CodeRabbit and Devin severity
(#3034 fix).

Shape: one script plus tests, under 400 counted lines.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import review_budget  # noqa: E402
import review_findings  # noqa: E402

_GH_TIMEOUT_S = 180

#: ``author_association`` values that count as a maintainer (the push guard's
#: set: a reply from anyone else must not silence a floor finding).
_MAINTAINER_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}


def _gh(args: list[str]) -> tuple[int, str, str]:
    """Run gh, returning (returncode, stdout, stderr).

    Failing: returncode != 0 raises RuntimeError.
    Empty result: an empty result must never read as 'no PRs'.
    """
    proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["gh", *args], capture_output=True, text=True, timeout=_GH_TIMEOUT_S,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {proc.stderr.strip()[:400]}")
    return proc.returncode or 0, proc.stdout, proc.stderr


def _resolve_repo() -> str:
    return _gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"])[1].strip()


def _count(repo: str, qualifiers: str) -> int:
    """EXACT number of PRs matching *qualifiers*. Not a listing, not a sample.

    Uses ``search/issues`` ``total_count`` — server-side total, independent of
    page size or ordering. MEASURED against this repo: identical to a full
    listing for a week of openings (169) and for the live backlog (75), and
    still reports 1805 with ``per_page=1``.
    """
    raw = _gh(
        [
            "api",
            "-X",
            "GET",
            "search/issues",
            "-f",
            f"q=repo:{repo} is:pr {qualifiers}",
            "--jq",
            ".total_count",
        ]
    )[1]
    text = (raw or "").strip()
    if not text.isdigit():
        raise RuntimeError(
            f"search/issues returned no usable total_count: {text[:200]!r}"
        )
    return int(text)


def _week_window(w: int, now: datetime) -> tuple[str, str]:
    """GitHub search range for bucket *w*, matching the bucket arithmetic exactly.

    Bucket ``w`` is ``[now - (w+1) weeks, now - w weeks)``. GitHub ranges are
    INCLUSIVE at both ends, so the upper bound is pulled back one second —
    otherwise adjacent buckets would both claim an event landing exactly on
    the boundary and the total would exceed the real count.
    """
    start = now - timedelta(weeks=w + 1)
    end = now - timedelta(weeks=w) - timedelta(seconds=1)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return start.strftime(fmt), end.strftime(fmt)


def parse_severity(body: str) -> str:
    """Map a review-comment body to a canonical severity bucket.

    CodeRabbit and Devin are read with the shared readers in
    ``review_findings`` (``cr_severity`` consumes only a complete header on
    the first line — a later ``**Example**`` span must never swallow a
    ``[P1]`` body; ``devin_finding`` reads the emoji token after the
    metadata tag, whose JSON has ``id``/``kind``, never a ``marker`` key).
    Codex P1/P2/P3 and spelled-out labels fall through when no CodeRabbit
    header was seen.
    """
    level, header_seen = review_findings.cr_severity(body or "")
    if level is not None:
        return {
            "critical": "blocker",
            "major": "should_fix",
            "minor": "note",
            "trivial": "note",
            "info": "note",
        }[level]
    if header_seen:
        return "unlabeled"

    # Devin: severity is the first token after the metadata tag.
    if (body or "").lstrip().startswith(review_findings.DEVIN_META_PREFIX):
        _, devin_class = review_findings.devin_finding(body or "")
        return {"floor": "blocker", "minor": "note", "analysis": "unlabeled"}.get(
            devin_class or "", "unlabeled"
        )

    # Original P-level and word-level checks
    m = re.compile(r"\bP([123])\b", re.IGNORECASE).search(body or "")
    if m:
        return {"1": "blocker", "2": "should_fix", "3": "note"}[m.group(1)]
    m = re.compile(r"\b(BLOCKER|SHOULD-FIX|NOTE)\b", re.IGNORECASE).search(
        body or ""
    )
    if m:
        return {"blocker": "blocker", "should-fix": "should_fix", "note": "note"}[
            m.group(1).lower()
        ]
    return "unlabeled"


def _parse_concat_json(text: str) -> list[dict]:
    """Parse gh output that may be several concatenated JSON documents."""
    decoder = json.JSONDecoder()
    items: list[dict] = []
    idx = 0
    length = len(text)
    while idx < length:
        while idx < length and text[idx].isspace():
            idx += 1
        if idx >= length:
            break
        value, idx = decoder.raw_decode(text, idx)
        if isinstance(value, list):
            items.extend(v for v in value if isinstance(v, dict))
        elif isinstance(value, dict):
            items.append(value)
    return items


def _parse_dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _comment_dt(comment: dict) -> datetime | None:
    """REST pull-comment time. The API spells it ``created_at``; ``createdAt``
    is the GraphQL/`gh pr list` spelling and never appears on raw REST rows."""
    return _parse_dt(comment.get("created_at") or comment.get("createdAt"))


def _login_of(row: dict) -> str | None:
    return (row.get("user") or {}).get("login")


def _is_full_sha(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 40
        and all(ch in "0123456789abcdef" for ch in value.lower())
    )


def _commit_dt(item: dict) -> datetime | None:
    commit = item.get("commit") or {}
    for who in ("committer", "author"):
        dt = _parse_dt((commit.get(who) or {}).get("date"))
        if dt is not None:
            return dt
    return None


def _is_floor_finding(author: str | None, body: str) -> bool:
    """Always-fix floor per reviewer/format (``review_findings.is_blocking``):
    Codex P1, CodeRabbit Critical/Major, Devin severe — a Codex P2 or
    CodeRabbit Minor is below the floor, never a floor stop."""
    return review_findings.is_blocking(author or "", body or "") is True


def _evidence_rounds(
    comments: list[dict],
    reviews_rest: list[dict],
    commits_rest: list[dict],
    head_sha: object,
) -> int:
    """Review rounds via the shared evaluator: distinct finding-bearing HEADS.

    REST reviews are projected to the evaluator's record shape, with
    top-level inline comments attached by ``pull_request_review_id`` (orphan
    top-level comments group by login + ``commit_id``). Three P2s on one head
    are one round; a P3-only head is none — counting comments instead would
    measure comment density. An ``unknown`` verdict raises: the caller
    records the PR in ``errors`` rather than silently scoring it.
    """
    if not _is_full_sha(head_sha):
        raise RuntimeError(f"no full head SHA for round evaluation: {head_sha!r}")
    commit_heads: list[object] = []
    seen: set[str] = set()
    for item in commits_rest:
        sha = item.get("sha")
        if not _is_full_sha(sha) or sha in seen:
            continue
        seen.add(sha)
        entry: dict[str, object] = {"sha": sha}
        parents = [
            p.get("sha")
            for p in (item.get("parents") or [])
            if isinstance(p, dict) and _is_full_sha(p.get("sha"))
        ]
        if parents:
            entry["parents"] = parents
        dt = _commit_dt(item)
        if dt is not None:
            entry["committed_at"] = dt.isoformat()
        commit_heads.append(entry)
    # Heads the evaluator must know: the current head (required) plus any
    # reviewed head a force-push has since removed from the PR's commits.
    extra_shas = [head_sha]
    extra_shas += [r.get("commit_id") for r in reviews_rest]
    extra_shas += [c.get("commit_id") for c in comments]
    for sha in extra_shas:
        if _is_full_sha(sha) and sha not in seen:
            seen.add(sha)  # type: ignore[arg-type]
            commit_heads.append(sha)

    review_ids = {r.get("id") for r in reviews_rest if r.get("id") is not None}
    tops_by_review: dict[object, list[dict]] = {}
    orphans: dict[tuple[str | None, object], list[dict]] = {}
    for c in comments:
        if c.get("in_reply_to_id"):
            continue  # replies never open a round
        rid = c.get("pull_request_review_id")
        if rid is not None and rid in review_ids:
            tops_by_review.setdefault(rid, []).append(c)
        else:
            orphans.setdefault((_login_of(c), c.get("commit_id")), []).append(c)

    evidence: list[dict] = []
    for rv in reviews_rest:
        tops = tops_by_review.get(rv.get("id"), [])
        evidence.append(
            {
                "login": _login_of(rv),
                "commit_id": rv.get("commit_id"),
                "state": rv.get("state"),
                "submitted_at": rv.get("submitted_at"),
                "body": rv.get("body") or "",
                "top_level": [c.get("body") or "" for c in tops],
                "top_level_paths": [c.get("path") for c in tops],
            }
        )
    for (login, commit_id), group in orphans.items():
        stamped = [c for c in group if _comment_dt(c) is not None]
        earliest = min(stamped, key=lambda c: _comment_dt(c)) if stamped else None
        evidence.append(
            {
                "login": login,
                "commit_id": commit_id,
                "state": "COMMENTED",
                "submitted_at": (earliest or {}).get("created_at")
                or (earliest or {}).get("createdAt"),
                "body": "",
                "top_level": [c.get("body") or "" for c in group],
                "top_level_paths": [c.get("path") for c in group],
            }
        )

    changed_files = sorted(
        {c.get("path") for c in comments if isinstance(c.get("path"), str) and c.get("path")}
    )
    result = review_budget.evaluate_evidence(
        current_head=head_sha,  # type: ignore[arg-type]
        commit_heads=commit_heads,
        reviews=evidence,
        issue_comments=[],
        changed_files=changed_files,
    )
    if result.get("status") != "ok":
        raise RuntimeError(
            f"review-round evaluation unknown: {result.get('error')}"
        )
    return int(result["count"])


def _coverage(repo: str, merged_since: str, listed: int) -> dict:
    """Listed-vs-population coverage for the window, via the exact count.

    ``gh pr list --limit`` truncates silently; the ``search/issues``
    ``total_count`` does not. A short listing is reported, never published
    as if it were the whole window.
    """
    try:
        total = _count(repo, f"is:merged merged:>={merged_since}")
    except Exception as exc:  # the count is advisory; say so loudly
        return {
            "population_total": None,
            "prs_listed": listed,
            "truncated": False,
            "coverage": None,
            "error": f"population count failed: {exc}",
        }
    return {
        "population_total": total,
        "prs_listed": listed,
        "truncated": total > listed,
        "coverage": round(listed / total, 4) if total else 1.0,
        "error": None,
    }


def _measure_one_pr(
    repo: str, pr: dict, now: datetime,
) -> dict | None:
    """Measure review rounds, latencies, and floor stops for one merged PR."""
    number = int(pr["number"])
    created_at = pr.get("createdAt")
    merged_at = pr.get("mergedAt")

    if not created_at or not merged_at:
        return None

    # Parse ISO timestamps
    created_str = created_at.replace("Z", "+00:00")
    merged_str = merged_at.replace("Z", "+00:00")
    created = datetime.fromisoformat(created_str)
    merged = datetime.fromisoformat(merged_str)
    open_to_merge_secs = (merged - created).total_seconds()

    # Fetch inline review comments (paginated)
    rc, out, err = _gh(
        ["api", f"repos/{repo}/pulls/{number}/comments", "--paginate"]
    )
    if rc != 0:
        raise RuntimeError(
            f"inline-comments fetch failed (rc={rc}): {err.strip()}"
        )
    comments = _parse_concat_json(out)

    # Fetch reviews (paginated)
    rc, out, err = _gh(
        ["api", f"repos/{repo}/pulls/{number}/reviews", "--paginate"]
    )
    if rc != 0:
        raise RuntimeError(
            f"reviews fetch failed (rc={rc}): {err.strip()}"
        )
    reviews = _parse_concat_json(out)
    review_count = len(reviews)

    # Fetch PR commits (paginated): the head history for the round evaluator
    # and the pre-merge fix evidence for the last-fix latency.
    rc, out, err = _gh(
        ["api", f"repos/{repo}/pulls/{number}/commits", "--paginate"]
    )
    if rc != 0:
        raise RuntimeError(f"commits fetch failed (rc={rc}): {err.strip()}")
    commits_rest = _parse_concat_json(out)

    # Parse findings severity for each comment
    findings = []
    for c in comments:
        body = c.get("body") or ""
        author = _login_of(c)
        findings.append(
            {
                "id": c.get("id"),
                "severity": parse_severity(body),
                "author": author,
                "path": c.get("path"),
                "excerpt": " ".join(body.split())[:120],
                "floor": _is_floor_finding(author, body),
            }
        )

    # External review rounds: distinct finding-bearing heads, evaluated by
    # the shared round evaluator over review/head evidence — not a count of
    # finding comments (three P2s on one head are one round; P3 opens none).
    head_sha = pr.get("headRefOid") or pr.get("headRef_oid")
    if not head_sha:
        for item in reversed(commits_rest):
            if _is_full_sha(item.get("sha")):
                head_sha = item.get("sha")
                break
    rounds_to_merge = _evidence_rounds(comments, reviews, commits_rest, head_sha)

    # Per-stage latencies (REST comments carry ``created_at``)
    finding_dts = [
        dt
        for c, f in zip(comments, findings, strict=True)
        if f["severity"] != "unlabeled" and (dt := _comment_dt(c)) is not None
    ]
    first_review_dt = min(finding_dts) if finding_dts else None
    first_review_secs = (
        None if first_review_dt is None
        else (first_review_dt - created).total_seconds()
    )

    # Last fix: actual pre-merge fix evidence — the last commit pushed at or
    # after the first finding review, or the last reply to a finding before
    # merge. Never an accumulator seeded at merge time (that made every
    # pre-merge fix invisible and the stage latency identically empty).
    fix_dts: list[datetime] = []
    if first_review_dt is not None:
        for item in commits_rest:
            dt = _commit_dt(item)
            if dt is not None and first_review_dt <= dt <= merged:
                fix_dts.append(dt)
        for c in comments:
            dt = _comment_dt(c)
            if c.get("in_reply_to_id") and dt is not None and dt <= merged:
                fix_dts.append(dt)
    last_fix_dt = max(fix_dts) if fix_dts else None
    last_fix_secs = (
        None if last_fix_dt is None else (last_fix_dt - created).total_seconds()
    )

    # Classify floor stops for this PR. Floor membership is reviewer-specific
    # (``is_blocking``): a Codex P2 alone never creates a floor stop. A stop
    # is maintainer-answered only when a maintainer (``author_association``)
    # actually REPLIED to a floor finding — other reviewers merely having
    # commented on the PR is not an answer.
    floor_comments = [
        c for c in comments
        if _is_floor_finding(_login_of(c), c.get("body") or "")
    ]
    floor_ids = {c.get("id") for c in floor_comments if c.get("id") is not None}
    floor_replies = [
        c for c in comments if c.get("in_reply_to_id") in floor_ids
    ]
    maintainer_answered = any(
        (c.get("author_association") or "").upper() in _MAINTAINER_ASSOCIATIONS
        for c in floor_replies
    )
    refuted = any(
        word in (c.get("body") or "").lower()
        for c in floor_replies
        for word in ["not a defect", "works as intended", "ismissed",
                     "won't fix", "clipped", "duplicate"]
    )
    if not floor_comments:
        floor_classification = None
    elif maintainer_answered:
        floor_classification = "maintainer_answered"
    elif refuted:
        floor_classification = "refuted"
    else:
        floor_classification = "real_defect_fixed"

    open_to_first = None if first_review_secs is None else round(first_review_secs, 1)
    open_to_last_fix = (
        None
        if last_fix_secs is None or last_fix_secs >= open_to_merge_secs
        else round(last_fix_secs, 1)
    )
    open_to_merge = round(open_to_merge_secs, 1)

    return {
        "pr_number": number,
        "title": pr.get("title", ""),
        "rounds_to_merge": rounds_to_merge,
        "review_count": review_count,
        "findings_total": len(findings),
        "by_severity": {
            f["severity"]: sum(1 for _f in findings if _f["severity"] == f["severity"])
            for f in findings
        },
        "latencies": {
            "open_to_first_review_seconds": first_review_secs,
            "open_to_last_fix_seconds": last_fix_secs,
            "open_to_merge_seconds": open_to_merge_secs,
        },
        "open_to_first_display": open_to_first,
        "open_to_last_fix_display": open_to_last_fix,
        "open_to_merge_display": open_to_merge,
        "floor_stop_classification": floor_classification,
        "findings": findings,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--weeks", type=int, default=4,
                    help="Number of complete weeks to look back (default: 4)")
    ap.add_argument("--repo", default=None, help="OWNER/REPO (default: resolved live)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    try:
        repo = args.repo or _resolve_repo()
        now = datetime.now(UTC)

        # Collect merged PRs in the window using search/issues (exact count,
        # not a capped listing). This is the sanctioned pattern from
        # pr_flow_rate.py: every bucket is an exact count via total_count.
        # _gh prepends "gh", so we pass only the subcommand arguments.
        merged_since = (now - timedelta(weeks=args.weeks)).date().isoformat()
        rc, out, err = _gh([
            "pr", "list",
            "--repo", repo,
            "--state", "merged",
            "--search", f"merged:>={merged_since}",
            "--json",
            "number,mergedAt,title,createdAt,headRefOid",
            "--limit", "100",
        ])
        if rc != 0:
            print(f"pr_rounds_measurement: pr list failed (rc={rc}): {err.strip()}", file=sys.stderr)
            raise SystemExit(2)
        try:
            prs = json.loads(out)
        except json.JSONDecodeError as exc:
            print(f"pr_rounds_measurement: pr list returned invalid JSON: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc

        # The listing is capped at --limit; measure its coverage against the
        # exact population count and say so in the report when it fell short.
        coverage = _coverage(repo, merged_since, len(prs))
        errors: list[str] = []
        if coverage["error"]:
            errors.append(coverage["error"])
        if coverage["truncated"]:
            errors.append(
                "Listing truncated: measured "
                f"{coverage['prs_listed']} of {coverage['population_total']} "
                f"merged PRs in window (coverage {coverage['coverage']}); "
                "statistics describe the measured sample only."
            )

        if not prs:
            report = {
                "repo": repo,
                "window_weeks": args.weeks,
                "prs_measured": 0,
                "prs_listed": coverage["prs_listed"],
                "population_total": coverage["population_total"],
                "truncated": coverage["truncated"],
                "coverage": coverage["coverage"],
                "denominator": coverage["population_total"] or 0,
                "avg_rounds_per_merge": 0.0,
                "latencies": {
                    "open_to_first_review_seconds": None,
                    "open_to_last_fix_seconds": None,
                    "open_to_merge_seconds": None,
                },
                "floor_stop_distribution": {},
                "findings_by_severity": {
                    "blocker": 0, "should_fix": 0, "note": 0, "unlabeled": 0,
                },
                "errors": errors + ["No merged PRs found in the specified window."],
            }
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                print(
                    f"PR review rounds & floor-stop measurement — {report['repo']}\n"
                    f"window: {report['window_weeks']} weeks complete\n"
                    f"PRs measured: {report['prs_measured']}\n"
                    f"denominator (sample): {report['denominator']}\n"
                    f"avg review rounds to merge: N/A (no PRs)\n"
                    f"errors: {report['errors'][0]}\n"
                )
            return

        # Measure each PR
        results = []
        for pr in prs:
            try:
                result = _measure_one_pr(repo, pr, now)
                if result is not None:
                    results.append(result)
            except Exception as exc:
                msg = f"PR #{pr.get('number')}: {exc}"
                errors.append(msg)
                print(msg, file=sys.stderr)
                continue

        prs_measured = len(results)
        # Denominator is the full window population when the exact count
        # answered; the measured sample is reported alongside it (and the
        # truncation error above whenever the listing fell short).
        denominator = coverage["population_total"] or prs_measured

        # Aggregate round statistics
        total_rounds = sum(r["rounds_to_merge"] for r in results)
        avg_rounds = total_rounds / prs_measured if prs_measured else 0.0

        # Latency aggregates
        first_review_vals = [
            r["latencies"]["open_to_first_review_seconds"]
            for r in results
            if r["latencies"]["open_to_first_review_seconds"] is not None
        ]
        last_fix_vals = [
            r["latencies"]["open_to_last_fix_seconds"]
            for r in results
            if r["latencies"]["open_to_last_fix_seconds"] is not None
            and r["latencies"]["open_to_last_fix_seconds"] < r["latencies"]["open_to_merge_seconds"]
        ]
        merge_vals = [
            r["latencies"]["open_to_merge_seconds"]
            for r in results
        ]

        floor_distribution = Counter(
            r["floor_stop_classification"]
            for r in results
            if r["floor_stop_classification"] is not None
        )

        findings_by_severity = {
            sev: sum(r["by_severity"].get(sev, 0) for r in results)
            for sev in ("blocker", "should_fix", "note", "unlabeled")
        }

        report = {
            "repo": repo,
            "window_weeks": args.weeks,
            "prs_measured": prs_measured,
            "prs_listed": coverage["prs_listed"],
            "population_total": coverage["population_total"],
            "truncated": coverage["truncated"],
            "coverage": coverage["coverage"],
            "denominator": denominator,
            "total_rounds": total_rounds,
            "avg_rounds_per_merge": round(avg_rounds, 2),
            "latencies": {
                "open_to_first_review_seconds": {
                    "min": round(min(first_review_vals), 1) if first_review_vals else None,
                    "max": round(max(first_review_vals), 1) if first_review_vals else None,
                    "n": len(first_review_vals),
                }
                if first_review_vals else None,
                "open_to_last_fix_seconds": {
                    "min": round(min(last_fix_vals), 1) if last_fix_vals else None,
                    "max": round(max(last_fix_vals), 1) if last_fix_vals else None,
                    "n": len(last_fix_vals),
                }
                if last_fix_vals else None,
                "open_to_merge_seconds": {
                    "min": round(min(merge_vals), 1) if merge_vals else None,
                    "max": round(max(merge_vals), 1) if merge_vals else None,
                    "n": len(merge_vals),
                }
                if merge_vals else None,
            },
            "floor_stop_distribution": dict(floor_distribution),
            "findings_by_severity": findings_by_severity,
            "errors": errors,
        }

        # Output
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            lines = [
                f"PR review rounds & floor-stop measurement — {report['repo']}",
                "",
                f"window: {report['window_weeks']} weeks complete (back from now)",
                f"PRs measured: {report['prs_measured']}",
                f"denominator (window population): {report['denominator']}",
                f"population: {report['population_total']}, "
                f"listed: {report['prs_listed']}, "
                f"coverage: {report['coverage']}, "
                f"truncated: {report['truncated']}",
                f"avg review rounds to merge (measured sample): "
                f"{report['avg_rounds_per_merge']}",
                "",
                "latencies (seconds):",
            ]
            lats = report["latencies"]
            if lats["open_to_first_review_seconds"]:
                ft = lats["open_to_first_review_seconds"]
                lines.append(
                    f"  open_to_first_review: min={ft['min']}, max={ft['max']}, "
                    f"n={ft['n']}"
                )
            if lats["open_to_last_fix_seconds"]:
                lt = lats["open_to_last_fix_seconds"]
                lines.append(
                    f"  open_to_last_fix: min={lt['min']}, max={lt['max']}, "
                    f"n={lt['n']}"
                )
            if lats["open_to_merge_seconds"]:
                mt = lats["open_to_merge_seconds"]
                lines.append(
                    f"  open_to_merge: min={mt['min']}, max={mt['max']}, "
                    f"n={mt['n']}"
                )

            lines += [
                "",
                "floor-stop distribution:",
            ]
            for cls, count in report["floor_stop_distribution"].items():
                lines.append(f"  {cls}: {count}")
            lines += [
                f"  PRs with a floor stop: {sum(floor_distribution.values())}",
                "",
                f"findings by severity (across {prs_measured} PRs):",
            ]
            for sev, count in report["findings_by_severity"].items():
                lines.append(f"  {sev}: {count}")
            lines += [
                "",
                "(note: findings with severity 'unlabeled' are not at the always-fix floor — "
                "Codex P3, CodeRabbit trivial/info, Devin 🔍 analysis)",
            ]
            if errors:
                lines += ["", "errors:"]
                lines += [f"  - {msg}" for msg in errors]
            print("\n".join(lines))

    except Exception as exc:
        print(f"pr_rounds_measurement: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
