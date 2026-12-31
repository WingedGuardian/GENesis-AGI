#!/usr/bin/env python3
"""deploy_candidates.py — the engine of `live`, the local integration branch.

`live` is a LOCAL branch: origin/main plus the candidate branches named in the
deploy manifest (``$HOME/.genesis/deploy_manifest.json``, the path the git hooks
and the commit and merge guards read), merged on top in manifest order. It lets a
branch's code run on this install's server before its PR merges. Nothing is
pushed or merged anywhere. It is a THROW-AWAY integration branch in the sense
of gitworkflows(7) ("You must never base any work on such a branch"; git.git's
own `seen` is rebuilt the same way): every rebuild starts again from origin/main,
and nothing is ever committed on it by hand.

Run it through ``scripts/deploy_candidates``, never directly: the entry holds
update.lock (rebuild, drop and add) and the deploy marker (rebuild and drop, which
move the checkout), and passes in the one definition of the dirty-tree excuse
list.

Commands:
  add <branch> --owner <who> [--pr N] [--approve-hooks <who>]
        Put a local branch in the manifest, pinned at its current head: `live`
        runs THAT commit, never a later one, until the branch is added again.
        There is no approval step (owner ruling, 2026-10-01: running an
        unmerged branch on this install's own server needs none), except for
        hooks: a branch that changes a git or Claude Code hook goes live only
        with --approve-hooks, naming who approved it in chat (owner ruling,
        #2978). The approval binds to the pinned head: a new head needs the
        flag again, and without it `add` refuses and the old pin keeps its
        approval (drop the branch to revoke one). It RECORDS a claim, it does not verify one:
        any caller can pass the flag, so pass it only after the owner said yes. Refuses unless the install is READY and
        every per-candidate check passes (below). Prints the next step; it
        does not rebuild. The manifest lists candidates in pin order: adding a
        branch again at a new head moves it to the end (the same head keeps
        its place), so the last listed is the newest code.
  drop <branch> [--no-rebuild]
        Take a candidate out of the manifest. On `live` it then removes the
        candidate from `live`: SUBTRACT-ONLY and OFFLINE, on the base `live` is
        already on, with the heads already live. No fetch and no GitHub,
        so it works during an outage and from a plain shell
        (`env -i`). It can only remove: anything that then conflicts, or that
        shares the dropped candidate's unmerged commits, goes out too, named.
        The repair path for a candidate whose hook blocks every session.
        Off `live` it refuses a candidate `live` holds that changes a git
        hook (.git/hooks is shared): drop it on `live`.
  rebuild
        fetch origin main (a failed fetch refuses: nothing moves); check the
        install is READY; retire candidates whose PR is proven in the fetched
        main; re-derive every per-candidate check; merge the rest off-tree
        (`merge-tree --write-tree`, then `commit-tree`, always a two-parent merge
        whose final paragraph carries the `Deploy-rebuild:` trailer); move the
        checkout once, and only when something changed; sync the git hooks;
        fast-forward local main. It does NOT restart the server: it prints the
        next step.
  rebuild --to <commit>
        (#5949) Build on <commit> instead of the fetched tip, under the rule in
        scripts/lib/pin_target.py: it must be the fetched tip or an ancestor of
        it and a descendant of HEAD; at or behind HEAD is nothing to do (exit
        0). Only for a `live` with no candidates: a listed candidate, or a
        rebuild merge on `live`'s tip (what `drop --no-rebuild` leaves), refuses
        with `candidates present: <branches>` before any fetch. Spelled in
        full, once, as a full commit id. Under --to a documented wait exits 200
        (a held deploy marker, a busy checkout lock, the rebuild's own fetch
        failing, a serving commit that cannot be read now); every other
        refusal stays 1, including any other git read that fails (AM-10).
  rebuild / drop [--expect-branch B --expect-head C]
        Both or neither. The checkout must be on B at C (update.sh passes where
        it verified it), or nothing changes. With or without them, the branch,
        HEAD, `live`, another worktree on `live` and the tracked tree it read
        are re-checked under genesis-checkout.lock just before the move's
        first write or its "unchanged" result; an on-`live` drop writes the
        manifest right after that check, and a manifest-only drop re-checks
        the branch, HEAD and `live` before writing it.
  drop <branch> --expect-branch live --expect-head T --expect-candidate H
       [--expect-leaving JSON] [--restart-server]
        The Guardian's drop (#4911), run with the entry's --wait 0, so all of
        it happens in ONE update.lock hold. It refuses, nothing changed,
        unless the manifest still pins <branch> at H (a re-pin since refuses),
        the checkout is on `live` at T, no move refusal applies, and (with
        --expect-leaving, a JSON list) the other candidates its plan takes out
        of `live` are exactly that list (the set the owner approved). After the
        drop it confirms from its own view: <branch> neither listed nor held
        by `live`, the checkout on `live` at the commit the move left, no move
        refusal. Only then, with --restart-server, it QUEUES the restart
        (`systemctl --user restart --no-block genesis-server`, from python, so
        no child gets the lock fd), or queues nothing while the unit is
        activating ("a start is already in progress"). The start runs after
        the engine exits, so the boot repair's lock wait is never starved.
        The confirmation does not cover the git hook restore and sync after
        the move: a failure there is a WARNING in the output and still exit 0.
          0    dropped and confirmed; restart queued, a start already in
               progress, or no restart asked for
          1    refused, nothing changed; or the confirmation failed (the
               manifest WAS saved; the text names what it saw, `rebuild` only
               when the branch may still be listed or held, and nothing
               restarts); or, from the entry, a live deploy "holds the deploy
               marker" (that phrase: a wait, nothing changed; "cannot write
               the deploy marker" is a fault)
          2    usage: --restart-server and --expect-leaving need
               --expect-candidate, which needs --expect-branch live and
               --expect-head, never --no-rebuild
          4    dropped and confirmed, but the restart was not queued (the
               state read failed, or the enqueue failed with an answer; the
               text names the systemctl error)
          5    dropped and confirmed, but the restart enqueue got no answer:
               it may have been queued (`scripts/deploy_code_only.sh status`
               says what the server runs)
          97   the test fence refused (entry)
          130/143  interrupted: the drop may be half-done; `list --json
               --move-refusals` shows where it got to
          200  update.lock held: nothing was done (entry)
  list [--json [--move-refusals]]
        The manifest as written (checked to be this repository's). No network.
        --json: what the manifest lists and what `live` holds (deploy health).
        --move-refusals adds the checkout's branch and HEAD, every reason a
        drop or rebuild would refuse to move it now, and drop_preview: the
        newest candidate `live` holds and every other candidate its drop's
        plan takes out ({"branch", "leaving"}), or null when that cannot be
        planned (the Guardian's drop). Writes only unreachable objects.
  status
        READINESS, and per candidate: whether it is in `live` now, what the next
        rebuild would do with it (included, excluded and why, retired, or
        unknown), and its PR's state (stale after 7 days without an update).
        Writes only unreachable objects.

The one rule (deploy_candidates_gate.py): a decision about a candidate is never
recorded at `add` and trusted later. Every rebuild re-derives, for every
candidate: the branch still points at the head it was added at; admission; its
PR (if any) is OPEN against main with exactly that head. A
known negative EXCLUDES the candidate, by name. An UNKNOWN (an unreadable PR
or a failed fetch) REFUSES the whole command: nothing moves.

ONE CANDIDATE PER COMMIT: two candidates may not share an unmerged commit (git
cannot say which of them owns it, so whether its code is live would have no
answer once one of them leaves). A stack goes in as its TOP branch. `add`
refuses a branch that shares one with a listed candidate; a rebuild excludes
every candidate in such a pair (a hand-edited manifest, or a base that moved
backwards), by name. A merged candidate in such a pair is not retired: it
stays listed and excluded with the other until one of them is dropped, since
retiring it would leave the other to carry its commits live alone.

READINESS (add and rebuild): the commits in deploy_candidates_gate.REQUIRED_MERGED
and PR C's file (PR_C_MARKER) are in the server's base (merge-base of the
commit it booted from and origin/main), and every git hook and helper
sync-hooks.sh installs is byte-identical to its source at HEAD, in the directory
git runs hooks from. Where a host guardian is configured, the deployed commit its
last probe recorded (~/.genesis/host_gateway_state.json) must also carry the host
guardian's `live` ban (deploy_candidates_gate.HOST_REQUIRED), since REVERT_CODE
runs on the host from that commit.

ADMISSION (v1): a candidate whose diff against its merge base with origin/main
changes a migration or the boot-time schema, the host guardian's own files,
the Claude Code pin, what drives the host on a timer, a git or Claude Code hook
(unless that head's hooks were approved: --approve-hooks), the scripts that keep
the wipers off `live` (and what they source first), or this engine, never goes
live before it merges; nor does a branch that carries a `Deploy-rebuild:` commit
(it was cut from `live`). Only regular files may go under the hook
directories, and every name sync-hooks.sh lists on the rebuilt tip must be one
(candidates whose list and directory combine are excluded by name). Every
hook path that differs from origin/main on the rebuilt tip needs exactly one owner (the one merged candidate whose merge or own diff
changed it, approved at that head, whose entry the tip holds); rebuild, drop and
status exclude any other candidate by name. After a move, a git hook still
installed as the old checkout held it is replaced or removed, so a candidate's
hook leaves with it; a candidate in `live` that changes git hooks is therefore
dropped on `live`, never off it.

WHAT THIS DEFENDS AGAINST (and what it does not): the job is to run unmerged
code on THIS install's own server before its PR merges, and to keep that from
going wrong by ACCIDENT — a rebuild that moves the checkout half-way, a drop
that leaves code running the manifest no longer names, a candidate whose file
happens to collide with a module the engine imports. It is NOT a sandbox and
does not defend against a deliberately hostile candidate: a live candidate's
code already runs as this user, in the server and in every venv python, so it
could rewrite the manifest or the git hooks directly, and no check inside the
engine can stop that. Isolation here (the entry's `python3 -I -S`, the sys.path
strip, `scrub_env`) exists so candidate code does not run inside the engine BY
ACCIDENT through an inherited variable or a name collision, not to withstand an
attacker. "A candidate could get its code to run" is in scope only as an
accident to make unlikely; against intent it is out of scope by construction.

The reflog of `live`, AND of HEAD (the log the serving-commit reader reads), is
kept through `git gc` and `git reflog expire --all`: the live ref by
gc.refs/heads/live.reflogExpire[Unreachable] = never, HEAD by the unpatterned
gc.reflogExpire[Unreachable] = never (a patterned setting matches only refs under
that pattern, so HEAD needs the default). Neither is kept through an explicit
`git reflog expire --expire=now`, which overrides the configuration (MEASURED,
git 2.43).

Exit codes: 0 done, 1 refused or failed (the message says which; a refusal
changes nothing), 2 usage, 4 the Guardian's drop is done but its restart was
not queued, 5 done but the restart enqueue got no answer, so it may have been
queued (above), 200 a documented wait under `rebuild --to` (see it above). The
entry adds 200: update.lock still held after the wait.
"""

import os  # noqa: E402  (os and sys are preloaded by the interpreter; see below)
import sys

# The engine runs from the checkout it judges, and on `live` that checkout holds
# unmerged candidate code. `python3 scripts/deploy_candidates.py` puts scripts/ on
# sys.path, and ANY entry there is consulted for every module name nothing else
# answers: a candidate adding scripts/argparse.py shadows a module that exists,
# and scripts/msvcrt.py or scripts/nt.py answers a lookup the standard library
# makes on every run for a module that does not exist on Linux. Either would
# run inside every command, `drop` included, the repair path. So scripts/ is
# taken off sys.path entirely (compared through realpath: CPython resolves a
# symlinked script directory in sys.path[0] but not in __file__), before
# anything else is imported, and the engine's four sibling modules are loaded by
# a finder that answers only their names, from this directory.
#
# This file has NO `from __future__ import annotations`, deliberately: a future
# import is the first statement a module runs, before the strip below, and on a
# bare `python3 scripts/deploy_candidates.py` it imports scripts/__future__.py if
# the live checkout holds one (MEASURED, CPython 3.12). os and sys are already
# loaded by the interpreter before any script runs, so neither can be shadowed,
# which is why the strip can come before every other import. The engine targets
# 3.12, where the annotation syntax it uses (`X | None`, `list[str]`) evaluates
# at runtime without deferral; its sibling modules keep their future import, as
# they load only after the strip. The shell entry also runs python3 -I -S, which
# never adds scripts/ at all and reads neither PYTHONPATH nor a venv .pth (see
# scripts/deploy_candidates); this strip is the backstop for a bare run.
_SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
sys.path[:] = [p for p in sys.path if os.path.realpath(p or os.curdir) != _SCRIPT_DIR]

import importlib.abc  # noqa: E402
import importlib.util  # noqa: E402

_SIBLINGS = frozenset(
    {
        "deploy_candidates_core",
        "deploy_candidates_gate",
        "deploy_candidates_manifest",
        "deploy_candidates_plan",
    }
)


class _SiblingFinder(importlib.abc.MetaPathFinder):
    """Answers exactly the engine's sibling module names, from its directory."""

    def find_spec(self, name, path=None, target=None):
        if name not in _SIBLINGS:
            return None
        return importlib.util.spec_from_file_location(name, os.path.join(_SCRIPT_DIR, name + ".py"))


if not any(isinstance(f, _SiblingFinder) for f in sys.meta_path):
    sys.meta_path.insert(0, _SiblingFinder())

import argparse  # noqa: E402
import contextlib  # noqa: E402
import datetime  # noqa: E402
import fcntl  # noqa: E402
import json  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402
from collections.abc import Callable, Mapping  # noqa: E402
from pathlib import Path  # noqa: E402

import deploy_candidates_core as core  # noqa: E402
import deploy_candidates_gate as gate  # noqa: E402
import deploy_candidates_manifest as manifest  # noqa: E402
import deploy_candidates_plan as plan  # noqa: E402
from deploy_candidates_core import (  # noqa: E402
    BASE_BRANCH,
    BASE_REF,
    LIVE_BRANCH,
    LIVE_REF,
    STALE_DAYS,
    GhRunner,
    Refusal,
    Repo,
    Unknown,
    out,
)

#: The exit `rebuild --to` gives a documented wait (a busy checkout, the rebuild's
#: own fetch failing, a serving commit that cannot be read; any other failed git
#: read refuses, AM-10): the same
#: code the shell entry gives a held lock, and a live deploy's marker under --to
#: (#5949).
WAIT_RC = 200


def _pin_target():
    """scripts/lib/pin_target.py, the `--to` rule deploy_code_only.sh also runs,
    loaded by path from this directory and only on the `--to` path, so `drop` (the
    repair path) never depends on it."""
    spec = importlib.util.spec_from_file_location(
        "_genesis_pin_target", os.path.join(_SCRIPT_DIR, "lib", "pin_target.py")
    )
    if spec is None or spec.loader is None:
        raise Refusal("scripts/lib/pin_target.py cannot be loaded; nothing changed.")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


#: update.sh names its own pid here when it runs the rebuild after its stop: its
#: "merging" row is then its restart guard, and where the move is recorded.
OWN_STATE_PID = "DEPLOY_CANDIDATES_OWN_STATE_PID"
#: The rollback tags of hand moves' own rows (record_move): ``<prefix><UTC>-<pid>``.
HAND_TAG_PREFIX = "live-move-"


def _replace_json(path: Path, data: dict, durable: bool) -> None:
    """Replace ``path`` with ``data`` atomically (same-directory temp file and
    os.replace). ``durable``: the temp file is fsynced before the rename and the
    directory after it, so the new content survives a crash or power loss."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=4)
            if durable:
                fh.flush()
                os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    if durable:
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _err(msg: str) -> None:
    core.say(sys.stderr, msg)


def _restart_advice(moved: plan.Move) -> None:
    """The next step after a move. When HEAD left `live` in the last instant
    (Move.head_left), a restart would load that branch's tree, so the advice is
    to switch back first. When where HEAD is could not be read (Move.head_unknown),
    a restart would load a checkout nobody verified, so no restart is advised."""
    out("  The server was not restarted: it runs what it loaded until it does. Next step, when no")
    if moved.head_unknown:
        out(
            "  validation holds the lock: the checkout could not be read after the move, so it is "
            f"not known to be on `live` at {moved.at[:12]}. Check where HEAD is (git symbolic-ref "
            "HEAD) and switch it back to `live` if it is elsewhere; no restart is advised until then."
        )
        return
    if moved.head_left:
        out(
            f"  validation holds the lock: switch the checkout back to `live` (it is on "
            f"{moved.head_left}), then scripts/deploy_code_only.sh restart (launch it detached)."
        )
        return
    out("  validation holds the lock: scripts/deploy_code_only.sh restart (launch it detached).")


SYSTEMCTL_TIMEOUT_S = 10
SYSTEMCTL_NO_ANSWER = 124


def _systemctl(env: Mapping[str, str], *args: str) -> subprocess.CompletedProcess:
    """`systemctl --user <args>`. No pass_fds and close_fds left at its default
    (True): update.lock's fd never reaches the child (the restart, #4911). Both
    calls (a property read, a --no-block enqueue) answer in milliseconds; 10 s
    bounds a hung user manager while update.lock is held. A timeout returns
    SYSTEMCTL_NO_ANSWER: the request may have reached the manager, so for the
    enqueue it means "maybe queued" (exit 5), never "not queued"."""
    cmd = ["systemctl", "--user", *args]
    try:
        return subprocess.run(
            cmd, env=gate.user_bus_env(env), capture_output=True, text=True,
            timeout=SYSTEMCTL_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            cmd, SYSTEMCTL_NO_ANSWER, "", f"no answer within {SYSTEMCTL_TIMEOUT_S} s"
        )
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


class Engine(Repo):
    def __init__(self, root, env, gh=None, serving=None):
        super().__init__(root, env, gh=gh, serving=serving)
        self.store = manifest.ManifestStore(self.home, self.common_dir)
        # Set by require_update_lock once this run holds update.lock exclusive.
        self._update_lock_held = False
        # The rollback tag of the row a hand move (no calling update.sh) wrote
        # for itself, while that row stands (record_move, clear_hand_row).
        self._hand_tag: str | None = None

    # ── locks and preflight ──────────────────────────────────────────────
    def require_update_lock(self) -> None:
        """Every manifest mutation and every checkout move runs under update.lock
        held EXCLUSIVE by the entry: the fd it passes must be that file, and this
        run must be able to hold it exclusively (it already does, through the
        same open file)."""
        fd_text = self.env.get("DEPLOY_CANDIDATES_LOCK_FD", "")
        hint = "run scripts/deploy_candidates, which takes update.lock exclusive for this command"
        if not fd_text.isdigit():
            raise Refusal(f"this command needs {self.lock_path} (update.lock): {hint}.")
        fd = int(fd_text)
        try:
            st, lst = os.fstat(fd), os.stat(self.lock_path)
        except OSError as exc:
            raise Refusal(f"cannot check the update.lock fd {fd}: {exc}; {hint}.") from exc
        if (st.st_dev, st.st_ino) != (lst.st_dev, lst.st_ino):
            raise Refusal(f"fd {fd} is not {self.lock_path} (update.lock); {hint}.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Refusal(f"update.lock is held by another process; {hint}.") from exc
        self._update_lock_held = True

    def _move_preflight(self, need_manifest: bool, source: plan.Source) -> dict | None:
        """Every refusal before a checkout move, in order. Returns the manifest.
        The harmless update record is retired later, by the move's before_write
        (#5007): the checkout lock and the re-check under it still refuse.
        ``source`` is the command's one baseline (#3492), read once at its start:
        the branch, worktree and tracked-change refusals judge THAT read, so what
        was judged safe is exactly what every later re-check compares to, and
        the checkout must still match it here. It is never read again."""
        self.require_main_checkout()
        if self.env.get(OWN_STATE_PID) and not self._own_update_state():
            # A caller that names itself is update.sh, whose "merging" row the
            # move records into (live_move). If the row is not that run's own,
            # the shared rule could call it harmless and retire it, and the
            # record would land in another update's state (#3492).
            raise Refusal(
                f"{self.update_state} is not the calling update's own row (phase "
                '"merging", its pid, a plain run, update.lock handed over); nothing changed.'
            )
        data = self.store.load()
        if need_manifest and data is None:
            raise Refusal(
                f"no deploy manifest ({self.store.path}): nothing to rebuild. Add a candidate first."
            )
        reasons = self._move_refusals(source)
        if reasons:
            raise Refusal(reasons[0])
        plan.refuse_moved_source(self, source, "nothing changed")
        return data

    def _expected_source(self, expect: tuple[str, str] | None) -> plan.Source:
        """The checkout's source now. With ``expect`` (--expect-branch and
        --expect-head: update.sh names the branch and commit it verified before
        it handed over), the checkout must still be exactly there."""
        source = plan.read_source(self)
        if expect is None:
            return source
        branch, head = expect
        want = (f"refs/heads/{branch}", self.resolve(head))
        if want[1] is None or (source.branch_ref, source.head) != want:
            raise Refusal(
                f"the checkout is not where its caller left it: it is on "
                f"{source.branch_ref or 'a detached HEAD'} at {(source.head or 'nothing')[:12]}, "
                f"not {want[0]} at {head[:12]}; nothing changed."
            )
        return source

    def _update_state_refusal(self) -> str | None:
        """Why update_state.json forbids moving the checkout, or None.

        The rule is scripts/lib/update_state_guard.py, the one update.sh,
        deploy_code_only.sh, bootstrap and the dashboard apply (#3139), loaded from
        this directory by path (the engine imports nothing by name from the tree it
        judges). A state that guards nothing (a finished run, one that stopped
        before merging anything) does not refuse; one that cannot be judged does."""
        path = str(self.update_state)
        if not os.path.lexists(path) or self._own_update_state():
            return None
        try:
            spec = importlib.util.spec_from_file_location(
                "_genesis_update_state_guard",
                os.path.join(_SCRIPT_DIR, "lib", "update_state_guard.py"),
            )
            if spec is None or spec.loader is None:
                raise ImportError("update_state_guard.py cannot be loaded")
            guard = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(guard)
            verdict, reason = guard.verdict(path, str(self.root))
            if verdict == guard.SAFE:
                return None
            return guard.message(path, verdict, reason)
        except Exception as exc:  # noqa: BLE001 - any failure to decide refuses
            return (
                f"{path} could not be checked ({exc}); it is kept. Finish that update with "
                "scripts/update.sh --post-merge (it refuses a half-written tree; on `live`, "
                "scripts/deploy_candidates repair-move puts such a tree back), or Dismiss it "
                "on the dashboard's update card."
            )

    def _own_update_state(self) -> bool:
        """Is update_state.json the in-flight row of the update.sh running this rebuild?

        On `live`, update.sh writes its "merging" row after the stop, then runs the
        rebuild in its merge slot, handing over update.lock and naming its own pid
        in DEPLOY_CANDIDATES_OWN_STATE_PID. That row is the caller's restart guard
        for the move about to happen: neither a refusal nor a leftover to retire.
        It counts as the caller's only when this run holds update.lock through the
        handed-over fd, the named pid is this process's parent, and the file records
        that pid, phase "merging", from a plain run. Anything else is judged by the
        shared rule."""
        named = self.env.get(OWN_STATE_PID, "")
        if not (self._update_lock_held and named.isdigit() and int(named) == os.getppid()):
            return False
        try:
            with open(self.update_state, encoding="utf-8") as fh:
                state = json.load(fh)
        except (OSError, ValueError, RecursionError):
            return False
        return (
            isinstance(state, dict)
            and state.get("phase") == "merging"
            and state.get("post_merge") is False
            and type(state.get("pid")) is int
            and state["pid"] == int(named)
        )

    def record_move(self, to: str, phase: str, *, before: bool) -> bool:
        """Record how far the move got as ``live_move``, so every crash-recovery
        reader (update_state_guard.py, the boot repair) sees it for as long as
        the row lives. Called by update.sh (it names its pid): into the caller's
        own row (#3492), every other key kept, while that row is still the run's
        own, checked at each write. A hand run (no named caller, the Guardian's
        drop included): into a row of its own, written at the first record point
        with a rollback tag at the source head (_write_hand_row), and removed
        once git refused cleanly ("clean") or by clear_hand_row after the move.
        Before the move the write is durable (temp file fsynced, renamed,
        directory fsynced) and a failure refuses: nothing has moved. After it, a
        plain replace whose failure only warns. True when the record was written."""
        path = self.update_state
        try:
            if not self.env.get(OWN_STATE_PID):
                if self._hand_tag is None:
                    if not before:
                        return False
                    self._write_hand_row(to, phase)
                    return True
                if phase == "clean":
                    # git refused and wrote nothing: there is nothing to recover.
                    self.clear_hand_row()
                    return True
            elif not self._own_update_state():
                raise OSError("it is no longer the calling update's own row")
            with open(path, encoding="utf-8") as fh:
                state = json.load(fh)
            state["live_move"] = {"to": to, "phase": phase}
            _replace_json(path, state, durable=before)
            return True
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
            if before:
                raise Refusal(f"cannot record the move in {path} ({exc}); nothing moved") from exc
            out(
                f"  WARNING: the move's record ({phase}, toward {to[:12]}) could not be "
                f"written to {path}: {exc}"
            )
            return False

    def _write_hand_row(self, to: str, phase: str) -> None:
        """A hand move's own row: shaped as update.sh's "merging" row with the
        live move record, so the shared rule and the boot repair judge it as they
        judge an interrupted update. Only reached under update.lock, after
        every refusal and the move's before_write, which retired a harmless row;
        a row still standing here is another run's and refuses. The tag pins the
        source head (the move's rollback point) so git keeps it."""
        path = self.update_state
        if os.path.lexists(path):
            raise OSError(f"{path} already exists (another run's row)")
        head = self.resolve("HEAD")
        if not head:
            raise OSError("HEAD cannot be resolved")
        self._prune_hand_tags()
        now = datetime.datetime.now(datetime.UTC)
        tag = f"{HAND_TAG_PREFIX}{now.strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}"
        made = self.git("tag", tag, head, check=False)
        if made.returncode != 0:
            raise OSError(f"cannot create the rollback tag {tag}: {made.stderr.strip()}")
        ref = self.git("symbolic-ref", "-q", "HEAD", check=False).stdout.strip()
        row = {
            "phase": "merging",
            "writer": "deploy_candidates",
            "pid": os.getpid(),
            "post_merge": False,
            "started_at": now.isoformat(timespec="seconds"),
            "original_branch": ref.removeprefix("refs/heads/") if ref else "",
            "rollback_tag": tag,
            "own_head": head,
            "repo": os.path.realpath(self.root),
            "live_move": {"to": to, "phase": phase},
        }
        try:
            _replace_json(path, row, durable=True)
        except BaseException:
            # Keep the tag when the row landed and only a later fsync failed:
            # the row names it, and a missing tag would make it unjudgeable.
            if not os.path.lexists(path):
                self.git("tag", "-d", tag, check=False)
            raise
        self._hand_tag = tag

    def clear_hand_row(self) -> None:
        """Remove this run's own row and its rollback tag once nothing is left to
        recover. Called right after the move's hook sync and before any
        confirmation reads the state (drop confirms through _move_refusals). A
        failure only warns: the row then reads SAFE at the target (the shared
        rule's hand-move case), and the next move retires it."""
        tag, self._hand_tag = self._hand_tag, None
        if tag is None:
            return
        try:
            with open(self.update_state, encoding="utf-8") as fh:
                state = json.load(fh)
            if isinstance(state, dict) and state.get("rollback_tag") == tag:
                os.unlink(self.update_state)
        except FileNotFoundError:
            pass  # already gone: only its tag is left to drop
        except (OSError, ValueError, RecursionError) as exc:
            out(f"  WARNING: the move's own record could not be removed ({exc}); the next move retires it.")
            return
        self.git("tag", "-d", tag, check=False)

    def _prune_hand_tags(self) -> None:
        """Delete rollback tags of earlier hand moves whose row is gone (a kill
        between the tag and the row, or a row another run retired or replaced).
        Called only from _write_hand_row, under update.lock and once it found no
        row standing, so no row can name any of them: a standing row from a
        killed move refuses the move earlier (_move_refusals), keeping its tag."""
        listed = self.git("tag", "-l", f"{HAND_TAG_PREFIX}*", check=False).stdout.split()
        for tag in listed:
            self.git("tag", "-d", tag, check=False)

    def _retire_harmless_update_state(self) -> bool:
        """Remove an update_state.json that guards nothing, before a move.

        Called under update.lock as the move's before_write (under the checkout
        lock, after its re-check; drop's just before the manifest write), once every
        refusal that says nothing changed has passed, so the file is a
        leftover the shared rule calls safe (it sits at its rollback tag). The move
        is about to take HEAD off that tag, after which the same file would read as
        guarding merged code it never merged: keeping it would turn a harmless
        leftover into a false restart guard. A file the rule cannot clear again
        here is left alone; a file it clears but this cannot remove refuses.
        True when it removed one."""
        path = str(self.update_state)
        if (
            not os.path.lexists(path)
            or self._own_update_state()
            or self._update_state_refusal() is not None
        ):
            return False
        try:
            os.unlink(path)
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise Refusal(
                f"{path} guards nothing but could not be removed before the move ({exc}); "
                "remove it, then run this again."
            ) from exc

    def _move_refusals(self, source: plan.Source | None = None) -> list[str]:
        """Every reason the checkout must not move now, in the order rebuild and
        drop check them, WITHOUT raising: rebuild and drop refuse on the first,
        and status reports them all, so status never predicts a rebuild that
        would refuse. The checkout is judged from ``source`` (a move's baseline),
        or from a fresh read (status)."""
        reasons: list[str] = []
        state_refusal = self._update_state_refusal()
        if state_refusal:
            reasons.append(state_refusal)
        source = plan.read_source(self) if source is None else source
        branch = (source.branch_ref or "").removeprefix("refs/heads/") or None
        if branch not in (LIVE_BRANCH, BASE_BRANCH):
            reasons.append(
                f"{self.root} is on {branch or 'a detached HEAD'}; `live` is built from main or `live`."
            )
        elsewhere = source.elsewhere
        if elsewhere:
            reasons.append(
                f"`live` is checked out in another worktree ({elsewhere}); moving it would change the files under "
                "that worktree. Switch that worktree to another branch first."
            )
        dirty = source.dirty
        if dirty:
            reasons.append(
                f"{self.root} has uncommitted tracked changes; a rebuild never stashes or discards them. "
                "Commit them on a branch cut from origin/main (never from `live`: `add` refuses a "
                "branch carrying rebuild merges), then `add` it, or set them aside, and retry:\n"
                + "\n".join("  " + ln for ln in dirty)
            )
        return reasons

    def live_set(self, base: str, data: dict | None) -> tuple[str | None, list[tuple[str, str]]]:
        """What `live` runs now: (the commit its rebuild merges sit on, [(branch,
        head)]), or (None, []) when there is no `live`. A candidate counts when a
        rebuild merge names it, OR when its pinned head is reachable from `live`
        without being in that base (a hand-edited manifest can list one an
        earlier candidate carries: no merge names it, yet its code is live).
        Listed candidates
        come in manifest order; a merged branch the manifest no longer lists
        follows, since its code is live too. drop and status both read this."""
        live_base, merged = self.live_chain(base)
        if live_base is None:
            return None, []
        tip = self.resolve(LIVE_REF)
        named = dict(merged)
        result: list[tuple[str, str]] = []
        for c in (data or {}).get("candidates", []):
            b, h = c["branch"], c["verified_head"]
            if b in named:
                result.append((b, named[b]))
            elif (
                self.resolve(h) and self.is_ancestor(h, tip) and not self.is_ancestor(h, live_base)
            ):
                result.append((b, h))
        listed = {b for b, _ in result}
        result += [(b, h) for b, h in merged if b not in listed]
        return live_base, result

    def _attributed_plan(
        self,
        base: str,
        cands: list[tuple[str, str]],
        rebuild_id: str,
        sticky: dict[str, str],
        data: dict,
    ) -> core.Plan:
        """build_plan, then hook ownership: a candidate that changes a hook path
        another merged candidate also changes, or that lacks a current approval,
        or whose hook origin/main has changed since it was cut, is EXCLUDED by
        name (like a conflict) and the plan is built again. Each pass excludes at
        least one more merged candidate, so it ends. rebuild, drop and status all
        plan through here, so status never predicts what a rebuild would not do,
        and a drop never leaves a hook whose approval it just removed."""
        approval = {c["branch"]: c for c in data["candidates"] if gate.hooks_approved(c)}
        sticky = dict(sticky)
        while True:
            p = plan.build_plan(self, base, cands, rebuild_id, sticky=sticky)
            approved = {
                b for b, h in p.merged if b in approval and approval[b]["verified_head"] == h
            }
            unowned = gate.hook_ownership_failures(self, base, p.tip, dict(p.merged), approved)
            if not unowned:
                return p
            sticky.update(unowned)

    def _refuse_blockers(self, tip: str, what: str) -> None:
        blockers = plan.move_blockers(self, tip)
        if blockers:
            raise Refusal(
                f"the checkout cannot move to {tip[:12]}: files are in the way. Nothing changed ({what}). "
                "Move these aside, then retry:\n" + "\n".join("  " + b for b in blockers)
            )

    @staticmethod
    def _print_plan(p: core.Plan, retired: list[str] | None = None, pinned: bool = False) -> None:
        out(f"  base: {p.base[:12]} (--to)" if pinned else f"  base: origin/main {p.base[:12]}")
        for b, head in p.merged:
            out(f"  live:     {b} ({head[:12]})")
        for b in p.contained:
            out(f"  contained: {b} — already in origin/main; nothing to merge")
        for b, reason in p.excluded.items():
            out(f"  EXCLUDED: {b} — {reason}")
        for b in retired or []:
            out(f"  retiring: {b}")

    # ── commands ─────────────────────────────────────────────────────────
    def cmd_list(self, as_json: bool = False, move_refusals: bool = False) -> int:
        if as_json:
            seen = self.observe()
            if move_refusals:
                seen.update(self.observe_moves())
                seen["drop_preview"] = self._drop_preview(seen)
            out(json.dumps(seen, sort_keys=True))
            return 0
        data = self.store.load()
        if data is None:
            out(f"No deploy manifest ({self.store.path}): nothing is meant to be live.")
            return 0
        if not data["candidates"]:
            out("The deploy manifest lists no candidates.")
            return 0
        for i, c in enumerate(data["candidates"], 1):
            pr = f"PR #{c['pr']}" if c["pr"] is not None else "no PR"
            ha = c["hook_approval"]
            hooks = f"  hooks approved by {ha['approved_by']} ({ha['approved_at']})" if ha else ""
            out(
                f"{i}. {c['branch']}  {pr}  owner {c['owner_session']}  added {c['added_at']}  "
                f"pinned at {c['verified_head'][:12]}{hooks}"
            )
        return 0

    def observe(self) -> dict:
        """`list --json`: what the manifest lists and what `live` holds, for
        deploy health (which may not read the manifest itself). Offline and
        read-only: no gh, no serving read, no lock. A manifest naming another
        repository is "foreign" (the predicate's `other`), not an error."""
        try:
            data, state, reason = self.store.load(), "ok", None
        except manifest.ForeignManifest as exc:
            data, state, reason = None, "foreign", str(exc)
        except Refusal as exc:
            data, state, reason = None, "error", str(exc)
        if data is None and state == "ok":
            state = "absent"
        # git failing outright here raises Unknown: the command exits 1, which the
        # collector reads as "no answer", never as an empty manifest.
        base = self.resolve(BASE_REF)
        head = self.resolve("HEAD")
        listed = [
            {
                "branch": c["branch"],
                "head": c["verified_head"],
                # The checkout already has this head (origin/main carried it, or a
                # rebuild merged it): judged against HEAD, never origin/main, which
                # can contain a candidate the checkout has not pulled or rebuilt.
                "in_checkout": bool(head and self.resolve(c["verified_head"]))
                and self.is_ancestor(c["verified_head"], head),
                # The PR the candidate came from (None when added without one), for
                # the dashboard's deployed-state card; readers that check only the
                # keys they use are unaffected.
                "pr": c["pr"],
            }
            for c in (data or {}).get("candidates", [])
        ]
        live: dict = {"tip": None, "holds": None, "reason": None}
        try:
            live["tip"] = self.resolve(LIVE_REF)
            if not base:
                live["reason"] = "origin/main does not resolve"
            else:
                _, held = self.live_set(base, data)
                live["holds"] = [{"branch": b, "head": h} for b, h in held]
        except (Refusal, Unknown) as exc:
            live["reason"] = str(exc)
        return {
            "version": 1,
            "manifest": {"state": state, "reason": reason},
            "base": base,
            "listed": listed,
            "live": live,
        }

    def observe_moves(self) -> dict:
        """`list --json --move-refusals`, for the Guardian's drop (#2978): the
        checkout drop would judge and every reason it would refuse to move it,
        from the one function drop refuses with. Lockless, like observe(). A
        read that fails is a reason, never an empty list. drop also
        refuses a `live` holding foreign commits (refuse_foreign, against the
        local origin/main it walks from), so that is a reason here too, as in
        status."""
        try:
            source = plan.read_source(self)
            refusals = self._move_refusals(source)
            base = self.resolve(BASE_REF)
            if not base:
                refusals.append(f"{BASE_REF} does not resolve.")
            else:
                foreign = self.foreign_commits(base)
                if foreign:
                    refusals.append(
                        "`live` holds commits that are neither a rebuild merge nor a candidate's: "
                        + ", ".join(c[:12] for c in foreign)
                    )
            return {
                "checkout": {"branch_ref": source.branch_ref, "head": source.head},
                "move_refusals": refusals,
            }
        except (Refusal, Unknown) as exc:
            return {"checkout": None, "move_refusals": [f"could not judge: {exc}"]}

    def _drop_preview(self, seen: dict) -> dict | None:
        """What a drop of the newest candidate `live` holds would take out of
        `live`, from that drop's own plan, so an approval can name every one:
        {"branch", "leaving"} (sorted), or None when it cannot be planned. The
        newest is the last held candidate the manifest lists, as the Guardian
        picks it. Lockless, like status: it writes only unreachable objects."""
        listed = {r["branch"] for r in seen["listed"]}
        held = [h["branch"] for h in seen["live"]["holds"] or () if h["branch"] in listed]
        try:
            data = self.store.load()
            if not held or data is None:
                return None
            _, p = self._drop_plan(held[-1], data)
        except (Refusal, Unknown, OSError):
            return None
        return {"branch": held[-1], "leaving": sorted(b for b in p.excluded if b != held[-1])}

    def _drop_plan(self, branch: str, data: dict) -> tuple[str, core.Plan]:
        """(the base `live` is on, the plan of `live` without ``branch``): what
        an on-`live` drop moves to, and what the list's drop_preview reports."""
        walk_base = self.resolve(BASE_REF)
        if not walk_base:
            raise Refusal(f"{BASE_REF} does not resolve.")
        self.refuse_foreign(walk_base)
        live_base, live_now = self.live_set(walk_base, data)
        if live_base is None:
            raise Refusal("`live` does not exist; nothing to rebuild.")
        # Subtract-only by construction: a candidate still live that shares the
        # dropped one's unmerged commits would carry them straight back, so it
        # goes out with it, by name. A rebuild never leaves such a pair live, but
        # live_set also counts a listed candidate whose code an earlier one
        # carries (a hand-edited manifest), and drop must not trust how `live`
        # was built.
        remaining = [(b, h) for b, h in live_now if b != branch]
        dropped_head = dict(live_now).get(branch)
        sticky: dict[str, str] = {}
        if dropped_head:
            for b in plan.shared_with(
                self, live_base, {branch: dropped_head, **dict(remaining)}
            ).get(branch, []):
                sticky[b] = f"shares dropped {branch}'s unmerged commits; drop it too"
        rebuild_id = core.now().strftime("%Y%m%dT%H%M%SZ")
        # Planned like a rebuild: every hook the remaining candidates change
        # needs its one approved owner among them (the dropped one's approval is gone).
        kept = {**data, "candidates": [c for c in data["candidates"] if c["branch"] != branch]}
        return live_base, self._attributed_plan(live_base, remaining, rebuild_id, sticky, kept)

    def cmd_add(
        self, branch: str, owner: str, pr: int | None, approve_hooks: str | None = None
    ) -> int:
        self.require_update_lock()
        if not core.valid_candidate_name(branch):
            raise Refusal(
                f"{branch!r} cannot be a candidate (not a branch name, or `live`/`main`/under them)."
            )
        owner = owner.strip()
        if not owner:
            raise Refusal("--owner is empty: name the session or person who owns this candidate.")
        if pr is not None and pr <= 0:
            raise Refusal(f"--pr {pr} is not a PR number.")
        if approve_hooks is not None:
            approve_hooks = approve_hooks.strip()
            if not approve_hooks:
                raise Refusal(
                    "--approve-hooks is empty: name who approved this head's hook changes."
                )
        self.store.load()  # a malformed or foreign manifest refuses before anything else
        base = self.resolve(BASE_REF)
        if not base:
            raise Refusal(f"{BASE_REF} does not resolve; fetch origin first.")
        fails = gate.readiness_failures(self, base)
        if fails:
            raise Refusal(
                "this install is not ready to run candidates on `live`:\n  - "
                + "\n  - ".join(fails)
            )
        head = self.resolve(f"refs/heads/{branch}")
        if not head:
            raise Refusal(f"there is no local branch {branch}.")
        stamp = core.now().strftime("%Y-%m-%dT%H:%M:%SZ")
        approval = None
        if approve_hooks is not None:
            if not any(p.startswith(gate.HOOK_DIRS) for p in gate.changed_paths(self, base, head)):
                raise Refusal(
                    f"{branch} changes no git or Claude Code hook at {head[:12]}: there is nothing "
                    "for --approve-hooks to approve. Add it without the flag."
                )
            approval = {"head": head, "approved_by": approve_hooks, "approved_at": stamp}
        # A re-add replaces the entry whole (added_at aside): without the flag
        # it carries no approval, so an approval never outlives the head it named.
        cand = {
            "branch": branch,
            "pr": pr,
            "owner_session": owner,
            "added_at": stamp,
            "verified_head": head,
            "hook_approval": approval,
        }
        why = gate.gate_failure(self, base, cand)
        if why:
            raise Refusal(f"{branch} cannot go live: {why}")
        listed = {
            c["branch"]: c["verified_head"]
            for c in (self.store.load() or {}).get("candidates", [])
            if c["branch"] != branch
        }
        sharing = plan.shared_with(self, base, {branch: head, **listed}).get(branch, [])
        if sharing:
            # The remedy depends on how the two relate: one stacked on the other
            # (one head contains the other), or both cut from a third branch.
            carriers = [b for b in sharing if self.is_ancestor(head, listed[b])]
            stacked_on = [b for b in sharing if self.is_ancestor(listed[b], head)]
            if carriers:
                remedy = (
                    f"{', '.join(carriers)}, already listed, carries {branch}'s commits: there is "
                    f"nothing to add (to list {branch} instead, drop {', '.join(carriers)} first)."
                )
            elif len(stacked_on) == len(sharing):
                remedy = f"A stack goes in as its top branch: drop {', '.join(sharing)}, then add {branch}."
            else:
                remedy = (
                    f"They were cut from one branch that is not in origin/main. If that branch has "
                    f"merged, rebase {branch} onto a freshly fetched origin/main (`git fetch origin "
                    "main`); otherwise combine them on one branch."
                )
            raise Refusal(
                f"{branch} shares unmerged commits with {', '.join(sharing)}: two candidates may "
                f"not (git cannot say whose code a shared commit is). {remedy}"
            )
        result = {}

        def change(data: dict | None) -> dict:
            data = data or {
                "version": manifest.MANIFEST_VERSION,
                "repo": self.common_dir(),
                "candidates": [],
            }
            for i, c in enumerate(data["candidates"]):
                if c["branch"] == branch:
                    moved = c["verified_head"] != head
                    c.update({k: v for k, v in cand.items() if k != "added_at"})
                    if moved:
                        # Manifest order is pin order: a new head goes last, so
                        # the last listed candidate is the newest code, the one
                        # the Guardian drops first (#2978). A same-head re-add
                        # keeps its place.
                        data["candidates"].append(data["candidates"].pop(i))
                    result["kind"] = "re-verified"
                    return data
            data["candidates"].append(cand)
            result["kind"] = "added"
            return data

        self.store.update(change)
        out(f"{branch} {result['kind']} at {head[:12]} ({self.store.path}).")
        if approval:
            out(f"  Its hook changes run on `live`, approved by {approve_hooks}.")
        out("Next: scripts/deploy_candidates rebuild")
        return 0

    def _off_live_hook_refusal(self, branch: str, data: dict) -> str | None:
        """Why dropping ``branch`` while the checkout is off `live` must wait,
        or None. .git/hooks is shared by every checkout and worktree, so a git
        hook the candidate installed on `live` keeps running here, and nothing
        reviewed says what should replace it: this checkout may be a feature
        branch, and `live` without the candidate is not built. A drop made on
        `live` rebuilds without it and restores its hooks, so send it there. A
        candidate `live` does not hold, or one that changes no git hook,
        installed nothing and drops here."""
        base = self.resolve(BASE_REF)
        if not base:
            # Which head `live` holds cannot be read: only an approved hook
            # candidate can have installed one.
            entry = next(c for c in data["candidates"] if c["branch"] == branch)
            if not (self.resolve(LIVE_REF) and entry.get("hook_approval")):
                return None
        else:
            # The head `live` HOLDS, which a re-add may since have re-pinned.
            held = dict(self.live_set(base, data)[1]).get(branch)
            if not held or self.is_ancestor(held, base):
                return None
            changed = gate.changed_paths(self, base, held)
            if gate.SYNC_HOOKS not in changed:
                # Only listed names go into .git/hooks; the other files under
                # scripts/hooks are Claude Code hooks, run from the checkout.
                try:
                    listed = set(gate.sync_hook_names(self.show(LIVE_REF, gate.SYNC_HOOKS) or ""))
                except Refusal:
                    listed = None  # unknown: treat every hook path as installed
                if not any(
                    p.count("/") == 2 and (listed is None or p.split("/", 2)[2] in listed)
                    for p in changed
                    if p.startswith("scripts/hooks/")
                ):
                    return None
        return (
            f"{branch} is in `live` and changes git hooks, which stay installed for every "
            "checkout after this one leaves `live`. Run git switch live, then "
            f"scripts/deploy_candidates drop {branch}: that drop restores its hooks (if it "
            f"refuses, drop {branch} --no-rebuild there and rebuild once the cause is fixed; "
            "fetch origin first if origin/main does not resolve). Nothing changed."
        )

    def cmd_drop(
        self,
        branch: str,
        no_rebuild: bool,
        expect: tuple[str, str] | None = None,
        candidate: str | None = None,
        restart: bool = False,
        leaving: list[str] | None = None,
    ) -> int:
        """``candidate`` (--expect-candidate), ``restart`` (--restart-server)
        and ``leaving`` (--expect-leaving): the Guardian's drop (#4911); main()
        lets them through only on `live` with ``expect`` set."""
        self.require_update_lock()
        source = self._expected_source(expect)
        # No manifest: nothing to drop, and the manifest is not created.
        data = self.store.load()
        if data is None:
            raise Refusal(
                f"{branch} is not a candidate: there is no deploy manifest ({self.store.path})."
            )
        if not any(c["branch"] == branch for c in data["candidates"]):
            raise Refusal(f"{branch} is not a candidate in {self.store.path}.")
        pinned = None if candidate is None else (self.resolve(candidate) or candidate)
        self._refuse_repin(branch, pinned, data)

        def remove(d: dict | None) -> dict | None:
            if d is None:
                if pinned is not None:  # the guarded drop moves only with its pin read
                    raise Refusal(
                        f"the deploy manifest is gone ({self.store.path}): {branch}'s pin "
                        "cannot be checked; nothing changed."
                    )
                return None
            self._refuse_repin(branch, pinned, d)  # the manifest as it is written
            if pinned is not None and d != data:  # `live` is planned from `data`
                raise Refusal(
                    f"the deploy manifest changed since the drop read it ({self.store.path}): "
                    "`live` would not match it; nothing changed."
                )
            keep = [c for c in d["candidates"] if c["branch"] != branch]
            return None if len(keep) == len(d["candidates"]) else {**d, "candidates": keep}

        on_live = source.branch_ref == LIVE_REF
        if not on_live or no_rebuild:
            refusal = None if on_live else self._off_live_hook_refusal(branch, data)
            if refusal:
                raise Refusal(refusal)
            # Decided on `source`: the manifest changes only while the branch,
            # HEAD and `live` still hold (it never touches the working tree).
            plan.refuse_moved_source(self, source, "nothing changed", plan.REF_FIELDS)
            after = self.store.update(remove)
            out(f"{branch} dropped from {self.store.path}.")
            core.after_move(
                f"{branch} WAS dropped from the manifest",
                "checking which candidates share its commits",
                lambda: self._warn_shared(branch, data, after),
            )
            out(
                "The checkout is not rebuilt"
                + (" (--no-rebuild)." if no_rebuild else " (it is not on `live`).")
            )
            return 0
        # On `live`: subtract-only, offline. Every refusal comes before the manifest
        # changes, so a drop that cannot take the code out never reports it gone.
        self._move_preflight(need_manifest=True, source=source)
        live_base, p = self._drop_plan(branch, data)
        out(
            f"deploy_candidates drop {branch} (on the base `live` is on, {live_base[:12]}; nothing fetched)"
        )
        self._print_plan(p)
        gone = sorted(b for b in p.excluded if b != branch)
        if leaving is not None and gone != sorted(set(leaving)):
            raise Refusal(
                f"this drop would also take out of `live`: {', '.join(gone) or 'nothing else'}, "
                f"not {', '.join(sorted(set(leaving))) or 'nothing else'} as approved "
                "(--expect-leaving); nothing changed."
            )
        self._refuse_blockers(p.tip, "the manifest still lists " + branch)
        saved: list[dict | None] = []
        retired: list[bool] = []

        def save() -> None:  # under the checkout lock, after the move's last re-check
            # Before the manifest write (#5007): a removal that refuses leaves the
            # manifest as it was, never a half-drop.
            retired.append(self._retire_harmless_update_state())
            saved.append(self.store.update(remove))
            out(f"  {branch} dropped from {self.store.path}.")

        try:
            moved = plan.move_checkout(self, p, source, save)
        except Refusal as exc:
            if not saved:
                removed = (
                    "; a harmless update_state.json leftover was removed"
                    if any(retired)
                    else ""
                )
                raise Refusal(
                    f"{exc}\nThe manifest is unchanged: this drop wrote nothing to it and `live` "
                    f"did not move{removed}."
                ) from exc
            raise Refusal(
                f"{exc}\nThe manifest change WAS saved ({branch} is no longer a candidate), but `live` still "
                "runs it: fix the above, then run scripts/deploy_candidates rebuild."
            ) from exc
        after = saved[0]
        state = f"{branch} WAS dropped from the manifest and from `live`"
        if moved.files:
            # A dropped candidate's approved git hook is still installed; put
            # back what `live` now holds (drop is the repair path for a hook
            # that blocks every session).
            self._sync_moved_hooks(state, moved.before, moved.at)
        # Before the confirmation below, which reads the state through
        # _move_refusals: the drop's own record would refuse its own confirm.
        self.clear_hand_row()
        core.after_move(
            state,
            "checking which candidates share its commits",
            lambda: self._warn_shared(branch, data, after),
        )
        if gone:
            out(
                "  NOTE: "
                + ", ".join(gone)
                + " left `live` with it and come back at the next rebuild "
                "unless their own reason still holds: drop them too to keep that code out."
            )
        if pinned is None:
            _restart_advice(moved)
            return 0
        if restart:
            # serving_commit.py cannot name the boot commit of a start in the
            # second HEAD moved, and a down server starts with no stop phase.
            # Before the confirmation: nothing locks out a session switching the
            # checkout, so the confirmation stays the last look before the queue.
            time.sleep(1.01 - time.time() % 1)
        try:
            seen, still_in = self._unconfirmed_drop(branch, moved)
        except (Refusal, Unknown) as exc:  # past the save: never "nothing changed"
            seen, still_in = [f"the engine's own view could not be read ({exc})"], None
        if seen:
            if still_in is False:  # rebuild re-fetches origin/main: not the remedy here
                _restart_advice(moved)
            raise Refusal(
                f"the drop of {branch} could not be confirmed: " + "; ".join(seen) + ". The "
                f"manifest change WAS saved ({branch} is no longer a candidate) and the restart "
                "was not queued: "
                + {
                    True: "fix the above, then run scripts/deploy_candidates rebuild.",
                    None: "if `scripts/deploy_candidates list --json --move-refusals` still "
                    f"shows {branch} listed or held, run scripts/deploy_candidates rebuild; "
                    "otherwise only the restart is missing.",
                    False: f"the drop itself is done ({branch} is out of `live`); fix the above, "
                    "then take the restart step printed above.",
                }[still_in]
            )
        out(f"  confirmed: {branch} is out of the manifest and `live`, at {moved.at[:12]}.")
        if not restart:
            _restart_advice(moved)
            return 0
        return self._queue_server_restart()

    def _refuse_repin(self, branch: str, pinned: str | None, data: dict) -> None:
        """The Guardian drops the head the owner approved, never a later pin."""
        if pinned is None:
            return
        entry = next((c for c in data["candidates"] if c["branch"] == branch), None)
        if entry is None or entry["verified_head"] != pinned:
            now = entry["verified_head"][:12] if entry else "nothing (it is no longer listed)"
            raise Refusal(
                f"the manifest pins {branch} at {now}, not {pinned[:12]} (--expect-candidate): "
                "it changed since that was read; nothing changed."
            )

    def _unconfirmed_drop(self, branch: str, moved: plan.Move) -> tuple[list[str], bool | None]:
        """What the engine's own view shows that contradicts a finished drop:
        empty when ``branch`` is neither listed nor held by `live`, the
        checkout is on `live` at the commit the move left (``moved.at``), and
        nothing would refuse a move. Second: whether ``branch`` may still be
        listed or held (None: what `live` holds could not be read). The hook
        restore and sync are not covered: their failure stays a WARNING."""
        seen = self.observe()
        seen.update(self.observe_moves())
        live = seen["live"]
        problems = []
        still_in: bool | None = False
        if seen["manifest"]["state"] != "ok":  # an unread manifest lists nothing
            problems.append(
                f"the manifest could not be read ({seen['manifest']['reason'] or 'it is gone'})"
            )
            still_in = None
        if any(c["branch"] == branch for c in seen["listed"]):
            problems.append(f"the manifest still lists {branch}")
            still_in = True
        if live["holds"] is None:
            problems.append(f"what `live` holds could not be read ({live['reason']})")
            still_in = still_in or None
        elif any(h["branch"] == branch for h in live["holds"]):
            problems.append(f"`live` still holds {branch}")
            still_in = True
        want = {"branch_ref": LIVE_REF, "head": moved.at}
        if moved.head_left or moved.head_unknown or seen["checkout"] != want:
            got = seen["checkout"] or {}
            problems.append(
                f"the checkout is on {got.get('branch_ref') or 'an unknown or detached HEAD'} at "
                f"{(got.get('head') or 'nothing')[:12]}, not `live` at {moved.at[:12]}"
            )
        problems += seen["move_refusals"]
        return problems, still_in

    def _queue_server_restart(self) -> int:
        """Queue genesis-server's restart while update.lock is still held; the
        engine exits right after, so the start (and its boot repair, which may
        wait for the lock) runs with the lock free. A start already in
        progress is left alone: a restart would SIGTERM its boot repair
        (#3492 D2). From python, never the entry: subprocess.run closes every
        fd but 0-2 in the child (close_fds), and the entry's lock fd is
        inheritable. Exit 4 when it was not queued (the read failed, or the
        enqueue failed with an answer), exit 5 when the enqueue got no answer
        and may have been queued: the drop stays done either way."""
        show = _systemctl(self.env, "show", "-p", "ActiveState", gate.SERVER_UNIT)
        state = show.stdout.strip().removeprefix("ActiveState=") if show.returncode == 0 else None
        if state == "activating":
            out("  genesis-server: a start is already in progress; nothing queued.")
            return 0
        if state is not None:
            res = _systemctl(self.env, "restart", "--no-block", gate.SERVER_UNIT)
            if res.returncode == 0:
                out("  genesis-server: restart queued.")
                return 0
            if res.returncode == SYSTEMCTL_NO_ANSWER:
                _err(
                    f"ERROR: the drop is done and confirmed, but {' '.join(res.args)} got no "
                    f"answer within {SYSTEMCTL_TIMEOUT_S} s: the restart may have been queued. "
                    "scripts/deploy_code_only.sh status says whether the server runs the tree "
                    "`live` now holds; restart only if it does not."
                )
                return 5
            show = res
        _err(
            f"ERROR: the drop is done and confirmed, but the genesis-server restart could not be "
            f"queued: {' '.join(show.args)} exited {show.returncode}: "
            f"{(show.stderr or show.stdout).strip() or 'no output'}"
        )
        return 4

    def _warn_shared(self, branch: str, before: dict, after: dict | None) -> None:
        """Name the candidates that share the dropped one's unmerged commits: they
        were kept out of `live` while both were listed, and the next rebuild puts
        them live WITH those commits unless they go too."""
        base = self.resolve(BASE_REF)
        dropped = next((c for c in before["candidates"] if c["branch"] == branch), None)
        if not (base and dropped and after):
            return
        heads = {branch: dropped["verified_head"]}
        heads.update({c["branch"]: c["verified_head"] for c in after["candidates"]})
        for b in plan.shared_with(self, base, heads).get(branch, []):
            out(
                f"  WARNING: {b} shares {branch}'s unmerged commits; the next rebuild puts it live "
                "WITH them (unless its PR has merged: then that rebuild retires it). Drop it too to "
                "keep that code out."
            )

    def cmd_restore_hooks(self, before: str, after: str) -> int:
        """update.sh's rollback on `live` moves the checkout back to its rollback
        tag itself (genesis_rollback_checkout), which restores no git hook. Put
        back each installed hook that is exactly the moved-from version, then
        sync, as a rebuild does after its own move. It runs while
        update_state.json records the unfinished update, so it takes none of the
        move refusals; it changes installed hooks only. Exits 1 when any step
        failed or any installed hook is not HEAD's afterwards (a hand-edited one
        included): update.sh's rollback then reports itself incomplete."""
        self.require_update_lock()
        self.require_main_checkout()
        moved_from, moved_to = self.resolve(before), self.resolve(after)
        if not moved_from or not moved_to:
            raise Refusal(
                f"{before if not moved_from else after} does not resolve; nothing changed."
            )
        head = self.resolve("HEAD")
        if head != moved_to:
            raise Refusal(
                f"HEAD is {(head or 'unresolvable')[:12]}, not {moved_to[:12]}: the checkout is not "
                "where the rollback put it; nothing changed."
            )
        failures = plan.restore_moved_hooks(self, moved_from, moved_to)
        synced = plan.sync_git_hooks(self)
        # sync-hooks.sh exits 0 even when one of its copies failed, so the
        # result is judged too: every hook HEAD lists, installed as HEAD has it.
        failures += [synced] if synced else []
        failures += gate.hook_install_failures(self)
        for why in dict.fromkeys(failures):
            _err(f"ERROR: {why}")
        if failures:
            _err(
                "The installed git hooks are not the ones the rollback's checkout installs; "
                "readiness refuses every rebuild until they are."
            )
        return 1 if failures else 0

    def _sync_moved_hooks(self, state: str, before: str | None, at: str) -> None:
        """A rebuild's or drop's hook steps after its move: past the commit point,
        so any failure is a WARNING (the next rebuild's readiness refuses until
        the installed hooks are HEAD's)."""
        for what, step in (
            ("restoring moved git hooks", lambda: plan.restore_moved_hooks(self, before, at)),
            ("syncing the git hooks", lambda: plan.sync_git_hooks(self)),
        ):
            failed = core.after_move(state, what, step)
            for why in [failed] if isinstance(failed, str) else failed or []:
                out(f"  WARNING: {state}, but {what} failed: {why}")

    def cmd_live_shaped(self, commit: str) -> int:
        """Whether ``commit`` is what a rebuild makes: a commit on origin/main's
        history with only rebuild merges of candidates on top. Prints the commit
        those merges sit on (the base `live` was built on) and exits 0; exits 1
        naming why not. Reads git only: no lock, no manifest, no state."""
        tip = self.resolve(commit)
        main_ref = self.resolve(BASE_REF)
        if not tip or not main_ref:
            raise Refusal(f"{commit if not tip else BASE_REF} does not resolve.")
        foreign = self.foreign_commits(main_ref, at=tip)
        if foreign:
            raise Refusal(
                f"{commit} is not a rebuild's tip: {foreign[0][:12]} is neither a rebuild merge "
                "nor a candidate's commit."
            )
        base, _merged = self.live_chain(main_ref, at=tip)
        if not base or not self.is_ancestor(base, main_ref):
            raise Refusal(f"{commit} does not sit on origin/main's history.")
        out(base)
        return 0

    def cmd_rebuild(self, expect: tuple[str, str] | None = None, to: str | None = None) -> int:
        self.require_update_lock()
        source = self._expected_source(expect)
        data = self._move_preflight(need_manifest=True, source=source)
        if to is not None:
            # Before the fetch: a `live` carrying candidates is never moved by --to.
            self._refuse_candidates_present(data)
        rebuild_id = core.now().strftime("%Y%m%dT%H%M%SZ")
        out(f"deploy_candidates rebuild {rebuild_id}")
        ok, why = self.fetch(f"+refs/heads/{BASE_BRANCH}:{BASE_REF}")
        if not ok:
            # The one Unknown `--to` waits on (AM-10); see main()'s waiting().
            raise core.FetchFailed(
                f"{why}; a rebuild never builds on a main it could not fetch. Nothing changed."
            )
        base = self.resolve(BASE_REF)
        if not base:
            raise Refusal(f"{BASE_REF} does not resolve; nothing changed.")
        fetched = base
        if to is not None:
            base = self._pin(fetched, to)
            if base is None:
                return 0
        # Judged against the fetched tip: main commits between a --to target and
        # a `live` ref that is ahead of it are main's, never foreign (D3).
        self.refuse_foreign(fetched)
        fails = gate.readiness_failures(self, base)
        if fails:
            # Only a serving commit that cannot be read now is a wait (AM-7);
            # main() gives it 200 under --to, 1 otherwise.
            only_serving = all(f.startswith(gate.SERVING_UNKNOWN) for f in fails)
            raise (core.Wait if only_serving else Refusal)(
                "this install is not ready to run candidates on `live`; nothing changed:\n  - "
                + "\n  - ".join(fails)
            )
        retire: list[dict] = []
        sticky: dict[str, str] = {}
        for c in data["candidates"]:
            done, why = gate.retirement(self, base, c)
            if done:
                retire.append(c)
                continue
            if why:
                sticky[c["branch"]] = f"merged upstream, not retired: {why}; drop it"
                continue
            reason = gate.gate_failure(self, base, c)
            if reason:
                sticky[c["branch"]] = reason
        held = self._retirements_held(base, data["candidates"], {c["branch"] for c in retire})
        sticky.update(held)
        retire = [c for c in retire if c["branch"] not in held]
        gone = {c["branch"] for c in retire}
        cands = [
            (c["branch"], c["verified_head"]) for c in data["candidates"] if c["branch"] not in gone
        ]
        p = self._attributed_plan(base, cands, rebuild_id, sticky, data)
        self._print_plan(p, sorted(gone), pinned=to is not None)
        self._refuse_blockers(p.tip, "nothing was retired")
        # Retired under the checkout lock, past its refusals (#5007).
        moved = plan.move_checkout(self, p, source, self._retire_harmless_update_state)
        state = f"`live` is at {moved.at[:12]}"
        if moved.files:
            self._sync_moved_hooks(state, moved.before, moved.at)
        # A hand move's own record, done with now (update.sh's row is its own).
        self.clear_hand_row()
        # Past the commit point (`live` has moved): every step below is a
        # WARNING on failure, never a refusal claiming nothing changed.
        if retire:
            core.after_move(state, "saving the retirements", lambda: self._save_retirements(retire))
        core.after_move(
            state, "fast-forwarding local main", lambda: plan.fast_forward_main(self, base)
        )
        _restart_advice(moved)
        return 0

    def _refuse_candidates_present(self, data: dict) -> None:
        """`rebuild --to` moves only a `live` with no candidates: none listed, and
        no rebuild merge on `live`'s tip, which `drop --no-rebuild` leaves behind
        with an empty manifest (AM-9). Merges are found by shape, from the tip
        down, so no base is needed before the fetch. A read git cannot answer
        refuses: whether candidates are there is not known, so nothing moves."""
        names = {c["branch"] for c in data["candidates"]}
        try:
            tip = self.resolve(LIVE_REF)
            while tip:
                parents, committer, msg = self.read_commits([tip])[tip]
                if not self.is_rebuild_merge(parents, committer, msg):
                    break
                names.add(
                    next(
                        (m.group(1) for ln in self.body_lines(msg) if (m := core.CANDIDATE_LINE.match(ln))),
                        "?",
                    )
                )
                tip = parents[0]
        except Unknown as exc:
            raise Refusal(
                f"{exc}; whether `live` carries candidate merges is not known, so nothing changed."
            ) from None
        if names:
            raise Refusal(
                f"{core.CANDIDATES_PRESENT}: {', '.join(sorted(names))}; `rebuild --to` "
                "moves only a `live` with no candidates (drop them, or rebuild without --to). "
                "Nothing changed."
            )

    def _pin(self, fetched: str, to: str) -> str | None:
        """`--to`: the commit to build on, or None when the checkout already holds
        it. The rule is scripts/lib/pin_target.py's, with HEAD as what the
        checkout holds (on a `live` with no rebuild merge, HEAD is its base)."""
        held = self.resolve("HEAD")
        if not held:
            raise Refusal("HEAD does not resolve; nothing changed.")
        pin = _pin_target()

        def run_git(*args: str) -> tuple[int, str]:
            p = self.git(*args, check=False)
            return p.returncode, p.stdout

        try:
            verdict, reason = pin.decide(run_git, fetched, to, held)
        except pin.GitError as exc:
            raise Refusal(f"--to: {exc}; nothing changed.") from None
        if verdict == "noop":
            out(f"  --to: {reason}; nothing to do.")
            return None
        if verdict != "move":
            raise Refusal(f"--to: {reason}; nothing changed.")
        return to

    def _retirements_held(
        self, base: str, candidates: list[dict], retiring: set[str]
    ) -> dict[str, str]:
        """A merged candidate is NOT retired while a listed candidate that stays
        shares its unmerged commits (a squash merge leaves them unmerged):
        retiring it would leave the other alone, and the next rebuild would put
        those commits live with it, reverted upstream or not. It stays listed
        and excluded, and the pair stays out until one is dropped. Only a
        hand-edited manifest gets here; `add` refuses sharers."""
        if not retiring:
            return {}
        shared = plan.shared_with(self, base, {c["branch"]: c["verified_head"] for c in candidates})
        held: dict[str, str] = {}
        for b in sorted(retiring):
            partners = [p for p in shared.get(b, []) if p not in retiring]
            if partners:
                held[b] = (
                    f"merged upstream, not retired: {', '.join(partners)} shares its unmerged "
                    f"commits; drop {b} to let {', '.join(partners)} go live with them, or drop "
                    f"{', '.join(partners)}"
                )
        return held

    def _save_retirements(self, retire: list[dict]) -> None:
        """Retirements are saved only once `live` no longer holds them, and only
        for an entry that is still the one decided on (same branch, PR and
        head), so a concurrent re-add is never undone."""
        if retire:
            decided = {(c["branch"], c["pr"], c["verified_head"]) for c in retire}

            def drop_retired(d: dict | None) -> dict | None:
                if d is None:
                    return None
                keep = [
                    c
                    for c in d["candidates"]
                    if (c["branch"], c["pr"], c["verified_head"]) not in decided
                ]
                return None if len(keep) == len(d["candidates"]) else {**d, "candidates": keep}

            self.store.update(drop_retired)
            for c in retire:
                out(f"  retired: {c['branch']} — PR #{c['pr']} is in origin/main")
                core.after_move(
                    f"{c['branch']} was retired",
                    f"checking what PR #{c['pr']} merged",
                    lambda c=c: self._retirement_notes(c),
                )

    def _retirement_notes(self, c: dict) -> None:
        """What a retired candidate's PR merged, against the commit `live` ran.
        Called past the commit point (through core.after_move): a git error here
        is a warning, never a refusal."""
        # The pinned commit may have been force-pushed off the PR before it
        # merged: then the code that ran on `live` is not what main holds.
        merged_head = gate.pr_data(self, c["pr"]).get("headRefOid")
        if merged_head == c["verified_head"]:
            pass
        elif not isinstance(merged_head, str) or not self.resolve(merged_head):
            # Rewritten elsewhere and never fetched here: say so rather than
            # stay silent in the one case this check exists for.
            out(
                f"    cannot tell whether PR #{c['pr']} merged the pinned commit "
                f"{c['verified_head'][:12]}: its merged head is not in this repository"
            )
        elif not self.is_ancestor(c["verified_head"], merged_head):
            out(
                f"    WARNING: PR #{c['pr']} merged without the pinned commit "
                f"{c['verified_head'][:12]} (its head was rewritten); what ran on "
                "`live` is not what main holds"
            )
        # `live` only ever ran the pinned head; commits the branch gained after
        # it were never live here. Say so, since retirement takes the branch off
        # the manifest.
        tip = self.resolve(f"refs/heads/{c['branch']}")
        if tip and tip != c["verified_head"]:
            n = len(self.rev_list(tip, "--not", c["verified_head"]))
            if n:
                out(
                    f"    {c['branch']} has {n} commit(s) after its pinned head that were "
                    "never live here; if the PR did not carry them into main, add them again"
                )

    def cmd_status(self) -> int:
        try:
            data = self.store.load()
            manifest_error = None
        except Refusal as exc:  # malformed, unreadable, or another repository's
            data, manifest_error = None, str(exc)
        branch = self.current_branch()
        head = self.resolve("HEAD")
        base = self.resolve(BASE_REF)
        serving_sha, serving_why = self.serving()
        served = serving_sha[:12] if serving_sha else f"unknown ({serving_why})"
        out(
            f"checkout: {branch or 'detached'} at {head[:12] if head else '?'}; "
            f"server booted from {served}; "
            f"origin/main (last fetched) {base[:12] if base else '?'}"
        )
        if branch == LIVE_BRANCH and head and head != self.resolve(LIVE_REF):
            out("  WARNING: HEAD is not the tip of `live`.")
        # What RUNS, read from `live` itself and NOT the manifest: a
        # `drop --no-rebuild`, or a hand edit, leaves a candidate merged into
        # `live` that the manifest no longer lists. Named even when the manifest
        # is missing or malformed, so a manifest problem never hides live code.
        # The "running" claim is tied to the server's booted commit — never
        # asserted from the ref alone, which says nothing about what booted.
        listed = {c["branch"] for c in data["candidates"]} if data else set()
        live_merged: dict[str, str] = {}
        if base and self.resolve(LIVE_REF):
            try:
                _, now_live = self.live_set(base, data)
                live_merged = dict(now_live)
            except Refusal as exc:
                out(f"  WARNING: cannot read what `live` holds: {exc}")
        for b, h in live_merged.items():
            if b in listed:
                continue
            running = bool(serving_sha) and self.is_ancestor(h, serving_sha)
            tail = (
                " and the server booted a commit that contains it, so it runs until the next rebuild"
                if running
                else " (the server booted from another commit; the next rebuild removes it from `live`)"
            )
            out(f"{b}  merged into `live` at {h[:12]}, not in the manifest{tail}.")
        if manifest_error is not None:
            out(f"The deploy manifest cannot be read: {manifest_error}")
            return 0
        if data is None:
            out(f"No deploy manifest ({self.store.path}): nothing is meant to be live.")
            return 0
        if not base:
            out("origin/main does not resolve: nothing can be judged.")
            return 0
        try:
            fails = gate.readiness_failures(self, base)
        except Refusal as exc:  # Unknown included: report, never exit on it
            fails = [f"cannot check: {exc}"]
        out("ready: yes" if not fails else "ready: NO\n  - " + "\n  - ".join(fails))
        # What the next rebuild would refuse on, before it changed anything: the
        # same checks rebuild and drop run, so status never predicts a rebuild
        # that would refuse.
        try:
            refusals = self._move_refusals()
            foreign = self.foreign_commits(base)
        except Refusal as exc:
            refusals, foreign = [f"cannot check: {exc}"], []
        if foreign:
            refusals.append(
                "`live` holds commits that are neither a rebuild merge nor a candidate's: "
                + ", ".join(c[:12] for c in foreign)
            )
        if not data["candidates"]:
            if refusals:
                out(
                    "next rebuild would REFUSE (nothing would change):\n  - "
                    + "\n  - ".join(refusals)
                )
            out("The deploy manifest lists no candidates.")
            return 0
        verdict: dict[str, str] = {}
        sticky: dict[str, str] = {}
        retiring: set[str] = set()
        for c in data["candidates"]:
            b = c["branch"]
            try:
                done, why = gate.retirement(self, base, c)
                if done:
                    retiring.add(b)
                    continue
                reason = (
                    f"merged upstream, not retired: {why}"
                    if why
                    else gate.gate_failure(self, base, c)
                )
            except Unknown as exc:
                verdict[b] = f"UNKNOWN ({exc}): the next rebuild refuses until this is readable"
                continue
            except Refusal as exc:  # status reports; it never exits on one candidate
                verdict[b] = f"cannot check ({exc}): the next rebuild refuses on this"
                continue
            if reason:
                sticky[b] = reason
        # The same hold rebuild applies, so status never predicts a retirement
        # the rebuild would withhold.
        try:
            held = self._retirements_held(base, data["candidates"], retiring)
        except Refusal as exc:  # Unknown included
            held = {}
            refusals.append(f"cannot check which retirements would be held: {exc}")
        sticky.update(held)
        for b in retiring - set(held):
            verdict[b] = "retires at the next rebuild (its PR is in origin/main)"
        cands = [
            (c["branch"], c["verified_head"])
            for c in data["candidates"]
            if c["branch"] not in verdict
        ]
        try:
            p = self._attributed_plan(base, cands, "status-dry-run", sticky, data)
            blockers = plan.move_blockers(self, p.tip)
        except Refusal as exc:
            p = core.Plan(base=base, tip=base)
            blockers = []
            refusals.append(f"cannot plan the next rebuild: {exc}")
        if blockers:
            refusals.append("files are in the way of the move: " + ", ".join(blockers))
        if refusals:
            out("next rebuild would REFUSE (nothing would change):\n  - " + "\n  - ".join(refusals))
        for c in data["candidates"]:
            b = c["branch"]
            out(
                f"{b}  {'PR #' + str(c['pr']) if c['pr'] is not None else 'no PR'}  owner {c['owner_session']}"
            )
            if c["hook_approval"]:
                ha = c["hook_approval"]
                out(f"    hooks approved by {ha['approved_by']} at {ha['approved_at']}")
            out(f"    live at {live_merged[b][:12]}" if b in live_merged else "    not in `live`")
            if b in verdict:
                out(f"    next rebuild: {verdict[b]}")
            elif b in p.excluded:
                out(f"    next rebuild: EXCLUDED — {p.excluded[b]}")
            elif b in p.contained:
                out("    next rebuild: contained (already in origin/main)")
            else:
                out("    next rebuild: included")
            cur = self.resolve(f"refs/heads/{b}")
            if cur and self.adds_nothing(base, cur):
                out("    adds nothing beyond origin/main (its change is already there): drop it?")
            if c["pr"] is not None:
                st, why = self.pr_state(c["pr"])
                if st is not None and st["state"] == "OPEN":
                    updated = core.parse_time(str(st.get("updatedAt") or ""))
                    if updated and core.now() - updated > datetime.timedelta(days=STALE_DAYS):
                        out(f"    PR OPEN, stale (no update in {STALE_DAYS} days): keep or drop?")
        return 0

    def adds_nothing(self, base: str, head: str) -> bool:
        """Would merging ``head`` onto ``base`` leave base's files unchanged? A
        HINT for `status` only (a candidate with no PR never retires on its own);
        retirement itself is proven from the PR's merge commit."""
        p = self.git(
            f"--attr-source={base}",
            "merge-tree",
            "--write-tree",
            "--no-messages",
            base,
            head,
            check=False,
        )
        return p.returncode == 0 and p.stdout.splitlines()[0].strip() == self.tree(base)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="deploy_candidates", description="The engine of `live`, the local integration branch."
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("branch")
    a.add_argument("--owner", required=True)
    a.add_argument("--pr", type=int)
    # The ONE approval: the owner said yes, in chat, to running this head's hook
    # changes early. The value records who said it.
    a.add_argument("--approve-hooks", metavar="WHO")
    d = sub.add_parser("drop")
    d.add_argument("branch")
    d.add_argument("--no-rebuild", action="store_true")
    rb = sub.add_parser("rebuild")
    # #5949: build on this commit instead of the fetched tip (spelled in full).
    rb.add_argument("--to", action="append", metavar="COMMIT")
    # update.sh names where it left the checkout (#3492); both or neither.
    for moving in (d, rb):
        moving.add_argument("--expect-branch", metavar="BRANCH")
        moving.add_argument("--expect-head", metavar="COMMIT")
    # The Guardian's drop (#4911): the head it approved, and the restart.
    d.add_argument("--expect-candidate", metavar="COMMIT")
    d.add_argument("--restart-server", action="store_true")
    d.add_argument("--expect-leaving", metavar="JSON")  # the others it takes out, as approved
    ls = sub.add_parser("list")
    # Machine-readable, for deploy health (observe()); the text form is unchanged.
    ls.add_argument("--json", action="store_true")
    # With --json, for the Guardian's drop: the checkout and drop's refusals now.
    ls.add_argument("--move-refusals", action="store_true")
    sub.add_parser("status")
    # For update.sh on `live`: its rollback's hook restore, and the shape check
    # it runs before anything moves.
    r = sub.add_parser("restore-hooks")
    r.add_argument("before")
    r.add_argument("after")
    s = sub.add_parser("live-shaped")
    s.add_argument("commit")
    return p


def main(
    argv: list[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    gh: GhRunner | None = None,
    serving: Callable[[Path], tuple[str | None, str]] | None = None,
    root: Path | None = None,
) -> int:
    env = dict(os.environ if env is None else env)
    # git output is decoded with surrogateescape, so a non-UTF-8 path can reach a
    # message: print it escaped rather than crash on it.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(ValueError, OSError):
                reconfigure(errors="backslashreplace")
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0) if exc.code in (0, None) else 2
    to = getattr(args, "to", None)
    if to is not None:
        # argparse expands an unambiguous abbreviation (--t); --to is a contract
        # a timer parses, so it must be spelled in full.
        tokens = sys.argv[1:] if argv is None else list(argv)
        if not any(t == "--to" or t.startswith("--to=") for t in tokens):
            _err("deploy_candidates: spell --to in full")
            return 2
        if len(to) != 1:
            _err("deploy_candidates: give --to once")
            return 2
        to = to[0].lower()
        if not core.HEX40.fullmatch(to):
            _err("deploy_candidates: --to takes a full 40-character commit id")
            return 2
    expect = (getattr(args, "expect_branch", None), getattr(args, "expect_head", None))
    if (expect[0] is None) != (expect[1] is None):
        _err("deploy_candidates: --expect-branch and --expect-head go together")
        return 2
    if "" in expect:
        _err("deploy_candidates: --expect-branch and --expect-head cannot be empty")
        return 2
    expect = None if expect[0] is None else expect
    candidate = getattr(args, "expect_candidate", None)
    if getattr(args, "restart_server", False) and candidate is None:
        _err("deploy_candidates: --restart-server goes with --expect-candidate")
        return 2
    leaving = getattr(args, "expect_leaving", None)
    if leaving is not None:
        try:
            leaving = json.loads(leaving)
        except (ValueError, RecursionError):  # RecursionError: deeply nested input
            leaving = None
        if candidate is None or not (
            isinstance(leaving, list) and all(isinstance(b, str) for b in leaving)
        ):
            _err("deploy_candidates: --expect-leaving is a JSON list, with --expect-candidate")
            return 2
    if candidate is not None and (
        not candidate or args.no_rebuild or expect is None or expect[0] != LIVE_BRANCH
    ):
        _err(
            "deploy_candidates: --expect-candidate needs --expect-branch live and --expect-head, "
            "and no --no-rebuild"
        )
        return 2
    # The checkout this script lives in. `root` is for tests (scratch
    # repositories); nothing in the environment can point the engine elsewhere.
    engine = Engine(
        Path(root) if root else Path(__file__).resolve().parents[1], env, gh=gh, serving=serving
    )
    def waiting(exc: Exception) -> bool:
        """Under --to, a documented wait exits 200 (#5949): the rebuild's own fetch
        failing, a busy checkout, a serving commit that cannot be read (AM-7).
        Any other fact git could not establish points at the repository, not the
        network, so it refuses, exit 1, which the timer holds and alerts on
        (AM-10). Never once the move has started (the checkout may have changed)."""
        if to is None or getattr(engine, "move_started", False):
            return False
        return isinstance(exc, core.FetchFailed | core.Busy | core.Wait)

    try:
        as_json = args.cmd == "list" and args.json
        engine.place(args.cmd, note=_err if as_json else out)
        if args.cmd == "list":
            if args.move_refusals and not as_json:
                _err("deploy_candidates: --move-refusals goes with --json")
                return 2
            return engine.cmd_list(as_json, args.move_refusals)
        if args.cmd == "status":
            return engine.cmd_status()
        if args.cmd == "add":
            return engine.cmd_add(args.branch, args.owner, args.pr, args.approve_hooks)
        if args.cmd == "drop":
            return engine.cmd_drop(
                args.branch, args.no_rebuild, expect, candidate, args.restart_server, leaving
            )
        if args.cmd == "rebuild":
            return engine.cmd_rebuild(expect, to)
        if args.cmd == "restore-hooks":
            return engine.cmd_restore_hooks(args.before, args.after)
        if args.cmd == "live-shaped":
            return engine.cmd_live_shaped(args.commit)
    except Unknown as exc:
        if to is not None and getattr(engine, "move_started", False):
            _err(f"ERROR: {exc}\nThe checkout move had started: check `git status` before retrying.")
        elif to is not None and not waiting(exc):
            _err(
                f"ERROR: {exc}\nA local read failed, so nothing changed: under --to this is a "
                "refusal, not a wait (the repository needs a look, not a retry)."
            )
        else:
            _err(
                f"ERROR: {exc}\nThis could not be established, so nothing changed; retry once it can be."
            )
        return WAIT_RC if waiting(exc) else 1
    except Refusal as exc:
        _err(f"ERROR: {exc}")
        return WAIT_RC if waiting(exc) else 1
    except Exception as exc:  # noqa: BLE001 - an unexpected failure still exits 1, with the facts
        try:
            tip = engine.resolve(LIVE_REF)
        except Exception:  # noqa: BLE001
            tip = None
        _err(
            f"ERROR: unexpected {type(exc).__name__}: {exc}\n`live` is at "
            f"{tip[:12] if tip else 'an unreadable or missing ref'}; the manifest is "
            f"{engine.store.path}. Check both before retrying."
        )
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
