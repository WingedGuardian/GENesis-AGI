#!/usr/bin/env python3
"""Measure dev-process stage artifacts on merged PRs (issue #4735), read-only.
Detector rules: docs/reference/pr-stage-artifacts-baseline.md."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from datetime import UTC, date, datetime, timedelta

ARTIFACTS = (
    "spec_or_plan_reference",
    "issue_reference",
    "failing_then_passing_test",
    "red_cause",
    "independent_review",
    "verification_line",
    "no_plan_reference",
)
_BOT_LOGINS = {"coderabbitai", "chatgpt-codex-connector", "devin-ai-integration"}
_REVIEW_STATES = {"COMMENTED", "APPROVED", "CHANGES_REQUESTED"}
_CODE_EXTS = {".py", ".sh", ".js", ".ts", ".tsx", ".rb", ".go", ".rs", ".java", ".c", ".cc", ".cpp", ".h"}
_DOC_EXTS = {".md", ".markdown", ".rst", ".adoc", ".txt"}
_DOC_PREFIXES = ("docs/", "changelog.d/")
_FLAGS = re.IGNORECASE
# Digit-count check: the digit before fail/pass must be non-zero.
# Using fixed positive match instead of variable-width lookbehinds.
_NC = r"[1-9]\d*"

_PATTERNS: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    "spec_or_plan_reference": [
        ("premise_checks", re.compile(r"^#{1,6}\s+premise checks\b", _FLAGS | re.MULTILINE)),
        ("spec_plan_heading", re.compile(r"^#{1,6}\s+.*\b(?:spec|plan|prd|design)\b", _FLAGS | re.MULTILINE)),
        ("spec_plan_doc", re.compile(r"(?:docs|\.claude/docs)/[^\s)\]]*\b(?:spec|plan|prd|design)[^\s)\]]*\.md", _FLAGS)),
    ],
    "issue_reference": [
        ("issue_ref", re.compile(r"\b(?:closes|fixes|resolves|refs?|part of|issue|pr)\s+#\d+|\(\#\d+\)", _FLAGS)),
    ],
    # Counted evidence needs a positive count; prose evidence needs the
    # Digit count must be non-zero; fixed-width lookbehinds only blocked 1-6 spaces.
    "failing_then_passing_test": [
        ("explicit", re.compile(r"assert[- ]changed|red[- ]green|failing[- ]then[- ]passing", _FLAGS)),
        ("fail_before", re.compile(
            r"\b[1-9]\d*\s*fail(?:s|ed|ing)?\b[^.\n]{0,80}\b(?:before|pre[- ]fix|on (?:unchanged )?(?:main|base))\b"
            r"|\b(?:before|pre[- ]fix)\b[^.\n]{0,80}[1-9]\d*\bfail"
            r"|\bon (?:unchanged )?(?:main|base)\b[^.\n]{0,80}[1-9]\d*\bfail"
            r"|\b(?:before|pre[- ]fix|base run|on (?:unchanged )?(?:main|base)|base)\b[^.\n]{0,80}\b[1-9]\d*\s+fail\w*\b"
            r"|\b[1-9]\d*\s+fail\w*\b[^.\n]{0,80}\b(?:before|pre[- ]fix|on (?:unchanged )?(?:main|base))\b", _FLAGS)),
        ("pass_after", re.compile(
            r"\b[1-9]\d*\s*pass(?:es|ed)?\b[^.\n]{0,80}\b(?:after|post[- ]fix|with the fix)\b"
            r"|\bafter (?:the )?(?:fix|change)\b[^.\n]{0,80}[1-9]\d*\bpass"
            r"|\b(?:after|post[- ]fix|with the fix|this branch|current branch)\b[^.\n]{0,120}\b[1-9]\d*\s+passed\b"
            r"|\b[1-9]\d*\s+passed\b[^.\n]{0,80}\b(?:after|post[- ]fix|with the fix)\b", _FLAGS)),
    ],
    "red_cause": [
        ("explicit", re.compile(r"\bred[_ ](?:cause|reason)\b", _FLAGS)),
        ("cause_label", re.compile(r"\bcause\s*[:=][^.\n]{0,120}\b(?:fail\w*|red|error|broke\w*|broken)\b", _FLAGS)),
        ("root_cause_broad", re.compile(r"\broot cause\b", _FLAGS)),
    ],
    "verification_line": [
        ("result_line", re.compile(
            r"\b\d+\s+(?:passed|failed)\b|\bpytest\b[^.\n]{0,120}\b(?:passed|failed)\b"
            r"|^\s*verification\s*:|^\s*verified\s*:", _FLAGS | re.MULTILINE)),
    ],
}
_TEST_HEADING = re.compile(r"^#{1,6}\s+.*\b(?:testing|verification|verified|checks?)\b.*$", _FLAGS | re.MULTILINE)
_NEXT_HEADING = re.compile(r"^#{1,6}\s+\S", _FLAGS | re.MULTILINE)
# Symbols get no word boundaries: ✓/✗ are non-word chars, so \b never matches.
_RESULT_WORD = re.compile(r"\b(?:passed|failed|ok|success|clean)\b|[✓✗✔✘]", _FLAGS)


def _author_text(pr: dict) -> str:
    author = ((pr.get("author") or {}).get("login") or "").lower()
    parts = [pr.get("title") or "", pr.get("body") or ""]
    for comment in pr.get("comments") or []:
        if (((comment.get("author") or {}).get("login") or "").lower() == author and author):
            parts.append(comment.get("body") or "")
    return "\n".join(parts)


def _is_bot(login: str) -> bool:
    low = login.lower()
    return low in _BOT_LOGINS or low.endswith("[bot]") or low.endswith("bot")


def _is_test_path(path: str) -> bool:
    low = path.lower()
    base = low.rsplit("/", 1)[-1]
    return (low.startswith("tests/") or "/tests/" in low or "test_" in base or base.startswith("test_")
            or "_test." in base or ".test." in low)


def _is_code_path(path: str) -> bool:
    low = path.lower()
    if low.startswith(_DOC_PREFIXES) or _is_test_path(path):
        return False
    base = low.rsplit("/", 1)[-1]
    ext = "." + base.rsplit(".", 1)[-1] if "." in base else ""
    # Docs under src//scripts/ (e.g. DEPLOYMENT.md) are not code changes.
    return ext not in _DOC_EXTS and (ext in _CODE_EXTS or low.startswith(("src/", "scripts/")))


def _is_reply_wrapper(review: dict) -> bool:
    # Blank COMMENTED + no top-level comment = thread reply (review_findings
    # .is_reply_wrapper). Approvals/change-requests and inline-only reviews
    # (top_level present) still count; records with neither body nor top_level
    # keys (legacy direct callers) are not wrappers -- fetch_prs attaches
    # top_level, so blank records from gh are.
    if (review.get("state") or "").upper() in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
        return False
    if "top_level" in review and review.get("top_level") is None:
        return False  # explicit unknown (lookup failed): never classify as a reply
    if "top_level" in review:
        tops = review.get("top_level")
    elif isinstance(review.get("comments"), list):
        tops = [c for c in review["comments"] if not (c.get("replyTo") or c.get("inReplyTo"))]
    elif "body" in review:
        tops = None
    else:
        return False
    body = review.get("body")
    return not tops and (body is None or not str(body).strip())


def _independent_reviews(pr: dict) -> tuple[bool, bool, bool]:
    author = ((pr.get("author") or {}).get("login") or "").lower()
    human = bot = False
    for review in pr.get("reviews") or []:
        login = (review.get("author") or {}).get("login") or ""
        if not login or login.lower() == author:
            continue
        if (review.get("state") or "").upper() not in _REVIEW_STATES or _is_reply_wrapper(review):
            continue
        if _is_bot(login):
            bot = True
        else:
            human = True
    return (human or bot, human, bot)


def _mask(patterns: list[tuple[str, re.Pattern[str]]], text: str) -> dict[str, bool]:
    return {name: bool(pat.search(text)) for name, pat in patterns}


def detect(pr: dict) -> dict:
    text = _author_text(pr)
    evidence = {name: _mask(pats, text) for name, pats in _PATTERNS.items()}
    heading_ok = False
    for match in _TEST_HEADING.finditer(text):
        nxt = _NEXT_HEADING.search(text, match.end())
        boundary = nxt.start() if nxt else len(text)
        if _RESULT_WORD.search(text[match.end():boundary]):
            heading_ok = True
            break
    evidence["verification_line"]["testing_heading"] = heading_ok
    files = [f.get("path") or "" for f in pr.get("files") or []]
    has_test_change = any(_is_test_path(p) for p in files)
    code_changing = any(_is_code_path(p) for p in files)
    any_rev, human_rev, bot_rev = _independent_reviews(pr)
    ftp = evidence["failing_then_passing_test"]
    spec_or_plan = any(evidence.get("spec_or_plan_reference", {}).values())
    issue_ref = any(evidence.get("issue_reference", {}).values())
    artifacts = {
        "spec_or_plan_reference": spec_or_plan,
        "issue_reference": issue_ref,
        "failing_then_passing_test": bool(ftp["explicit"] or (ftp["fail_before"] and ftp["pass_after"])),
        "red_cause": bool(evidence["red_cause"]["explicit"] or evidence["red_cause"]["cause_label"]),
        "independent_review": any_rev,
        "verification_line": bool(evidence["verification_line"]["result_line"] or heading_ok),
        "no_plan_reference": not spec_or_plan and not issue_ref,
    }
    evidence["independent_review"] = {"any": any_rev, "human": human_rev, "bot": bot_rev}
    evidence["failing_then_passing_test"]["has_test_change"] = has_test_change
    evidence["spec_or_plan_reference"] = {"spec_or_plan": spec_or_plan, "issue": issue_ref}
    return {"number": pr.get("number"), "merged_at": pr.get("mergedAt"), "artifacts": artifacts,
            "evidence": evidence, "eligible": {"code_changing": code_changing, "has_test_change": has_test_change}}


def summarize(rows: list[dict], *, repo: str, base: str, limit: int) -> dict:
    total = len(rows)
    merged = sorted(r["merged_at"] for r in rows if r.get("merged_at"))
    code_eligible = sum(1 for r in rows if r["eligible"]["code_changing"])
    artifacts: dict[str, dict] = {}
    for name in ARTIFACTS:
        count = sum(1 for r in rows if r["artifacts"][name])
        entry = {"count": count, "denominator": total, "rate": round(count / total, 4) if total else None}
        if name == "failing_then_passing_test":
            code_count = sum(1 for r in rows if r["artifacts"][name] and r["eligible"]["code_changing"])
            entry["code_changing"] = {"count": code_count, "denominator": code_eligible,
                                      "rate": round(code_count / code_eligible, 4) if code_eligible else None}
        evidence = {key: sum(1 for r in rows if r["evidence"].get(name, {}).get(key))
                      for key in (rows[0]["evidence"].get(name, {}) if rows else {})}
        if name == "spec_or_plan_reference":
            sp_count = sum(1 for r in rows if r["evidence"].get("spec_or_plan_reference", {}).get("spec_or_plan"))
            ip_count = sum(1 for r in rows if r["evidence"].get("spec_or_plan_reference", {}).get("issue"))
            evidence = {"spec_or_plan_reference": {"spec_or_plan": sp_count, "issue": ip_count}}
        if name == "no_plan_reference":
            evidence = {"no_plan_rate": entry["rate"]}
        artifacts[name] = entry
    return {"repo": repo, "base": base, "limit": limit,
            "window": {"prs_fetched": total, "merged_from": merged[0] if merged else None,
                       "merged_to": merged[-1] if merged else None,
                       "pr_numbers": sorted(r["number"] for r in rows if isinstance(r.get("number"), int))},
            "artifacts": artifacts, "rows": rows}


def _sh(*args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k != "GH_REPO"}
    run = None
    for _ in range(3):  # a heavy listing intermittently trips gh's node limit; retry
        run = subprocess.run(args, capture_output=True, text=True, env=env)
        if run.returncode == 0:
            return run.stdout
    raise subprocess.CalledProcessError(run.returncode, list(args), stderr=run.stderr)


_SEARCH_BATCH = 50
_MERGE_WINDOW_DAYS = 7
_MAX_MERGE_WINDOWS = 520  # fallback cap (~10y) when the repo creation date is unavailable


def _fetch_merged_window(repo: str, base: str, start_iso: str, end_iso: str) -> list[dict]:
    # Pagination walks created:<=cursor (inclusive) so PRs sharing the
    # boundary timestamp complete before the cursor advances past them. If a
    # full batch shares one timestamp the inclusive query repeats it (no fresh rows):
    # split the merged window in half and complete each side instead.
    fields = "number,title,body,author,createdAt,closedAt"
    out: list[dict] = []
    seen: set[int] = set()
    cursor, saturated = None, False
    while True:
        args = ["gh", "search", "prs", "--repo", repo, "--merged", "--base", base,
                "--sort", "created", "--order", "desc", "--limit", str(_SEARCH_BATCH),
                "--json", fields, f"merged:{start_iso}..{end_iso}"]
        if cursor:
            args.append(f"created:<={cursor}")
        batch = json.loads(_sh(*args))
        if not batch:
            break
        fresh = list({p.get("number"): p for p in batch if p.get("number") not in seen}.values())
        seen.update(p.get("number") for p in fresh)
        out.extend(fresh)
        created = [p["createdAt"] for p in batch if p.get("createdAt")]
        if len(batch) < _SEARCH_BATCH or not created:
            break
        if not fresh:
            saturated = True
            break
        cursor = min(created)
    if not saturated:
        return out
    start = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
    end = datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
    if (end - start).total_seconds() <= 3600:  # too narrow to split usefully
        return out
    mid = start + (end - start) / 2
    for lo, hi in ((start, mid), (mid + timedelta(seconds=1), end)):
        each = _fetch_merged_window(repo, base, lo.strftime("%Y-%m-%dT%H:%M:%SZ"), hi.strftime("%Y-%m-%dT%H:%M:%SZ"))
        fresh = list({p.get("number"): p for p in each if p.get("number") not in seen}.values())
        seen.update(p.get("number") for p in fresh)
        out.extend(fresh)
    return out


def _repo_start(repo: str) -> date | None:
    try:
        raw = json.loads(_sh("gh", "repo", "view", repo, "--json", "createdAt"))
        return date.fromisoformat(str(raw["createdAt"])[:10])
    except Exception:
        return None


def _attach_top_level(repo: str, pr: dict) -> None:
    # gh reviews carry no top-level list, so a blank COMMENTED record is
    # ambiguous (inline-only vs reply). Fetch top_level whenever such a record
    # could affect any subcount -- even beside a definite review -- and mark
    # records unknown (top_level=None) when the lookup cannot decide them.
    author = ((pr.get("author") or {}).get("login") or "").lower()
    reviews = pr.get("reviews") or []

    def login(r: dict) -> str:
        return ((r.get("author") or {}).get("login") or "").lower()

    ambiguous = [r for r in reviews if (r.get("state") or "").upper() == "COMMENTED" and not str(r.get("body") or "").strip()
                 and login(r) and login(r) != author and "top_level" not in r and not isinstance(r.get("comments"), list)]
    if not ambiguous:
        return
    owner, _, name = repo.partition("/")
    query = ("query($o:String!,$n:String!,$num:Int!){repository(owner:$o,name:$n){pullRequest(number:$num)"
             "{reviews(first:100){nodes{id comments(first:100){nodes{id replyTo{id}}}}}}}}")
    try:
        data = json.loads(_sh("gh", "api", "graphql", "-f", f"query={query}", "-f", f"o={owner}",
                              "-f", f"n={name}", "-F", f"num={pr.get('number')}"))
        nodes = data["data"]["repository"]["pullRequest"]["reviews"]["nodes"]
    except Exception:
        for r in ambiguous:
            r["top_level"] = None
        return
    tops = {node.get("id"): [c.get("id") for c in (node.get("comments") or {}).get("nodes") or []
                             if not c.get("replyTo")] for node in nodes}
    for review in reviews:
        if review.get("id") in tops:
            review["top_level"] = tops[review.get("id")]
    for r in ambiguous:
        r.setdefault("top_level", None)


def fetch_prs(repo: str, base: str, limit: int) -> list[dict]:
    if limit <= 0:
        return []
    fields = "number,title,body,author,comments,reviews,files,mergedAt,createdAt"
    collected: list[dict] = []
    seen: set[int] = set()
    earliest = _repo_start(repo)
    window_end: date = datetime.now(UTC).date()
    # A known repo age bounds the walk exactly; 520 is only the fallback when
    # the creation date is unavailable, so >10y repos are not cut short.
    windows = _MAX_MERGE_WINDOWS if earliest is None else (window_end - earliest).days // _MERGE_WINDOW_DAYS + 2
    for _ in range(windows):
        if len(collected) >= limit or (earliest is not None and window_end < earliest):
            break
        window_start = window_end - timedelta(days=_MERGE_WINDOW_DAYS - 1)
        window = _fetch_merged_window(repo, base, f"{window_start.isoformat()}T00:00:00Z",
                                      f"{window_end.isoformat()}T23:59:59Z")
        fresh = list({p.get("number"): p for p in window if p.get("number") not in seen}.values())
        seen.update(p.get("number") for p in fresh)
        collected.extend(fresh)
        window_end = window_start - timedelta(days=1)
    selected = sorted(collected, key=lambda p: p.get("closedAt") or p.get("mergedAt") or "", reverse=True)[:limit]
    out: list[dict] = []
    for pr in selected:
        detail = json.loads(_sh("gh", "pr", "view", str(pr["number"]), "-R", repo, "--json", fields))
        _attach_top_level(repo, detail)
        out.append(detail)
    return out


def render_markdown(report: dict) -> str:
    w = report["window"]
    lines = [f"Window: {w['prs_fetched']} merged PRs into {report['base']} ({report['repo']}), "
             f"merged {w['merged_from']} .. {w['merged_to']}.", "",
             "| artifact | count | denominator | rate |", "|---|---:|---:|---:|"]
    for name in ARTIFACTS:
        a = report["artifacts"][name]
        rate = "n/a" if a["rate"] is None else f"{a['rate']:.1%}"
        lines.append(f"| {name} | {a['count']} | {a['denominator']} | {rate} |")
    sp = report["artifacts"].get("spec_or_plan_reference", {})
    sp_count = sp.get("count", 0)
    sp_denom = sp.get("denominator", 0)
    sp_rate = f"{sp_count / sp_denom:.1%}" if sp_denom > 0 and sp_count is not None else "n/a"
    ip = report["artifacts"].get("issue_reference", {})
    ip_count = ip.get("count", 0)
    ip_denom = ip.get("denominator", 0)
    ip_rate = f"{ip_count / ip_denom:.1%}" if ip_denom > 0 and ip_count is not None else "n/a"
    nop = report["artifacts"].get("no_plan_reference", {})
    nop_count = nop.get("count", 0)
    nop_denom = nop.get("denominator", 0)
    nop_rate = f"{nop_count / nop_denom:.1%}" if nop_denom > 0 and nop_count is not None else "n/a"
    lines.append(f"| spec_or_plan_reference (spec/plan only) | {sp_count} | {sp_denom} | {sp_rate} |")
    lines.append(f"| issue_reference | {ip_count} | {ip_denom} | {ip_rate} |")
    lines.append(f"| no_plan_reference | {nop_count} | {nop_denom} | {nop_rate} |")
    ftp = report["artifacts"]["failing_then_passing_test"].get("code_changing")
    if ftp:
        rate = "n/a" if ftp["rate"] is None else f"{ftp['rate']:.1%}"
        lines.append(f"| failing_then_passing_test (code-changing PRs only) | {ftp['count']} | {ftp['denominator']} | {rate} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--base", default="main")
    ap.add_argument("--repo", default=None, help="default: the checkout's own repository")
    ap.add_argument("--out", default=None, help="also write the JSON report here")
    args = ap.parse_args(argv)
    repo = args.repo or _sh("gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner").strip()
    rows = [detect(pr) for pr in fetch_prs(repo, args.base, args.limit)]
    report = summarize(rows, repo=repo, base=args.base, limit=args.limit)
    print(render_markdown(report))
    if args.out:
        from pathlib import Path  # noqa: PLC0415
        Path(args.out).write_text(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
