"""The one rule for moving a checkout to a named commit (`--to`, #5949).

Both locked commands that move the main checkout take `--to <commit>`:
`deploy_code_only.sh pull` on `main` and `deploy_candidates rebuild` on `live`.
Each fetches as it always does, then asks this rule what to do with the named
commit instead of moving to the fetched tip, so a caller that checked one commit
(the main auto-pull timer) can never land a newer one it did not check.

    decide(run_git, fetched_tip, to, held) -> (verdict, reason)

``held`` is the main commit the checkout already holds (HEAD on `main`; on a
`live` with no candidates, also HEAD). The verdict is one of:

    move    ``to`` is the fetched tip or an ancestor of it, and a descendant of ``held``
    noop    ``to`` is ``held`` or older: nothing to do, never a move back
    refuse  ``to`` is not a full commit id, not a commit here, not on the fetched
            tip's line, or not on ``held``'s line (a move would drop ``held``'s
            commits)

``run_git(*args) -> (returncode, stdout)`` is the caller's git runner, so the
engine keeps its hardened environment. When git cannot answer (an exit other than
git's documented yes or no) ``decide`` raises :class:`GitError`; the callers treat
that as a refusal, nothing changed.

Command line, for the shell caller (`python3 -I -S pin_target.py <repo> <tip> <to>
<held>`): prints ``<verdict>TAB<reason>`` and exits 0; exits 2 when git cannot
answer. Standard library only.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Callable

_FULL_ID = re.compile(r"^[0-9a-f]{40}$")

GitRunner = Callable[..., tuple[int, str]]


class GitError(Exception):
    """git could not answer a question this rule asked."""


def _is_commit(run_git: GitRunner, oid: str) -> bool:
    rc, out = run_git("rev-parse", "--verify", "-q", oid + "^{commit}")
    if rc == 1:
        return False
    if rc != 0:
        raise GitError(f"git cannot tell whether {oid[:12]} is a commit (exit {rc})")
    return out.strip() == oid


def _is_ancestor(run_git: GitRunner, a: str, b: str) -> bool:
    rc, _out = run_git("merge-base", "--is-ancestor", a, b)
    if rc in (0, 1):
        return rc == 0
    raise GitError(f"git cannot tell whether {a[:12]} is an ancestor of {b[:12]} (exit {rc})")


def decide(run_git: GitRunner, fetched_tip: str, to: str, held: str) -> tuple[str, str]:
    # Checked before any git call: a value that is not a full id (an option-like
    # string included) never reaches git's argv.
    if not _FULL_ID.fullmatch(to):
        return "refuse", f"--to takes a full 40-character lowercase commit id, not {to!r}"
    if not _is_commit(run_git, to):
        return "refuse", f"{to[:12]} is not a commit here (fetch it first)"
    if to != fetched_tip and not _is_ancestor(run_git, to, fetched_tip):
        return "refuse", f"{to[:12]} is not on the fetched main tip {fetched_tip[:12]}'s line"
    if to == held or _is_ancestor(run_git, to, held):
        return "noop", f"the checkout already holds {to[:12]} (it is at or past it)"
    if _is_ancestor(run_git, held, to):
        return "move", f"moving from {held[:12]} to {to[:12]}"
    return "refuse", (
        f"{to[:12]} is not on the line of {held[:12]}, the main commit the checkout holds; "
        "a move would drop the checkout's own commits"
    )


def _plain_runner(repo: str) -> GitRunner:
    # The shell caller's environment, unchanged: deploy_code_only.sh reads the tip
    # and HEAD and runs the merge with it, so the verdict sees the same repository
    # and history the merge acts on (the engine passes its own hardened runner).
    def run(*args: str) -> tuple[int, str]:
        p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
        return p.returncode, p.stdout

    return run


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        print("usage: pin_target.py <repo> <fetched_tip> <to> <held>", file=sys.stderr)
        return 2
    repo, tip, to, held = argv
    try:
        verdict, reason = decide(_plain_runner(repo), tip, to, held)
    except GitError as exc:
        print(f"pin_target: {exc}", file=sys.stderr)
        return 2
    print(f"{verdict}\t{reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
