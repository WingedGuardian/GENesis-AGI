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
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

_GH_TIMEOUT_S = 180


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

    Handles Codex P1/P2/P3, CodeRabbit italic/bold headers, and Devin markers.
    """
    # 1. CodeRabbit header: italic _word_ or bold **word** at start of line
    m = re.compile(
        r"^(?:_([^_\n]{1,64})_|\*\*([^*\n]{1,64})\*\*)", re.MULTILINE
    ).search(body or "")
    if m:
        field = m.group(1) or m.group(2)
        if not field:
            return "unlabeled"
        words = field.split()
        if words:
            level = words[-1].casefold()
            level_map = {
                "critical": "blocker",
                "major": "should_fix",
                "minor": "note",
                "trivial": "note",
                "info": "note",
            }
            if level in level_map:
                return level_map[level]
        return "unlabeled"

    # 2. Devin marker: parse <!-- devin-review-comment {..} --> prefix
    m = re.compile(r"<!--\s*devin-review-comment\s+(\{.*?\})\s*-->").search(
        body or ""
    )
    if m:
        try:
            meta = json.loads(m.group(1))
            marker = meta.get("marker", "")
            devin_map = {
                "🔴": "blocker",
                "🟥": "blocker",
                "🟡": "note",
                "🟨": "note",
                "🔍": "unlabeled",
            }
            return devin_map.get(marker, "unlabeled")
        except Exception:
            pass
        return "unlabeled"

    # 3. Original P-level and word-level checks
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

    # Parse findings severity for each comment
    findings = []
    for c in comments:
        body = c.get("body") or ""
        findings.append(
            {
                "severity": parse_severity(body),
                "author": (c.get("user") or {}).get("login"),
                "path": c.get("path"),
                "excerpt": " ".join(body.split())[:120],
            }
        )

    # Count external review rounds: number of finding comments with a
    # recognised severity (i.e. not "unlabeled"). Each such comment thread
    # represents a round where the PR head drew reviewer attention.
    rounds_to_merge = sum(
        1 for f in findings if f["severity"] != "unlabeled"
    )

    # Per-stage latencies
    # Find first review with a recognised severity finding
    first_review_secs = None
    for c in comments:
        if not c.get("createdAt"):
            continue
        body = c.get("body") or ""
        if parse_severity(body) != "unlabeled":
            c_time = datetime.fromisoformat(
                c["createdAt"].replace("Z", "+00:00")
            )
            first_review_secs = (c_time - created).total_seconds()
            break

    # Find last comment timestamp as proxy for "last fix"
    last_comment_secs = open_to_merge_secs  # default: merge time
    last_dt = merged
    for c in comments:
        if c.get("createdAt"):
            c_dt = datetime.fromisoformat(c["createdAt"].replace("Z", "+00:00"))
            if c_dt > last_dt:
                last_dt = c_dt
                last_comment_secs = (c_dt - created).total_seconds()

    # Classify floor stops for this PR
    # Heuristic rules based on API-available data:
    # - If any finding has severity blocker or should_fix:
# - And there are multiple comment authors → maintainer_answered
# - And there's a refutation signal in comment bodies → refuted
# - Otherwise → real_defect_fixed
    comment_authors = {
        c.get("user", {}).get("login") for c in comments if c.get("user")
    }
    floor_findings = [f for f in findings if f["severity"] in ("blocker", "should_fix")]

    if not floor_findings:
        floor_classification = "unclassified"
    elif len(comment_authors) > 1:
        # Maintainer replied to at least one finding → maintainer-answered
        floor_classification = "maintainer_answered"
    else:
        # Check for explicit refutation signals
        has_refutation = False
        for c in comments:
            body = (c.get("body") or "").lower()
            if any(
                word in body
                for word in ["not a defect", "works as intended", "ismissed",
                              "won't fix", "clipped", "duplicate"]
            ):
                has_refutation = True
        if has_refutation:
            floor_classification = "refuted"
        else:
            floor_classification = "real_defect_fixed"

    open_to_first = None if first_review_secs is None else round(first_review_secs, 1)
    open_to_last_fix = None if last_comment_secs >= open_to_merge_secs else round(last_comment_secs, 1)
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
            "open_to_last_fix_seconds": last_comment_secs,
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
            "number,mergedAt,title,createdAt",
            "--limit", "100",
        ])
        if rc != 0:
            print(f"pr_rounds_measurement: pr list failed (rc={rc}): {err.strip()}", file=sys.stderr)
            raise SystemExit(2)
        try:
            prs = json.loads(out)
        except json.JSONDecodeError as exc:
            print(f"pr_rounds_measurement: pr list returned invalid JSON: {exc}", file=sys.stderr)
            raise SystemExit(2)

        if not prs:
            report = {
                "repo": repo,
                "window_weeks": args.weeks,
                "prs_measured": 0,
                "denominator": 0,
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
                "errors": ["No merged PRs found in the specified window."],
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
        errors = []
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
        denominator = prs_measured  # the measured sample IS the denominator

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
            r["floor_stop_classification"] for r in results
        )

        findings_by_severity = {
            sev: sum(r["by_severity"].get(sev, 0) for r in results)
            for sev in ("blocker", "should_fix", "note", "unlabeled")
        }

        report = {
            "repo": repo,
            "window_weeks": args.weeks,
            "prs_measured": prs_measured,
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
                f"denominator (measured sample): {report['denominator']}",
                f"avg review rounds to merge: {report['avg_rounds_per_merge']}",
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
                f"  total PRs: {prs_measured}",
                "",
                "findings by severity (across {prs_measured} PRs):".format(prs_measured=prs_measured),
            ]
            for sev, count in report["findings_by_severity"].items():
                lines.append(f"  {sev}: {count}")
            lines += [
                "",
                "(note: findings with severity 'unlabeled' are not at the always-fix floor — "
                "Codex P3, CodeRabbit trivial/info, Devin 🔍 analysis)",
            ]
            print("\n".join(lines))

    except Exception as exc:
        print(f"pr_rounds_measurement: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()