#!/usr/bin/env python3
"""Measure stage artifacts on merged PRs, with no enforcement (issue #4735).

Question: how often do merged PRs already carry each dev-process stage
artifact without a gate forcing it? The artifacts are a spec or plan
reference, a failing-then-passing (assert-changed) test, a recorded red
cause, an independent review, and a verification line. This is the
baseline measurement the stage-machine design asked for before anyone
chooses between hooks for interactive sessions and routing builds
through the orchestrator. It reads merged PRs only; it writes nothing
to GitHub and enforces nothing.

Window: the ``--limit`` most recently merged PRs into ``--base``
(default 200 into ``main``), fetched with ``gh pr list``. Every count
is reported with its denominator. Most artifacts use all fetched PRs
as the denominator; the failing-then-passing test also reports over
code-changing PRs only, because a docs-only PR has no test that could
go red before a fix.

Detectors are explicit text/structure rules over the PR title, body,
author comments, reviews, and changed-file paths, so the measurement
can be repeated and argued with. They count recorded evidence in the
PR, not a re-run of the test suite on the base commit:

- ``spec_or_plan_reference``: an issue/PR reference (``Fixes #N``,
  ``(#N)``, ...), a ``Premise checks`` or spec/plan heading, or a
  spec/plan/design document path or link.
- ``failing_then_passing_test``: an explicit assert-changed /
  red-green / failing-then-passing phrase, or both a fail-before
  phrase and a pass-after phrase in author-authored text.
- ``red_cause``: a strict ``red_cause``/``red cause`` label, or a
  ``cause:`` label tied to a failure. A broader ``root cause`` count
  is reported as evidence only, never as the primary count.
- ``independent_review``: at least one non-dismissed review by a
  login other than the PR author (case-insensitive). Human and bot
  reviewers are sub-counted; the author reviewing their own PR and
  dismissed reviews never count.
- ``verification_line``: a testing/verification heading whose section
  records a result, or an explicit result line (``N passed``,
  ``pytest ... passed``, ``verification:``).

Run: ``python3 scripts/pr_stage_artifacts.py [--limit N] [--base B]
[--repo OWNER/REPO] [--out report.json]``. Prints a markdown table;
``--out`` also writes the full JSON report with per-PR rows.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess

ARTIFACTS = (
    "spec_or_plan_reference",
    "failing_then_passing_test",
    "red_cause",
    "independent_review",
    "verification_line",
)
_BOT_LOGINS = {"coderabbitai", "chatgpt-codex-connector", "devin-ai-integration"}
_REVIEW_STATES = {"COMMENTED", "APPROVED", "CHANGES_REQUESTED"}
_CODE_EXTS = {".py", ".sh", ".js", ".ts", ".tsx", ".rb", ".go", ".rs", ".java", ".c", ".cc", ".cpp", ".h"}
_DOC_PREFIXES = ("docs/", "changelog.d/")
_FLAGS = re.IGNORECASE

_PATTERNS: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    "spec_or_plan_reference": [
        ("issue_ref", re.compile(r"\b(?:closes|fixes|resolves|refs?|part of|issue|pr)\s+#\d+|\(\#\d+\)", _FLAGS)),
        ("premise_checks", re.compile(r"^#{1,6}\s+premise checks\b", _FLAGS | re.MULTILINE)),
        ("spec_plan_heading", re.compile(r"^#{1,6}\s+.*\b(?:spec|plan|prd|design)\b", _FLAGS | re.MULTILINE)),
        ("spec_plan_doc", re.compile(r"(?:docs|\.claude/docs)/[^\s)\]]*\b(?:spec|plan|prd|design)[^\s)\]]*\.md", _FLAGS)),
    ],
    "failing_then_passing_test": [
        ("explicit", re.compile(r"assert[- ]changed|red[- ]green|failing[- ]then[- ]passing", _FLAGS)),
        ("fail_before", re.compile(
            r"\bfail(?:s|ed|ing)?\b[^.\n]{0,80}\b(?:before|pre[- ]fix|on (?:unchanged )?(?:main|base))\b"
            r"|\b(?:before|pre[- ]fix)\b[^.\n]{0,80}\bfail"
            r"|\bon (?:unchanged )?(?:main|base)\b[^.\n]{0,80}\bfail"
            r"|\b\d+\s+fail\w*\b[^\n]{0,120}\b\d+\s+passed\b", _FLAGS)),
        ("pass_after", re.compile(
            r"\bpass(?:es|ed)?\b[^.\n]{0,80}\b(?:after|post[- ]fix|with the fix)\b"
            r"|\bafter (?:the )?(?:fix|change)\b[^.\n]{0,80}\bpass"
            r"|\b\d+\s+fail\w*\b[^\n]{0,120}\b\d+\s+passed\b", _FLAGS)),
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
_RESULT_WORD = re.compile(r"\b(?:passed|failed|ok|success|✓|✗|clean)\b", _FLAGS)


def _author_text(pr: dict) -> str:
    """Title, body, and comments by the PR author (the recorded evidence)."""
    author = ((pr.get("author") or {}).get("login") or "").lower()
    parts = [pr.get("title") or "", pr.get("body") or ""]
    for comment in pr.get("comments") or []:
        login = ((comment.get("author") or {}).get("login") or "").lower()
        if login and login == author:
            parts.append(comment.get("body") or "")
    return "\n".join(parts)


def _is_bot(login: str) -> bool:
    low = login.lower()
    return low in _BOT_LOGINS or low.endswith("[bot]") or low.endswith("bot")


def _is_test_path(path: str) -> bool:
    low = path.lower()
    base = low.rsplit("/", 1)[-1]
    return (
        low.startswith("tests/") or "/tests/" in low or "test_" in base
        or base.startswith("test_") or "_test." in base or ".test." in low
    )


def _is_code_path(path: str) -> bool:
    low = path.lower()
    if low.startswith(_DOC_PREFIXES) or _is_test_path(path):
        return False
    return low.split(".")[-1] in {e[1:] for e in _CODE_EXTS} or low.startswith(("src/", "scripts/"))


def _independent_reviews(pr: dict) -> tuple[bool, bool, bool]:
    """(any, human, bot): a non-dismissed review by someone but the author."""
    author = ((pr.get("author") or {}).get("login") or "").lower()
    human = bot = False
    for review in pr.get("reviews") or []:
        login = (review.get("author") or {}).get("login") or ""
        if not login or login.lower() == author:
            continue
        if (review.get("state") or "").upper() not in _REVIEW_STATES:
            continue
        if _is_bot(login):
            bot = True
        else:
            human = True
    return (human or bot, human, bot)


def _mask(patterns: list[tuple[str, re.Pattern[str]]], text: str) -> dict[str, bool]:
    return {name: bool(pat.search(text)) for name, pat in patterns}


def detect(pr: dict) -> dict:
    """One PR's artifact flags, evidence sub-flags, and eligibility."""
    text = _author_text(pr)
    evidence: dict[str, bool] = {}
    for artifact, pats in _PATTERNS.items():
        evidence[artifact] = _mask(pats, text)
    heading_ok = False
    for match in _TEST_HEADING.finditer(text):
        if _RESULT_WORD.search(text[match.end():match.end() + 2000]):
            heading_ok = True
            break
    evidence["verification_line"]["testing_heading"] = heading_ok
    files = [f.get("path") or "" for f in pr.get("files") or []]
    has_test_change = any(_is_test_path(p) for p in files)
    code_changing = any(_is_code_path(p) for p in files)
    any_rev, human_rev, bot_rev = _independent_reviews(pr)
    ftp = evidence["failing_then_passing_test"]
    artifacts = {
        "spec_or_plan_reference": any(evidence["spec_or_plan_reference"].values()),
        "failing_then_passing_test": bool(ftp["explicit"] or (ftp["fail_before"] and ftp["pass_after"])),
        "red_cause": bool(evidence["red_cause"]["explicit"] or evidence["red_cause"]["cause_label"]),
        "independent_review": any_rev,
        "verification_line": bool(evidence["verification_line"]["result_line"] or heading_ok),
    }
    evidence["independent_review"] = {"any": any_rev, "human": human_rev, "bot": bot_rev}
    evidence["failing_then_passing_test"]["has_test_change"] = has_test_change
    return {
        "number": pr.get("number"),
        "merged_at": pr.get("mergedAt"),
        "artifacts": artifacts,
        "evidence": evidence,
        "eligible": {"code_changing": code_changing, "has_test_change": has_test_change},
    }


def summarize(rows: list[dict], *, repo: str, base: str, limit: int) -> dict:
    """Counts with denominators, evidence sub-counts, and the window."""
    total = len(rows)
    merged = sorted(r["merged_at"] for r in rows if r.get("merged_at"))
    code_eligible = sum(1 for r in rows if r["eligible"]["code_changing"])
    artifacts: dict[str, dict] = {}
    for name in ARTIFACTS:
        count = sum(1 for r in rows if r["artifacts"][name])
        entry = {
            "count": count,
            "denominator": total,
            "rate": round(count / total, 4) if total else None,
        }
        if name == "failing_then_passing_test":
            code_count = sum(1 for r in rows if r["artifacts"][name] and r["eligible"]["code_changing"])
            entry["code_changing"] = {
                "count": code_count,
                "denominator": code_eligible,
                "rate": round(code_count / code_eligible, 4) if code_eligible else None,
            }
        entry["evidence"] = {
            key: sum(1 for r in rows if r["evidence"].get(name, {}).get(key))
            for key in (rows[0]["evidence"].get(name, {}) if rows else {})
        }
        artifacts[name] = entry
    return {
        "repo": repo, "base": base, "limit": limit,
        "window": {
            "prs_fetched": total,
            "merged_from": merged[0] if merged else None,
            "merged_to": merged[-1] if merged else None,
            "pr_numbers": sorted(r["number"] for r in rows if isinstance(r.get("number"), int)),
        },
        "artifacts": artifacts,
        "rows": rows,
    }


def _sh(*args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k != "GH_REPO"}
    # A heavy merged-PR listing intermittently trips gh's GraphQL node
    # limit and succeeds on an identical retry; the caller is read-only.
    run = None
    for _ in range(3):
        run = subprocess.run(args, capture_output=True, text=True, env=env)
        if run.returncode == 0:
            return run.stdout
    raise subprocess.CalledProcessError(run.returncode, list(args), stderr=run.stderr)


def fetch_prs(repo: str, base: str, limit: int) -> list[dict]:
    """Merged PRs into ``base``; gh hits its GraphQL node limit on one heavy
    200-PR query, so fetch in 50-PR chunks walking back by creation date."""
    fields = "number,title,body,author,comments,reviews,files,mergedAt,createdAt"
    out: list[dict] = []
    seen: set[int] = set()
    cursor = None
    while len(out) < limit:
        batch_n = min(50, limit - len(out))
        args = ["gh", "pr", "list", "-R", repo, "--state", "merged", "--base", base,
                "--limit", str(batch_n), "--json", fields]
        if cursor:
            args += ["--search", f"created:<{cursor}"]
        batch = json.loads(_sh(*args))
        if not batch:
            break
        for pr in batch:
            if pr.get("number") not in seen:
                seen.add(pr.get("number"))
                out.append(pr)
        cursor = min(p["createdAt"] for p in batch if p.get("createdAt"))
        if len(batch) < batch_n:
            break
    return out[:limit]


def render_markdown(report: dict) -> str:
    w = report["window"]
    lines = [
        f"Window: {w['prs_fetched']} merged PRs into {report['base']} "
        f"({report['repo']}), merged {w['merged_from']} .. {w['merged_to']}.",
        "",
        "| artifact | count | denominator | rate |",
        "|---|---:|---:|---:|",
    ]
    for name in ARTIFACTS:
        a = report["artifacts"][name]
        rate = "n/a" if a["rate"] is None else f"{a['rate']:.1%}"
        lines.append(f"| {name} | {a['count']} | {a['denominator']} | {rate} |")
    ftp = report["artifacts"]["failing_then_passing_test"].get("code_changing")
    if ftp:
        rate = "n/a" if ftp["rate"] is None else f"{ftp['rate']:.1%}"
        lines.append(
            f"| failing_then_passing_test (code-changing PRs only) | {ftp['count']} | {ftp['denominator']} | {rate} |"
        )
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
