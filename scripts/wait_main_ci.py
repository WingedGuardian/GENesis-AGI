#!/usr/bin/env python3
"""Wait until main's CI has a verdict on a commit you merged. A CLI, not a hook.

    python3 scripts/wait_main_ci.py <merge-sha>              # 4h ceiling
    python3 scripts/wait_main_ci.py <merge-sha> --wait=7200  # or an explicit bound

Run it from a checkout of the repository. Exits 0 when a run containing the
commit concluded ``success``; 1 when one concluded red (``failure``,
``timed_out``, ``startup_failure``), with the failing jobs printed; 2 when main's
CI WAS read and no run containing the commit has concluded within the ceiling;
3 when the commit cannot be checked (unknown here, or not on ``origin/main``:
pass the merge commit, not the PR's head) or main's CI state could not be
established by the deadline (the last read failed, or the search ran out of
pages before reaching a run older than the commit). Exit 2 means main's CI WAS
read, so it is never returned on a read this script could not complete.

WHICH RUN COUNTS. main's ``ci.yml`` runs share one concurrency group that never
cancels the run in progress, but a newer run replaces the run still PENDING
(``ci.yml``, ``concurrency``); a scheduled or manually dispatched run can replace a
pending push run too, so those count like push runs (``EVENTS``). Measured
2026-11-13: 17 of main's last 30 push runs were cancelled while several sessions
merged. So a merge's own run
often never runs. A cancelled run, or one that concluded without a signal
(skipped, neutral, stale, action_required), says nothing. Any run whose head
DESCENDS from the commit runs the whole-tree jobs (lint, the test suite) on it,
so the verdict is the newest containing run that concluded WITH a signal; newer
containing runs still queued are not waited for. The events and the conclusion
sets are the merge gate's ``main-settled`` row's (``scripts/hooks/git_push_guard.py``),
pinned equal by tests. Unlike the row, a re-run with no conclusion of its own is
not judged by its earlier attempt; it is waited for.

NOT COVERED: jobs that diff a push against its ``before`` commit (leak-detector,
migration-check, changelog-fragments, collected-floor) check only the newest
push's own diff, so a merge whose run was cancelled is never diff-checked on
main by them. That gap is in CI, not here; a later run's green says nothing
about it.

The merge gate's ``main-settled`` row (#5026) names this script when it blocks
on commits main's CI has not concluded on: pass it main's tip.

PICKING WHAT TO DEPLOY (#4937). The second mode answers a different question:

    python3 -I -S scripts/wait_main_ci.py --newest-green <head> --remote <name> -C <root>

prints ``<commit> <commits-behind-head>`` for the newest commit on ``<head>``'s
line whose OWN run concluded ``success`` (owner ruling: a run that tested
exactly that commit; a later red run tests later code, which is not installed).
Nothing is fetched or waited for; ``<head>`` must already be in ``<root>``. A
run whose head this clone lacks is not on the line. Exits 0 found, 4 no passing
run in the runs searched, 5 CI cannot be read on this install (gh missing or not
logged in, or the remote is not on GitHub), 3 CI could not be read (a logged-in
read failed, or git failed), 2 usage. update.sh installs the commit on 0, main's
head with a warning on 4 or 5, and refuses on anything else.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping

DEFAULT_WAIT_S = 4 * 3600
POLL_S = 60
WORKFLOW = "ci.yml"
RUN_LIMIT = 30
#: Widening windows searched for a containing verdict, newest first. A window
#: whose oldest run still contains the commit may be hiding the deciding run.
RUN_WINDOWS = (RUN_LIMIT, 100, 300, 1000)

#: The events whose runs test main itself; must equal git_push_guard's
#: _MAIN_SETTLED_EVENTS (a test pins it). gh's ``--event`` takes one value, so the
#: list is read unfiltered and filtered here.
EVENTS = frozenset({"push", "schedule", "workflow_dispatch"})

#: Conclusions that say nothing about the commit; must equal git_push_guard's
#: _MAIN_CI_NO_SIGNAL (a test pins it).
NO_SIGNAL = frozenset({"cancelled", "skipped", "neutral", "stale", "action_required", ""})
#: Conclusions that mean red; must equal git_push_guard's _MAIN_CI_RED.
RED = frozenset({"failure", "timed_out", "startup_failure"})


class Unknown(Exception):
    """The ancestry of a run head could not be read: neither yes nor no."""


def decide(
    runs: Iterable[Mapping[str, str]], contains: Callable[[str], bool]
) -> tuple[str, Mapping[str, str] | None]:
    """The verdict on the commit from runs newest first: ``("verdict", run)`` for
    the newest run that contains it and concluded with a signal, else
    ``("wait", None)``. Runs that predate the commit never count. A signal is
    ``success`` or a RED conclusion; any other value (NO_SIGNAL, or one GitHub
    adds later) is passed over, never read as either."""
    for run in runs:
        if run.get("status") != "completed":
            continue
        if (run.get("conclusion") or "") not in RED | {"success"}:
            continue
        if contains(str(run.get("headSha") or "")):
            return "verdict", run
    return "wait", None


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], capture_output=True, text=True, timeout=120)


def _gh(*args: str) -> str:
    return subprocess.run(
        ["gh", *args], capture_output=True, text=True, check=True, timeout=60
    ).stdout


def _run_list_args(repo: str | None, limit: int = RUN_LIMIT) -> list[str]:
    args = [
        "run",
        "list",
        "--workflow",
        WORKFLOW,
        "--branch",
        "main",
        "--limit",
        str(limit),
        "--json",
        "databaseId,headSha,status,conclusion,event",
    ]
    return args + (["--repo", repo] if repo else [])


def _runs(repo: str | None, limit: int = RUN_LIMIT) -> list[dict]:
    return json.loads(_gh(*_run_list_args(repo, limit)))


def search(
    repo: str | None, contains: Callable[[str], bool]
) -> tuple[str, Mapping[str, str] | None, bool]:
    """``decide`` over widening windows of main's runs of ``EVENTS``.

    Returns ``(state, run, complete)``. ``complete`` is True when the search saw
    every run that could hold the verdict: the window reached a run that does
    NOT contain the commit (older runs cannot either), or held fewer runs than
    asked for (the end of history). A window that is full and still contains
    the commit at its oldest row is widened; if the widest one is too, the
    search is incomplete and its "no verdict" proves nothing."""
    for limit in RUN_WINDOWS:
        listed = _runs(repo, limit)
        # Another event's run listed on main (a fork PR from a branch named main)
        # never decides, and its head may be a commit this checkout does not know.
        runs = [r for r in listed if r.get("event") in EVENTS]
        state, run = decide(runs, contains)
        if state == "verdict":
            return state, run, True
        if len(listed) < limit:
            return "wait", None, True
        if not runs:
            continue
        oldest = str(runs[-1].get("headSha") or "")
        # Only a KNOWN commit that predates the merge proves nothing older can
        # contain it; a row with no commit id proves nothing, so keep widening.
        if oldest and not contains(oldest):
            return "wait", None, True
    return "wait", None, False


def _contains(sha: str) -> Callable[[str], bool]:
    """Whether a run head descends from ``sha``: git exit 0 yes, 1 no, anything
    else (an object git does not know) is Unknown, never a quiet no."""

    def check(head: str) -> bool:
        if not head:
            return False
        result = _git("merge-base", "--is-ancestor", sha, head)
        if result.returncode in (0, 1):
            return result.returncode == 0
        raise Unknown(result.stderr.strip() or f"git exit {result.returncode}")

    return check


def _resolve(sha: str) -> str:
    """The full commit id, after checking it is on origin/main. Raises Unknown."""
    fetched = _git("fetch", "-q", "origin", "main")
    if fetched.returncode != 0:
        raise Unknown("git fetch origin main failed: " + fetched.stderr.strip())
    parsed = _git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
    if parsed.returncode != 0:
        raise Unknown(f"{sha} is not a commit this checkout knows")
    full = parsed.stdout.strip()
    on_main = _git("merge-base", "--is-ancestor", full, "origin/main")
    if on_main.returncode != 0:
        raise Unknown(f"{sha} is not on origin/main (pass the merge commit, not the PR head)")
    return full


def _failed_jobs(run_id: str, repo: str | None) -> list[str]:
    args = ["run", "view", run_id, "--json", "jobs"] + (["--repo", repo] if repo else [])
    jobs = json.loads(_gh(*args)).get("jobs") or []
    return [j["name"] for j in jobs if j.get("conclusion") not in ("success", "skipped")]


# --- --newest-green (#4937) -----------------------------------------------------

GREEN_FOUND, GREEN_UNREADABLE, GREEN_NONE, GREEN_NOT_HERE = 0, 3, 4, 5
#: The only host --newest-green reads. gh is told it by name on every call:
#: GH_HOST would otherwise send its login and run reads to another host.
GITHUB_HOST = "github.com"
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
#: github.com remotes only: http(s) (optionally with credentials or www.), ssh
#: (optionally ssh.github.com or a port) and scp-style. Any other host, an ssh
#: alias included, is not read as GitHub.
_GITHUB_REMOTE = re.compile(
    r"(?:https?://(?:[^@/]+@)?(?:www\.)?github\.com(?::\d+)?/"
    r"|ssh://git@(?:ssh\.)?github\.com(?::\d+)?/"
    r"|git@github\.com:)"
    r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?",
    re.IGNORECASE,
)


def github_repo(url: str) -> str | None:
    """``owner/name`` of a github.com remote URL, or None."""
    matched = _GITHUB_REMOTE.fullmatch(url.strip())
    if matched is None or {matched.group(1), matched.group(2)} & {".", ".."}:
        return None
    return f"{matched.group(1)}/{matched.group(2)}"


def newest_green(
    runs: Iterable[Mapping[str, str]],
    on_line: Callable[[str], bool],
    behind: Callable[[str], int],
) -> Mapping[str, str] | None:
    """The run of ``EVENTS`` that concluded ``success`` on the commit fewest commits
    behind the deployed head, among those on its line; None when there is none. A
    run is listed with its latest attempt, so a re-run still running is skipped and
    one that passed after a failure counts. List order is not commit order: a
    manual or scheduled run on an older commit is listed above a newer commit's
    push run, so every passing run read is compared."""
    best: tuple[int, Mapping[str, str]] | None = None
    for run in runs:
        if run.get("event") not in EVENTS:
            continue
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            continue
        sha = str(run.get("headSha") or "")
        if on_line(sha):
            distance = behind(sha)
            if best is None or distance < best[0]:
                best = (distance, run)
    return None if best is None else best[1]


def _settled(
    runs: Iterable[Mapping[str, str]],
    chosen: Mapping[str, str],
    on_line: Callable[[str], bool],
    behind: Callable[[str], int],
) -> bool:
    """Whether the listing reaches a push run at or below the chosen commit. Main
    takes commits in order, so every run of a newer commit was created after that
    push run and is already in the listing; until then a newer passing commit may
    lie further down."""
    floor = behind(str(chosen.get("headSha")))
    for run in runs:
        sha = str(run.get("headSha") or "")
        pushed = run.get("event") == "push" and _FULL_SHA.fullmatch(sha)
        if pushed and on_line(sha) and behind(sha) >= floor:
            return True
    return False


def _on_line(head: str) -> Callable[[str], bool]:
    """Whether a run's commit is ``head`` or an ancestor of it. A commit this clone
    lacks is not (it was pushed after this fetch, or is not main's); a malformed id
    or a git failure on a present commit raises Unknown, never a quiet no. Answers
    are kept: the widening windows list the newer runs again."""
    seen: dict[str, bool] = {}

    def check(sha: str) -> bool:
        if sha not in seen:
            seen[sha] = _on_line_uncached(sha)
        return seen[sha]

    def _on_line_uncached(sha: str) -> bool:
        if not _FULL_SHA.fullmatch(sha):
            raise Unknown(f"a run names a malformed commit id: {sha!r}")
        present = _git("cat-file", "-e", sha)
        if present.returncode == 1:
            return False
        if present.returncode != 0:
            raise Unknown(present.stderr.strip() or f"git exit {present.returncode}")
        result = _git("merge-base", "--is-ancestor", sha, head)
        if result.returncode in (0, 1):
            return result.returncode == 0
        raise Unknown(result.stderr.strip() or f"git exit {result.returncode}")

    return check


def _behind(head: str) -> Callable[[str], int]:
    """Commits from a run's commit to ``head`` (the run's commit is on its line).
    Answers are kept, as ``_on_line``'s are; a git failure raises Unknown."""
    seen: dict[str, int] = {}

    def count(sha: str) -> int:
        if sha not in seen:
            result = _git("rev-list", "--count", f"{sha}..{head}")
            if result.returncode != 0 or not result.stdout.strip().isdigit():
                raise Unknown(result.stderr.strip() or f"cannot count {sha[:12]}..{head[:12]}")
            seen[sha] = int(result.stdout.strip())
        return seen[sha]

    return count


def search_green(
    repo: str | None, on_line: Callable[[str], bool], behind: Callable[[str], int]
) -> tuple[Mapping[str, str] | None, Mapping[str, str] | None]:
    """``newest_green`` over widening windows of main's runs. The pick is final once
    the listing reaches the chosen commit's push run (``_settled``), or at the end
    of history (a window with fewer runs than asked for); the widest window's pick
    stands otherwise. None when no window holds a passing run. Also returns the
    first run listed, so a pick behind the head can name what the listing began
    with (once, 2026-12-30, a pick landed 38 commits below a head whose own run
    had passed, and no re-run of the read reproduced it)."""
    run = None
    listed: list[dict] = []
    for limit in RUN_WINDOWS:
        listed = _runs(repo, limit)
        run = newest_green(listed, on_line, behind)
        if len(listed) < limit or (run is not None and _settled(listed, run, on_line, behind)):
            break
    return run, (listed[0] if listed else None)


def _gh_login_problem() -> str | None:
    """Why gh cannot read CI here, or None. Logged in = `gh auth token` succeeds for
    github.com: it reads the stored token without the network (MEASURED 2026-12-30),
    so an API outage on a logged-in install is a failed read, never "not logged in".
    A failed token read alone proves nothing: a keyring gh cannot open gives the
    same answer as no login at all, while gh's config still names the user
    (MEASURED, gh 2.100). So "not logged in" needs gh's own "no such key" answer for
    the user; a recorded user, or any other failure, raises Unknown, which reads as a
    failed read (refuse), as does a timeout or another failure to run gh."""
    try:
        token = subprocess.run(
            ["gh", "auth", "token", "--hostname", GITHUB_HOST],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except FileNotFoundError:
        return "gh is not installed"
    if token.returncode == 0:
        return None
    user = subprocess.run(
        ["gh", "config", "get", "-h", GITHUB_HOST, "user"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if user.returncode == 0 and user.stdout.strip():
        raise Unknown(f"gh has a {GITHUB_HOST} login, but its token cannot be read")
    if user.returncode != 0 and "could not find key" in user.stderr:
        return "gh is not logged in"
    raise Unknown(f"gh's {GITHUB_HOST} login could not be read: {user.stderr.strip() or user.returncode}")


def _newest_green_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="the newest main commit whose own CI run passed")
    parser.add_argument("--newest-green", dest="head", required=True, help="the fetched head")
    parser.add_argument("-C", dest="root", default=".", help="the checkout to read")
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--remote", help="the deploy remote; its GitHub URL names the repo")
    where.add_argument("--repo", help="owner/name")
    args = parser.parse_args(argv)

    def fail(code: int, why: str) -> int:
        print(f"wait_main_ci: {why}", file=sys.stderr)
        return code

    try:
        os.chdir(args.root)
    except OSError as exc:
        return fail(GREEN_UNREADABLE, f"cannot read {args.root}: {exc}")
    repo = args.repo
    try:
        if args.remote is not None:
            url = _git("remote", "get-url", "--", args.remote)
            if url.returncode != 0:
                return fail(GREEN_UNREADABLE, f"remote {args.remote!r}: {url.stderr.strip()}")
            repo = github_repo(url.stdout)
            if repo is None:
                return fail(GREEN_NOT_HERE, f"remote {args.remote!r} is not on GitHub, so its CI is not read here")
        if repo is not None and repo.count("/") == 1:
            repo = f"{GITHUB_HOST}/{repo}"  # never the host GH_HOST names
        problem = _gh_login_problem()
        if problem is not None:
            return fail(GREEN_NOT_HERE, f"{problem}, so main's CI is not read here")
        parsed = _git("rev-parse", "--verify", "--quiet", f"{args.head}^{{commit}}")
        if parsed.returncode != 0:
            return fail(GREEN_UNREADABLE, f"{args.head} is not a commit in {args.root}")
        head = parsed.stdout.strip()
        behind = _behind(head)
        run, first = search_green(repo, _on_line(head), behind)
        if run is None:
            return fail(
                GREEN_NONE, f"no run on {head[:12]}'s line passed in the last {RUN_WINDOWS[-1]} runs searched"
            )
        sha = str(run.get("headSha"))
        distance = behind(sha)
    except (Unknown, subprocess.SubprocessError, OSError, ValueError) as exc:
        return fail(GREEN_UNREADABLE, f"main's CI could not be read: {exc}")
    print(
        f"wait_main_ci: run {run.get('databaseId')} ({run.get('event')}) passed on {sha[:12]}, "
        f"{distance} commit(s) behind {head[:12]}",
        file=sys.stderr,
    )
    if distance and first is not None:
        print(
            f"wait_main_ci: the newest run listed is {first.get('event')} "
            f"{first.get('status')}/{first.get('conclusion') or '-'} on {str(first.get('headSha'))[:12]}",
            file=sys.stderr,
        )
    print(f"{sha} {distance}")
    return GREEN_FOUND


def main(
    argv: list[str] | None = None,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if any(a == "--newest-green" or a.startswith("--newest-green=") for a in argv):
        return _newest_green_main(argv)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("sha", help="the merge commit on main")
    parser.add_argument("--wait", type=int, default=DEFAULT_WAIT_S, help="ceiling in seconds")
    parser.add_argument("--repo", default=None, help="owner/name; default: gh's current repo")
    args = parser.parse_args(argv)

    try:
        sha = _resolve(args.sha)
    except (Unknown, subprocess.SubprocessError, OSError) as exc:
        print(f"wait_main_ci: cannot check {args.sha}: {exc}", file=sys.stderr)
        return 3
    contains = _contains(sha)
    deadline = clock() + args.wait
    while True:
        try:
            _git("fetch", "-q", "origin", "main")
            state, run, observed = search(args.repo, contains)
            if not observed:
                print("wait_main_ci: the widest run window still ends inside runs that "
                      "contain the commit; retrying", file=sys.stderr)
        except (Unknown, subprocess.SubprocessError, OSError, ValueError) as exc:
            state, run, observed = "wait", None, False
            print(f"wait_main_ci: could not read main's runs ({exc}); retrying", file=sys.stderr)
        if state == "verdict" and run is not None:
            conclusion = run.get("conclusion")
            print(
                f"run {run.get('databaseId')}: main at {str(run.get('headSha'))[:12]}, "
                f"which includes {sha[:12]}, is {conclusion}"
                + (
                    ""
                    if run.get("headSha") == sha
                    else " (a later push's run; a red may not be this merge's)"
                )
            )
            if conclusion == "success":
                return 0
            try:
                failed = _failed_jobs(str(run.get("databaseId")), args.repo)
                print("failed jobs: " + (", ".join(failed) or "(none listed)"))
            except (subprocess.SubprocessError, OSError, ValueError):
                print("failed jobs: (could not be read)")
            return 1
        if clock() >= deadline:
            if not observed:
                print(
                    f"wait_main_ci: main's CI state could not be established for "
                    f"{sha[:12]} within {args.wait}s (see the read errors above)",
                    file=sys.stderr,
                )
                return 3
            print(
                f"wait_main_ci: no run containing {sha[:12]} concluded with a signal "
                f"within {args.wait}s",
                file=sys.stderr,
            )
            return 2
        sleep(POLL_S)


if __name__ == "__main__":
    sys.exit(main())
