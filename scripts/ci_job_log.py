#!/usr/bin/env python3
"""Fetch complete CI job logs through the jobs-logs API route (#1800).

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

JOB MATCHING. The job argument matches a job exactly or as a matrix family:
``test-shard`` matches ``test-shard (1)``, ``test-shard (2)`` and so on, and
every match is fetched into its own file — a sharded suite's failures are
spread across all of its shards, so one shard's log is never the answer.
When a fetched log holds no pytest summary, the warning names every job in
the run: in this repo's CI the pytest shards are not the job a bare ``test``
resolves to (that job is a short aggregation shim), so with no job argument
the shard family ``test-shard`` is fetched.

Usage: ci_job_log.py <run-id> [job-name, default test-shard] [--out PATH]
(--out names one file, so it needs a job name that matches a single job.)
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
# Every line of a jobs-logs body carries the runner's timestamp prefix
# ("2026-12-21T17:36:15.9139843Z <content>") — anchored extraction patterns
# must match the content, not the prefix, or they never fire on a real log.
_TS_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\S+Z ")
_FILENAME_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _terminal_safe(line: str) -> str:
    """A line printed to the operator's terminal is attacker-controlled input:
    a pull request's test output can carry escape sequences, and the jobs-logs
    body reaches this script verbatim. Escape the control characters rather
    than handing the terminal raw bytes; the saved file stays raw evidence."""
    return _CONTROL_CHARS_RE.sub(lambda m: f"\\x{ord(m.group()):02x}", line)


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


def _content_lines(log: str) -> list[str]:
    return [_TS_PREFIX_RE.sub("", line) for line in log.splitlines()]


def _fetch_log(gh, nwo: str, job_id) -> tuple[int, str, str]:
    # --allow-escape-sequences is required on newer gh to print the body at
    # all, but does not exist before gh 2.x-era versions — try with it and
    # fall back when the flag itself is unknown.
    argv_api = ["api", f"repos/{nwo}/actions/jobs/{job_id}/logs"]
    rc, log, err = gh([*argv_api, "--allow-escape-sequences"])
    if rc != 0 and "unknown flag" in err:
        rc, log, err = gh(argv_api)
    return rc, log, err


def _write_new(path: Path, raw: bytes, taken: set[Path]) -> Path:
    """Write ``raw`` to ``path``, or dedupe wget-style to the next free -2,
    -3… sibling; return the path actually written.

    Never overwrite a saved log: after a rerun the earlier attempt's body is
    no longer served for the job, so the file on disk may be the only copy.
    The protection is preservation, not refusal — an existing file must not
    block the rest of a matrix family, and two instance names can normalize
    to the same filename (``taken`` holds this run's own writes). The name is
    claimed by exclusive creation AT write time, not by an earlier exists()
    check: two overlapping runs with the same --out would both pass that
    check across the fetch, and the later write would truncate the other's
    log while both exit 0. The caller names the returned path loudly."""
    candidate = path
    n = 1
    while True:
        if candidate not in taken:
            try:
                with candidate.open("xb") as fh:
                    fh.write(raw)
            except FileExistsError:
                pass
            else:
                taken.add(candidate)
                return candidate
        n += 1
        candidate = path.with_name(f"{path.stem}-{n}{path.suffix}")


def main(argv: list[str] | None = None, *, gh=None) -> int:
    gh = gh or _gh
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("run_id")
    # The pytest output lives in the shard family; a bare "test" is the short
    # aggregation shim, so defaulting to it reported complete logs as truncated.
    parser.add_argument("job_name", nargs="?", default="test-shard")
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
    all_names = sorted({j.get("name", "?") for j in jobs})
    matches = [
        j
        for j in jobs
        if j.get("name") == args.job_name or str(j.get("name", "")).startswith(args.job_name + " (")
    ]
    if not matches:
        names = ", ".join(all_names) or "none"
        return _fail(f"no job named {args.job_name!r} in run {args.run_id} (jobs: {names})")
    if len(matches) > 1 and args.out is not None:
        return _fail(
            f"--out names one file, but {len(matches)} jobs match {args.job_name!r}: "
            + ", ".join(sorted(j["name"] for j in matches))
        )

    targets: list[tuple[dict, Path]] = []
    for job in matches:
        job_id = job.get("databaseId")
        if not job_id:
            return _fail(f"job {job['name']!r} has no databaseId")
        if args.out is not None:
            path = args.out
        else:
            safe = _FILENAME_UNSAFE_RE.sub("-", job["name"]).strip("-")
            path = Path(f"ci-job-{args.run_id}-{safe}.log")
        targets.append((job, path))

    taken: set[Path] = set()
    incomplete = []
    for job, path in targets:
        rc, log, err = _fetch_log(gh, nwo, job["databaseId"])
        if rc != 0:
            return _fail(f"cannot fetch the log of {job['name']!r}: {err.strip() or f'exit {rc}'}")
        if not log.strip():
            return _fail(f"the jobs-logs route returned an empty body for {job['name']!r}")
        raw = log.encode("utf-8", errors="backslashreplace")
        path = _write_new(path, raw, taken)
        print(f"wrote {len(raw)} bytes to {path}  ({job['name']})")

        lines = _content_lines(log)
        summary = [line for line in lines if _SUMMARY_RE.match(line)]
        failures = [line for line in lines if _FAILED_RE.match(line)]
        if failures:
            print(f"\n{len(failures)} FAILED/ERROR line(s) in {job['name']}:")
            for line in failures[:50]:
                print(f"  {_terminal_safe(line)}")
        if summary:
            print(f"\npytest summary ({job['name']}): {_terminal_safe(summary[-1])}")
        else:
            incomplete.append(job["name"])

    if incomplete:
        print(
            "\nWARNING: no pytest summary line in "
            + ", ".join(repr(n) for n in incomplete)
            + " — either the job never ran pytest to completion, or the log is "
            "truncated: GitHub caps oversized step logs server-side (measured in "
            "this repo, see scripts/ci/failure_summary.py), so even this route can "
            "truncate. If you meant a different job, this run's jobs are: "
            + ", ".join(all_names)
            + ". For a pytest job, read the FAILURE NAMES from the run's step "
            "summary or junit artifact instead.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
