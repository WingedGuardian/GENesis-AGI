#!/usr/bin/env python3
"""Fetch a complete CI job log through the jobs-logs API route (#1800).

WHY. ``gh run view --log`` silently truncates long job logs (measured at
10,616 lines on this repo's ``test`` job, ending mid-suite with no marker and
no non-zero exit), while ``gh api repos/<owner>/<repo>/actions/jobs/<id>/logs``
returned the complete 3.5 MB body for the same job — pytest summary included.
This helper makes the complete log the default path: fetch, save, and surface
the pytest summary plus FAILED/ERROR lines, which is the 95% use.

HONEST LIMIT. The jobs-logs route is strictly better than the CLI path, not
magic: scripts/ci/failure_summary.py records a measured run (34898229755,
2026-09-14) where even the raw endpoint cut the step at ~44% — GitHub appears
to cap oversized step logs server-side. This script therefore treats a MISSING
pytest summary line as the truncation signature and says so loudly rather than
presenting silent partial output as complete. (The failure_summary.py tool
solves a different problem: surfacing failure names inside CI via the step
summary, before truncation can eat them. This one is for after-the-fact
retrieval.)

Usage: ci_job_log.py <run-id> [job-name] [--out PATH]
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

_SUMMARY_RE = re.compile(r"^=+ .*(passed|failed|error).*=+\s*$")
_FAILED_RE = re.compile(r"^(FAILED|ERROR) \S")


def _gh(argv: list[str]) -> tuple[int, str, str]:
    # CI logs are exactly the kind of bulk text that can carry invalid UTF-8;
    # strict decoding would crash main() with a traceback instead of the
    # readable non-zero exit every failure mode here is required to produce.
    # backslashreplace keeps the bytes greppable rather than silently dropped.
    proc = subprocess.run(
        ["gh", *argv], capture_output=True, text=True, errors="backslashreplace"
    )
    return proc.returncode, proc.stdout, proc.stderr


def _fail(msg: str) -> int:
    print(f"ci_job_log: {msg}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None, *, gh=None) -> int:
    gh = gh or _gh
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("run_id")
    parser.add_argument("job_name", nargs="?", default="test")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    rc, out, err = gh(["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"])
    if rc != 0 or not out.strip():
        return _fail(f"cannot resolve the repository (run inside a clone): {err.strip() or f'exit {rc}'}")
    nwo = out.strip()

    rc, out, err = gh(["run", "view", args.run_id, "--json", "jobs", "-R", nwo])
    if rc != 0:
        return _fail(f"cannot read run {args.run_id}: {err.strip() or f'exit {rc}'}")
    try:
        jobs = json.loads(out)["jobs"]
    except (json.JSONDecodeError, KeyError) as exc:
        return _fail(f"unexpected run payload for {args.run_id}: {exc}")
    matches = [j for j in jobs if j.get("name") == args.job_name]
    if not matches:
        names = ", ".join(sorted({j.get("name", "?") for j in jobs})) or "none"
        return _fail(f"no job named {args.job_name!r} in run {args.run_id} (jobs: {names})")
    job_id = matches[0].get("databaseId")
    if not job_id:
        return _fail(f"job {args.job_name!r} has no databaseId")

    # --allow-escape-sequences is required on newer gh to print the body at
    # all, but does not exist before gh 2.x-era versions — try with it and
    # fall back when the flag itself is unknown.
    argv_api = ["api", f"repos/{nwo}/actions/jobs/{job_id}/logs"]
    rc, log, err = gh([*argv_api, "--allow-escape-sequences"])
    if rc != 0 and "unknown flag" in err:
        rc, log, err = gh(argv_api)
    if rc != 0:
        return _fail(f"cannot fetch the job log: {err.strip() or f'exit {rc}'}")
    if not log.strip():
        return _fail("the jobs-logs route returned an empty body")

    out_path = args.out or Path(f"ci-job-{args.run_id}-{args.job_name}.log")
    raw = log.encode("utf-8", errors="backslashreplace")
    out_path.write_bytes(raw)
    print(f"wrote {len(raw)} bytes to {out_path}")

    lines = log.splitlines()
    summary = [line for line in lines if _SUMMARY_RE.match(line)]
    failures = [line for line in lines if _FAILED_RE.match(line)]
    if failures:
        print(f"\n{len(failures)} FAILED/ERROR line(s):")
        for line in failures[:50]:
            print(f"  {line}")
    if summary:
        print(f"\npytest summary: {summary[-1]}")
    else:
        print(
            "\nWARNING: no pytest summary line found — either this job never ran "
            "pytest to completion, or the log is truncated: GitHub caps oversized "
            "step logs server-side (measured in this repo, see "
            "scripts/ci/failure_summary.py), so even this route can truncate. For a "
            "pytest job, read the FAILURE NAMES from the run's step summary or "
            "junit artifact instead.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
