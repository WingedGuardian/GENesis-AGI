"""Self-update routes — check for updates, view status, trigger update."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from flask import jsonify, request

from genesis.cc.child_env import UPDATE_SHELL_ENV, deny_for, pin_dispatched_env, single_turn_env
from genesis.cc.invoker import _GH_CREDENTIAL_ENV, _assert_no_gh_credentials
from genesis.dashboard._blueprint import blueprint
from genesis.dashboard.update_marker import (
    UpdateLockError,
    clear_dead_marker,
    holding_update_lock,
    release_marker,
)
from genesis.db.connection import connect_sqlite_rw
from genesis.env import genesis_home, read_update_state, update_in_progress
from genesis.observability.deploy_record import row_facts
from genesis.util.systemd import literal_scope_args

logger = logging.getLogger(__name__)

_HOME = Path.home()
_GENESIS_ROOT = _HOME / "genesis"
_UPDATE_SCRIPT = _GENESIS_ROOT / "scripts" / "update.sh"
_DB_PATH = _GENESIS_ROOT / "data" / "genesis.db"
_FAILURE_FILE = _HOME / ".genesis" / "last_update_failure.json"
_LIVE_CHECKOUT_SCRIPT = _GENESIS_ROOT / "scripts" / "lib" / "live_checkout.py"
_MANAGED_UNITS_SCRIPT = _GENESIS_ROOT / "scripts" / "lib" / "managed_units.py"
# The restart-guard rule update.sh, deploy_code_only.sh, bootstrap and the live
# engine share (#3139), from the tree this module ships in.
_STATE_GUARD_SCRIPT = (
    Path(__file__).resolve().parents[4] / "scripts" / "lib" / "update_state_guard.py"
)
_UNIT_DIR = _HOME / ".config" / "systemd" / "user"


def _managed_units_report() -> dict:
    """Which installed systemd units the next update.sh would refuse over.

    Stamp-only (no history scan, so it is cheap enough for a status poll): a unit
    whose genesis-managed stamp no longer matches was edited by hand, and update.sh
    refuses until the change moves into a drop-in or the template is taken. A unit
    from before stamps existed that matches no current template is "unchecked":
    the next update judges it against template history. Run afresh, like
    live_checkout.py, so the copy that answers is the one on disk now.
    """
    try:
        # Local reads only (git ls-tree / show, file hashes); 120 s bounds a
        # request thread against a hung git, as _live_refusal does.
        proc = subprocess.run(
            [sys.executable, "-I", "-S", str(_MANAGED_UNITS_SCRIPT), "check",
             "--repo", str(_GENESIS_ROOT), "--unit-dir", str(_UNIT_DIR),
             "--upto", "HEAD", "--json"],
            capture_output=True, text=True, timeout=120,
        )
        rows = json.loads(proc.stdout) if proc.returncode in (0, 4) else None
    except (OSError, subprocess.SubprocessError, ValueError):
        rows = None
    if not isinstance(rows, list):
        return {"edited": [], "unchecked": [], "error": "could not check the installed systemd units"}
    return {
        "edited": [r["unit"] for r in rows if r.get("state") == "edited"],
        "unchecked": [r["unit"] for r in rows if r.get("state") == "unstamped"],
        "error": None,
    }


def _live_refusal() -> tuple[dict, int] | None:
    """The 409 to answer when the checkout is on `live`, or None to proceed.

    `live` is the integration branch scripts/deploy_candidates rebuilds from the
    deploy manifest. The Tier 2/3 sessions these routes hand off to work on
    `main` (a Tier session checks main out and merges), which would move the
    checkout off `live`, so these routes refuse there and name the commands that
    update it: scripts/update.sh, which rebuilds `live` and activates it, or a
    rebuild and a restart without activation. A verdict that cannot be read refuses too, and the
    printed word must agree with the exit code: python itself exits 1 on a
    SyntaxError or an uncaught exception, which must never read as "other". The
    script is run afresh, never imported, so the copy that answers is the one on
    disk now rather than the one this server booted with.
    """
    try:
        # Bounds a request thread. The script's own git reads are local and capped
        # at 30 s each (three at most); a hang past that reads as "cannot tell".
        proc = subprocess.run(
            [sys.executable, "-I", "-S", str(_LIVE_CHECKOUT_SCRIPT), str(_GENESIS_ROOT)],
            capture_output=True, text=True, timeout=120,
        )
        verdict = (proc.returncode, proc.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        verdict = (2, "unreadable")
    if verdict == (1, "other"):
        # "other" includes a branch named `live` that no manifest builds; the
        # deploy scripts refuse that by their branch rule (never `live`), so the
        # route, which has no such rule of its own, refuses it here. GIT_* from
        # the server's environment (GIT_DIR, ...) would answer for another
        # repository, so they are dropped, as live_checkout.py does.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        try:
            p = subprocess.run(
                ["git", "-C", str(_GENESIS_ROOT), "symbolic-ref", "-q", "HEAD"],
                capture_output=True, text=True, timeout=10, env=env,
            )
            # 1 with no output is a detached HEAD; any other failure cannot tell.
            ref = p.stdout.strip() if p.returncode in (0, 1) else "refs/heads/live"
        except (OSError, subprocess.SubprocessError):
            ref = "refs/heads/live"  # cannot tell: refuse
        if ref != "refs/heads/live":
            return None
        return {
            "error": (
                "The checkout is on a branch named live that no deploy manifest builds; "
                "an update runs only on main. Nothing was started."
            )
        }, 409
    if verdict == (0, "live"):
        return {
            "error": (
                "This install runs the live integration branch, and an update from here "
                "would move the checkout off it. Update it from a shell with "
                "scripts/update.sh (it rebuilds live, then activates it), or run "
                "scripts/deploy_candidates rebuild, then scripts/deploy_code_only.sh "
                "restart, to restart without activation."
            )
        }, 409
    return {
        "error": (
            "Cannot tell whether this install runs the live integration branch (the "
            "deploy manifest or git could not be read). Nothing was started."
        )
    }, 409


def _git(*args: str, timeout: int = 10) -> str | None:
    """Run a git command in the Genesis repo. Returns stdout or None on error."""
    try:
        result = subprocess.run(
            ["git", "-C", str(_GENESIS_ROOT), *args],
            capture_output=True, text=True, timeout=timeout,
        )
        return result.stdout.strip() if result.returncode == 0 else None
    except (subprocess.TimeoutExpired, OSError):
        return None


def _git_result(*args: str, timeout: int = 10) -> tuple[str | None, str]:
    """Like _git but also returns stderr for error diagnostics."""
    try:
        result = subprocess.run(
            ["git", "-C", str(_GENESIS_ROOT), *args],
            capture_output=True, text=True, timeout=timeout,
        )
        stdout = result.stdout.strip() if result.returncode == 0 else None
        return stdout, result.stderr.strip()
    except subprocess.TimeoutExpired:
        return None, "git command timed out"
    except OSError as exc:
        return None, str(exc)



def _query_db(sql: str, params: tuple = ()) -> list[dict]:
    """Run a read-only query against genesis.db. Returns list of row dicts.

    Read-only by intent but NOT by mode: this opens read-write (no
    ``mode=ro``), so despite the name it can checkpoint a stale ``-wal`` into
    the main file on close. The write helper directly below already refuses a
    quarantined database via ``connect_sqlite_rw``; this one consults the same
    admission check so the route does not leave a read-write handle open on a
    database the write path is refusing.
    """
    if not _DB_PATH.is_file():
        return []
    from genesis.db.admission import database_is_fenced

    if database_is_fenced(_DB_PATH):
        return []
    try:
        conn = sqlite3.connect(str(_DB_PATH), timeout=5)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(sql, params).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except (sqlite3.Error, OSError):
        return []


def _execute_db(sql: str, params: tuple = ()) -> bool:
    """Run a write query against genesis.db. Returns True on success."""
    if not _DB_PATH.is_file():
        return False
    conn = None
    try:
        conn = connect_sqlite_rw(_DB_PATH, timeout=5)
        conn.execute(sql, params)
        conn.commit()
        return True
    except (sqlite3.Error, OSError):
        return False
    finally:
        if conn:
            conn.close()


@blueprint.route("/api/genesis/updates/status")
def update_status():
    """Current version, update availability, and last update result."""
    # Current version — only match release tags (v*), not backup/pre-update tags
    tag = _git("describe", "--tags", "--match", "v*", "--always") or "unknown"
    commit = _git("rev-parse", "--short", "HEAD") or "unknown"

    # Check for unresolved update_available observations
    update_available = None
    obs_rows = _query_db(
        "SELECT content, created_at FROM observations "
        "WHERE type = 'genesis_update_available' AND resolved = 0 "
        "ORDER BY created_at DESC LIMIT 1"
    )
    if obs_rows:
        try:
            content = json.loads(obs_rows[0]["content"])
            update_available = {
                "commits_behind": content.get("commits_behind"),
                "target_tag": content.get("target_tag"),
                "target_commit": content.get("target_commit"),
                "summary": content.get("summary"),
                "detected_at": obs_rows[0]["created_at"],
            }
        except (json.JSONDecodeError, KeyError):
            pass

    # Reconcile: if target_commit is already in HEAD, the update has been
    # applied but GenesisVersionCollector hasn't run yet — auto-resolve.
    if (
        update_available
        and update_available.get("target_commit")
        and _git("merge-base", "--is-ancestor", update_available["target_commit"], "HEAD") is not None
    ):
        _execute_db(
            "UPDATE observations SET resolved = 1, resolved_at = ?, "
            "resolution_notes = 'auto-resolved: target_commit is ancestor of HEAD' "
            "WHERE type = 'genesis_update_available' AND resolved = 0",
            (datetime.now(UTC).isoformat(),),
        )
        update_available = None

    # Last update attempt
    last_update = None
    hist_rows = _query_db(
        "SELECT old_tag, new_tag, old_commit, new_commit, status, "
        "failure_reason, degraded_subsystems, started_at, completed_at "
        "FROM update_history ORDER BY datetime(started_at) DESC LIMIT 1"
    )
    if hist_rows:
        last_update = hist_rows[0]
        # Facts derive from the STORED row, before the failed/rolled_back→
        # success reconciliation below — a reconciled row keeps
        # server_restarted=None rather than making a claim it never earned.
        last_update.update(
            row_facts(
                last_update.get("status"), last_update.get("degraded_subsystems"),
            ).as_dict()
        )

    # Reconcile: if update_history says rolled_back/failed but the target
    # commit actually landed in HEAD, the update succeeded despite the
    # script's rollback (e.g. a CC tier completed it manually).
    if last_update and last_update.get("status") in ("rolled_back", "failed"):
        # Try commit first, fall back to tag (commits may not exist after
        # history rewrites like filter-repo).
        landed = False
        new_commit = last_update.get("new_commit")
        if new_commit and _git("merge-base", "--is-ancestor", new_commit, "HEAD") is not None:
            landed = True
        elif last_update.get("new_tag"):
            landed = _git("merge-base", "--is-ancestor", last_update["new_tag"], "HEAD") is not None
        if landed:
            last_update = dict(last_update)
            last_update["status"] = "success"
            last_update["failure_reason"] = None
            last_update["reconciled"] = True


    # Failure context file (persists until next successful update)
    last_failure = None
    if _FAILURE_FILE.is_file():
        with contextlib.suppress(json.JSONDecodeError, OSError):
            last_failure = json.loads(_FAILURE_FILE.read_text())

    return jsonify({
        "current_version": tag,
        "current_commit": commit,
        "update_available": update_available,
        "last_update": last_update,
        "last_failure": last_failure,
        "managed_units": _managed_units_report(),
        "update_script_found": _UPDATE_SCRIPT.is_file(),
    })


@blueprint.route("/api/genesis/updates/check", methods=["POST"])
def update_check():
    """Force an upstream check (git fetch + tag comparison).

    Checks the remote update.sh takes its updates from, by the same rule
    (``genesis.util.update_remote``, read-only: it never writes a pin). When the
    rule refuses, the check reports that through the same 502 as a failed
    fetch rather than comparing against a remote updates would not use.
    """
    from genesis.util.update_remote import UpdateRemoteError, tracking_ref, update_remote

    try:
        remote = update_remote(_GENESIS_ROOT)
    except (UpdateRemoteError, OSError, subprocess.SubprocessError) as exc:
        logger.error("cannot choose the update remote: %s", exc)
        return jsonify({"error": "cannot choose the update remote (see server log)"}), 502
    ref = tracking_ref(remote)

    # Fetch branch first (must succeed), then force-update tags separately
    # (tag conflicts from history rewrites should not block the check).
    # Into the exact ref read below: a remote whose configured refspec does not
    # track main (`git remote add -t other`) would otherwise leave it stale.
    branch_out, branch_err = _git_result("fetch", remote, f"+refs/heads/main:{ref}", timeout=30)
    if branch_out is None:
        logger.error("git fetch failed: %s", branch_err)
        return jsonify({"error": "git fetch failed"}), 502
    # The deployed-state card compares with what was just fetched.
    from genesis.dashboard.routes import deployed_state

    deployed_state.invalidate()

    # Best-effort tag sync — force to handle rewritten history
    if _git("fetch", remote, "--tags", "--force", timeout=15) is None:
        logger.warning("Tag fetch failed (non-fatal): tags may be stale")

    # Compare release tags (robust against squash-merge divergence)
    local_tag = _git("describe", "--tags", "--match", "v*", "--abbrev=0", "HEAD")
    origin_tag = _git("describe", "--tags", "--match", "v*", "--abbrev=0", ref)

    if local_tag and origin_tag and local_tag == origin_tag:
        # Same release tag — up to date
        return jsonify({
            "commits_behind": 0,
            "local_tag": local_tag,
            "target_tag": None,
            "summary": None,
        })

    # Different tags or no tags — count from the DEPLOYED COMMIT, never between
    # the release tags. The second copy of the same defect: this endpoint feeds a
    # dashboard card reading "N commit(s) behind", and counting tag-to-tag made
    # that number describe the release span rather than the reader. See the note
    # in learning/signals/genesis_version.py for the measurement; the correct
    # shape is observability/snapshots/deploy_health.py's
    # `commits_behind_upstream`.
    behind_str = _git("rev-list", "--count", f"HEAD..{ref}")
    if behind_str is None or not behind_str.isdigit():
        # A failed measurement is not a distance, and every number we could
        # invent here is a lie in one direction or the other: 0 renders as "up
        # to date" and CLEARS a known update, while 1 fabricates a distance
        # nobody counted. Both wear the grammar of a measurement — the exact
        # defect this endpoint was changed to stop telling. Report the failure
        # through the same 502 the fetch failure above already uses, which the
        # dashboard surfaces as "Check failed" and which cannot overwrite a
        # previously detected update.
        logger.error("git rev-list HEAD..%s failed; distance unknown", ref)
        return jsonify({"error": f"could not measure distance from {ref}"}), 502
    commits_behind = int(behind_str)
    summary = (
        _git("log", "--oneline", "--no-merges", f"HEAD..{ref}")
        if commits_behind > 0
        else None
    )

    return jsonify({
        "commits_behind": commits_behind,
        "local_tag": local_tag or "untagged",
        "target_tag": origin_tag if local_tag != origin_tag else None,
        "summary": summary,
    })


@blueprint.route("/api/genesis/updates/apply", methods=["POST"])
def update_apply():
    """Trigger a CC-supervised update."""
    if not _UPDATE_SCRIPT.is_file():
        return jsonify({"error": "Update script not found"}), 404
    use_cc = request.get_json(silent=True) or {}
    supervised = use_cc.get("supervised", True)

    # Everything from the in-progress check to the marker write runs under
    # update.lock (#2525), so a deploy or a `deploy_candidates` move cannot start
    # in between: neither can take the marker, nor move the checkout to `live`
    # after the live check below said it is not there.
    with holding_update_lock(_PID_FILE) as held:
        if not held:
            return jsonify({"error": _BUSY}), 409
        # The canonical liveness check (env.update_in_progress) also catches a
        # CLI update.sh and restore.sh, which signal via the state file / marker.
        if update_in_progress():
            return jsonify({"error": "Update already in progress"}), 409
        clear_dead_marker(_PID_FILE)
        refusal = _live_refusal()
        if refusal is not None:
            return jsonify(refusal[0]), refusal[1]
        # An earlier update's state that still guards merged code (or a pending
        # merge conflict) refuses both paths: the supervised start would delete
        # it, and the direct path's update.sh refuses it into update_direct.log,
        # where nobody reads it (#3139).
        guarded = _state_guard_refusal()
        if guarded is not None:
            return jsonify({"error": guarded}), 409
        if supervised:
            # Writes the orchestrator's pid as the marker before the lock goes.
            return _apply_supervised(_PID_FILE)
    # The direct path runs update.sh, which takes update.lock itself (`flock -n`)
    # and refuses while anyone holds it, so it starts only after the lock is
    # released. A checkout put on `live` after the refusal above is rebuilt, not
    # merged into: update.sh decides `live` again under its lock.
    return _apply_direct(_PID_FILE)


def _systemd_run_scope_available(env: dict) -> bool:
    """True only if `systemd-run --user --scope` can actually start a scope here.

    systemd-run can be present but unusable when the user manager / D-Bus is
    unreachable: `Popen` would succeed yet the child dies with "Failed to connect
    to bus", silently no-op'ing the update. Probe with a no-op scope so we can
    fall back deterministically instead of trusting Popen not to raise.
    """
    try:
        r = subprocess.run(
            ["systemd-run", "--user", "--scope", *literal_scope_args(), "--", "true"],
            capture_output=True, timeout=10, env=env,
        )
        return r.returncode == 0
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return False


def _apply_direct(pid_file: Path) -> tuple:
    """Run update.sh directly (no CC supervision), in its OWN systemd scope.

    Without a scope, update.sh stays in genesis-server.service's cgroup; its own
    `systemctl stop genesis-server` then SIGTERMs update.sh via the default
    KillMode=control-group -- aborting the update, or (at the final restart)
    self-SIGTERMing into a spurious rollback of a healthy deploy. `systemd-run
    --user --scope` gives it its own cgroup (mirrors the supervised orchestrator
    spawn); `start_new_session` alone changes only the session, not the cgroup.
    """
    try:
        log_path = _HOME / ".genesis" / "update_direct.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_fh = open(log_path, "w")  # noqa: SIM115
        env = os.environ.copy()
        uid = os.getuid()
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
        env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
        if _systemd_run_scope_available(env):
            proc = subprocess.Popen(
                ["systemd-run", "--user", "--scope", *literal_scope_args(), "--", "bash", str(_UPDATE_SCRIPT)],
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                env=env,
            )
            logger.info("Direct update spawned via systemd-run --scope (pid %d)", proc.pid)
        else:
            # systemd-run absent OR the user manager/D-Bus is unreachable (a scope
            # can't start -- Popen would succeed but the child dies "Failed to
            # connect to bus"). Fall back to a new session in the shared cgroup;
            # update.sh's P4b prestop/rollback traps keep the server from being
            # left down if it self-SIGTERMs at the server stop.
            logger.warning("systemd-run --scope unavailable; falling back to start_new_session")
            proc = subprocess.Popen(
                ["bash", str(_UPDATE_SCRIPT)],
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        log_fh.close()  # child inherited the fd; parent can close its copy
        # Deliberately DON'T write the PID marker here: on the systemd-run path
        # proc.pid is systemd-run's (a scope wrapper), which update.sh can't own,
        # and racing to write it after the child starts leaks a stale marker.
        # The direct run signals "in progress" via update.sh's state file (exactly
        # like a CLI run — env.update_in_progress() honors both), and the flock in
        # update.sh is the hard mutual-exclusion guarantee. `pid_file` is unused.
        logger.info("Direct update triggered (pid %d)", proc.pid)
        return jsonify({"status": "triggered", "pid": proc.pid, "supervised": False})
    except Exception as exc:
        logger.error("Failed to trigger update: %s", exc, exc_info=True)
        return jsonify({"error": "Failed to trigger update"}), 500


# ── Three-tier CC update prompts ─────────────────────────────────────

_TIER1_PROMPT = """\
You are supervising a Genesis update. Your role is WATCH AND ESCALATE.

1. Run: bash {update_script} 2>&1
   Capture the FULL output and the exit code.

2. If exit 0 (success):
   - Verify: curl -sf http://localhost:5000/api/genesis/health
   - Verify: python -c "from genesis.runtime import GenesisRuntime"
   - Check version: git -C {genesis_root} describe --tags --match 'v*' --always
   - Write result to {summary_file} (e.g., "success: v3.0a3 -> v3.0a4")
   - Done.

3. If exit 2 (merge conflicts):
   - Read {conflict_file} for the list of conflicted files
   - Write to {summary_file}: "conflicts: <file list>"
   - Write to {escalation_file}: "tier2_needed"
   - Done. Do NOT attempt to resolve conflicts yourself.

4. If exit 3 (the update source is not chosen), or when the commit to install
   is not chosen:
   - Write the error output to {summary_file}
   - Done. This needs the operator. Never set or change the git config key
     genesis.updateRemote yourself, never set GENESIS_DEPLOY_UNGREEN (it installs
     main's head without checking its CI), and do not escalate to tier 2.

5. If exit 1 (script error):
   - Read the error output. If it's a simple retry (network timeout,
     temp file issue, pip cache), retry ONCE.
   - If retry succeeds, continue from step 2.
   - If the retry exits 3, 4 or 5, follow step 4, 6 or 7 for that exit instead:
     write its summary and stop; do not escalate.
   - If retry fails or the error is not trivially retryable:
     Write to {escalation_file}: "tier2_needed"
     Write error context to {summary_file}
   - Done. Do NOT attempt code changes.

6. If exit 4 (refused):
   Exit 4 means update.sh REFUSED, before stopping anything, because systemd units
   were edited by hand. Never modify, delete, replace or re-stamp those unit files,
   and never pass --take-template or --take-templates: whether the hand edit goes is
   the user's decision. Write to {summary_file}: "refused: <the units it names>".
   Do not write {escalation_file}. Done.

7. If exit 5 (refused: an earlier update unfinished, or this OS below the
   supported floor, which update.sh names in one line):
   Exit 5 means update.sh REFUSED, before changing anything, because an earlier
   update's ~/.genesis/update_state.json still guards code it merged and never
   activated, merge conflicts it is waiting on, or a checkout it left half-written
   (which --post-merge refuses too). That file is the restart guard:
   never delete or edit ~/.genesis/update_state.json, and never run --post-merge
   yourself. Write to {summary_file}: "refused: <the message update.sh printed>".
   Do not write {escalation_file}. Done.

You are a security guard, not an engineer. Press buttons, report status,
call for backup when needed.\
"""

_TIER2_PROMPT = """\
You are resolving merge conflicts from a Genesis update.

Read {summary_file} and {conflict_file} for context.

IMPORTANT: The main working tree is CLEAN — the merge was aborted so the
system stays operational. You must resolve conflicts in a temporary branch.

If MERGE CONFLICTS:
1. Create a temporary branch: git checkout -b update-merge-resolution
2. Redo the merge of the EXACT commit that conflicted:
   git merge <deploy_head from {conflict_file}> --no-edit
   (This reproduces the same conflicts. Never merge origin/main or any other
   branch name: it may have moved, or be a different remote's branch.)
3. For each conflicted file, read BOTH sides of every conflict marker
4. Evaluate: are the changes compatible? (same intent, just different history)
5. If ALL conflicts in a file are trivially compatible — resolve them:
   - git checkout --theirs for upstream-only changes
   - git checkout --ours for user-only changes
   - Manual merge where both sides add different things
6. After resolving each file: git add <file>
7. If ANY conflict is ambiguous or involves genuinely different intents:
   - git merge --abort to clean up
   - git checkout main
   - git branch -D update-merge-resolution
   - Write to {escalation_file}: "tier3_needed"
   - Include: which files, what the incompatibility is, your assessment
   - Done.
8. If all conflicts resolved:
   - git commit --no-edit
   - git checkout main
   - git merge update-merge-resolution --ff-only
   - git branch -d update-merge-resolution
   - Run: bash {update_script} --post-merge 2>&1
     (--post-merge skips fetch/merge, runs only bootstrap + health)
   - --post-merge keeps a systemd unit that was edited by hand and names it at
     the end ("kept <unit>: edited by hand"); any update keeps an /etc file
     Genesis manages the same way ("kept-etc <path>: ..."). Never modify,
     delete, replace or re-stamp those files, and never pass --take-template or
     --take-templates: whether the hand edit goes is the user's decision. List
     them in your summary.

If update.sh EXITS 3:
Exit 3 means update.sh could not choose the update source or the commit to
install, and changed nothing. That is the operator's decision. Never set or
change the git config key genesis.updateRemote, and never set
GENESIS_DEPLOY_UNGREEN (it installs main's head without checking its CI). Write
the error output to {summary_file}. Do not write {escalation_file}. Stop. Done.

If update.sh EXITS 4:
Exit 4 means update.sh REFUSED, before stopping anything, because systemd units
were edited by hand. Never modify, delete, replace or re-stamp those unit files,
and never pass --take-template or --take-templates: whether the hand edit goes is
the user's decision. Write to {summary_file}: "refused: <the units it names>".
Do not write {escalation_file}. Done.

If update.sh EXITS 5:
Exit 5 means update.sh REFUSED, before changing anything, because an earlier
update's ~/.genesis/update_state.json still guards code it merged and never
activated, merge conflicts it is waiting on, or a checkout it left half-written
(which --post-merge refuses too). It is the restart guard: never
delete or edit ~/.genesis/update_state.json to get past it. Write to
{summary_file}: "refused: <the message update.sh printed>". Do not write
"tier3_needed" or anything else to {escalation_file}. Stop. Done.

If SCRIPT ERROR:
1. Diagnose the root cause from the error output
2. If fixable (missing dep, config mismatch, import error): fix and retry.
   Never set or change the git config key genesis.updateRemote: choosing the
   update source is the operator's decision. Never set GENESIS_DEPLOY_UNGREEN:
   installing a commit whose CI has not passed is the operator's decision too.
   Never delete or edit ~/.genesis/update_state.json: it is the restart guard.
3. If not fixable: write report to {summary_file}, write "tier3_needed"
   to {escalation_file}, done

Commit any fixes with conventional format (fix: ...).
Write final outcome to {summary_file}, unless update.sh exited 3, 4 or 5: then
the summary stays exactly as written above.
Log every action taken for user review.\
"""

_TIER3_PROMPT = """\
You are resolving deep merge conflicts from a Genesis update.

Read {escalation_file} for Sonnet's analysis of what couldn't be resolved.

IMPORTANT: The main working tree is CLEAN. Work on a temporary branch.

1. git checkout -b update-merge-resolution-opus
2. git merge <deploy_head from {conflict_file}> --no-edit (reproduces the
   conflicts; never merge a branch name, which may have moved). Never set or
   change the git config key genesis.updateRemote.
3. For each conflict, understand the intent of BOTH sides:
   - LOCAL (ours): user customizations, additions, local config
   - REMOTE (theirs): upstream bug fixes, features, improvements
4. Find the resolution that preserves both intents
5. Where intents genuinely conflict:
   - Bug fixes and security patches: upstream wins
   - User identity, config, customizations: user wins
   - Feature additions: merge both, adapting as needed
6. After resolving: git add, git commit --no-edit
7. git checkout main && git merge update-merge-resolution-opus --ff-only
8. git branch -d update-merge-resolution-opus
9. Run: bash {update_script} --post-merge 2>&1

--post-merge keeps a systemd unit that was edited by hand and names it at the
end ("kept <unit>: edited by hand"), and an /etc file Genesis manages the same
way ("kept-etc <path>: ..."). Never modify, delete, replace or re-stamp those
files, and never pass --take-template or --take-templates: whether the hand
edit goes is the user's decision. List them in your report.

Never delete or edit ~/.genesis/update_state.json to get past an update.sh
refusal: it is the restart guard (and the record --post-merge finishes).

Write a resolution report to {summary_file} explaining each decision.
Use conventional commit format for any fixes (fix: ...).\
"""

# Files used for inter-tier communication
_GENESIS_DIR = _HOME / ".genesis"
_SUMMARY_FILE = _GENESIS_DIR / "last_update_summary.txt"
_ESCALATION_FILE = _GENESIS_DIR / "update_escalation.txt"
_CONFLICT_FILE = _GENESIS_DIR / "update_conflicts.json"
# Written by update.sh when its managed-units preflight refuses (exit 4), and
# removed by every preflight that does not: the orchestrator's only evidence
# that a refusal, not a script error, ended a tier.
_REFUSED_FILE = _GENESIS_DIR / "update_refused.json"
_STATE_FILE = _GENESIS_DIR / "update_state.json"
# The deploy marker, read by env.update_in_progress() and written by the shell
# deploys (scripts/lib/deploy_marker.sh). Same root as theirs and the reader's:
# genesis_home(), which honours GENESIS_HOME.
_PID_FILE = genesis_home() / "update_in_progress.pid"


# A route holds update.lock from its in-progress check to its marker write. That
# includes _live_refusal(), normally milliseconds of local git reads but capped at
# about 130 s if git hangs; for that long restore.sh and a CLI update.sh refuse and
# deploy_code_only.sh queues. Running the live check outside the lock would let a
# rebuild move the checkout to `live` after it answered, which is what #2525 closes.
_BUSY = (
    "A deploy, an update or a validation hold has update.lock; nothing was started. "
    "Try again when it finishes."
)


@blueprint.errorhandler(UpdateLockError)
def _update_lock_unopenable(exc: UpdateLockError):
    """update.lock could not be opened at all: say so, rather than "busy"."""
    logger.error("update.lock: %s", exc)
    return jsonify({"error": f"Cannot open update.lock ({exc}); nothing was started."}), 500


def _load_state_guard():
    """scripts/lib/update_state_guard.py, loaded from disk on each call (like
    live_checkout.py), so the copy that answers is the one update.sh would run."""
    spec = importlib.util.spec_from_file_location(
        "genesis_update_state_guard", _STATE_GUARD_SCRIPT
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {_STATE_GUARD_SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _state_guard_verdict() -> tuple[str, str, str | None]:
    """The restart-guard verdict on update_state.json: (verdict, reason, remedy).

    ``verdict`` is "safe", "guards" (merged code awaiting bootstrap, which
    --post-merge finishes), "conflict_pending", "mixed_tree" (a half-written
    checkout) or "holds" (finishing forward is wrong or unknown; --post-merge
    refuses both of the last two); ``remedy`` is the
    message every refusing caller prints, None when safe. A guard that cannot be
    evaluated keeps an existing file (doubt keeps the guard)."""
    try:
        guard = _load_state_guard()
        verdict, reason = guard.verdict(
            str(_STATE_FILE), str(_GENESIS_ROOT), str(_CONFLICT_FILE)
        )
        if verdict == guard.SAFE:
            return verdict, reason, None
        return verdict, reason, guard.message(str(_STATE_FILE), verdict, reason)
    except Exception:  # noqa: BLE001 - any failure to decide must keep the guard
        logger.warning("update_state guard could not be evaluated", exc_info=True)
        if not (_STATE_FILE.exists() or _STATE_FILE.is_symlink()):
            return "safe", "there is no state file", None
        return (
            "guards",
            "it could not be checked",
            f"{_STATE_FILE} could not be checked, so it is kept. Run "
            "scripts/update.sh --post-merge (it refuses a half-written tree; on live, "
            "scripts/deploy_candidates repair-move puts such a tree back), or Dismiss "
            "it on the update card.",
        )


def _state_guard_refusal() -> str | None:
    """The 409 message when update_state.json still guards, else None."""
    return _state_guard_verdict()[2]


def _apply_supervised(pid_file: Path) -> tuple:
    """Spawn a three-tier CC update pipeline as a detached subprocess.

    The orchestrator MUST be a separate process, not a thread. update.sh
    stops the genesis-server during updates — a daemon thread inside Flask
    would die with it, orphaning the CC session with no one to check
    escalation files or spawn the next tier.

    The subprocess uses start_new_session=True so it survives the server
    shutdown. It runs self-contained Python (no genesis imports) because
    the genesis package may be mid-update.
    """
    _GENESIS_DIR.mkdir(parents=True, exist_ok=True)

    # Clean up ALL state files from prior runs. update_apply reached here only
    # after the restart guard said update_state.json guards nothing (#3139).
    for f in (_SUMMARY_FILE, _ESCALATION_FILE, _CONFLICT_FILE, _STATE_FILE):
        f.unlink(missing_ok=True)

    # Build the orchestrator as inline Python — no genesis imports needed.
    # The prompts and paths are baked in as string literals.
    tier1_prompt = _TIER1_PROMPT.format(
        update_script=_UPDATE_SCRIPT,
        genesis_root=_GENESIS_ROOT,
        summary_file=_SUMMARY_FILE,
        escalation_file=_ESCALATION_FILE,
        conflict_file=_CONFLICT_FILE,
    )
    tier2_prompt = _TIER2_PROMPT.format(
        summary_file=_SUMMARY_FILE,
        conflict_file=_CONFLICT_FILE,
        escalation_file=_ESCALATION_FILE,
        update_script=_UPDATE_SCRIPT,
    )

    one_turn = single_turn_env()
    orchestrator_code = _ORCHESTRATOR_TEMPLATE.format(
        summary_file=str(_SUMMARY_FILE),
        escalation_file=str(_ESCALATION_FILE),
        refused_file=str(_REFUSED_FILE),
        pid_file=str(pid_file),
        genesis_root=str(_GENESIS_ROOT),
        tier1_prompt=tier1_prompt,
        tier2_prompt=tier2_prompt,
        # The invoker's own set, not a second list: see GH_CREDENTIAL_ENV in the
        # template.
        gh_credential_env=_GH_CREDENTIAL_ENV,
        # genesis.cc.child_env's values, substituted now for the same reason: the
        # one-turn assignments and their deny (one read of the lever, #5948) and
        # the update launches' shell limits (in both modes).
        single_turn_env=one_turn,
        update_shell_env=UPDATE_SHELL_ENV,
        disallowed_tools=",".join(deny_for(one_turn)),
    )

    # Write orchestrator to a temp file (avoids arg-length limits with -c).
    script_fd, script_path = tempfile.mkstemp(
        suffix=".py", prefix="genesis-update-orch-",
        dir=str(Path.home() / "tmp"),
    )
    with os.fdopen(script_fd, "w") as f:
        f.write(orchestrator_code)

    log_file = _GENESIS_DIR / "update_orchestrator.log"
    log_fh = open(log_file, "w")  # noqa: SIM115
    python = str(_GENESIS_ROOT / ".venv" / "bin" / "python")

    # The orchestrator MUST run outside genesis-server.service's cgroup.
    # start_new_session=True only changes the session, not the cgroup —
    # systemd's KillMode=control-group (the default) sends SIGTERM to every
    # process in the service's cgroup when the service is stopped. This kills
    # the orchestrator even though it has its own session.
    #
    # systemd-run --user --scope creates a transient scope unit with its own
    # cgroup. When genesis-server is stopped, only its cgroup is killed;
    # the orchestrator's scope is untouched.
    try:
        # Build env with D-Bus vars so systemd-run can talk to user session
        env = os.environ.copy()
        uid = os.getuid()
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
        env.setdefault(
            "DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus"
        )
        proc = subprocess.Popen(
            ["systemd-run", "--user", "--scope", *literal_scope_args(), "--", python, script_path],
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=str(_GENESIS_ROOT),
        )
        logger.info("Orchestrator spawned via systemd-run --scope (pid %d)", proc.pid)
    except (FileNotFoundError, OSError) as exc:
        # Fallback: systemd-run not available (e.g., container restrictions).
        # Use start_new_session=True — orchestrator may not survive server stop.
        logger.warning(
            "systemd-run failed (%s), falling back to start_new_session", exc,
        )
        proc = subprocess.Popen(
            [python, script_path],
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            cwd=str(_GENESIS_ROOT),
        )
    log_fh.close()  # Child inherited the fd; parent can close its copy
    # The orchestrator's pid is the deploy marker for the whole run, written while
    # the caller holds update.lock (#2525). MEASURED: `systemd-run --user --scope`
    # execs the command, so proc.pid is the orchestrator's on both paths.
    try:
        pid_file.write_text(str(proc.pid))
    except OSError:
        # An orchestrator no marker names would run unseen by the watchdog and by
        # every deploy; stop it rather than leave it running.
        proc.kill()
        raise
    logger.info("Update orchestrator started (pid %d), log: %s", proc.pid, log_file)

    return jsonify({
        "status": "triggered",
        "supervised": True,
        "tier": 1,
        "orchestrator_pid": proc.pid,
    })


def _spawn_detached_cc(
    prompt: str, model: str, effort: str | None = None,
) -> subprocess.Popen:
    """Spawn a detached CC session. Returns the Popen object (caller waits).

    ``effort`` is emitted as ``--effort`` when set; pass None for models that
    don't use an effort setting (Haiku).

    The session's environment carries every gh credential variable the invoker
    names (``genesis.cc.invoker._GH_CREDENTIAL_ENV``), empty, and passes the
    invoker's launch gate before anything starts. A refusal raises
    ``RuntimeError`` with no process started and no log file opened.
    """
    env = pin_dispatched_env(dict(os.environ))
    # The deny from the env the pin just built (one read of the lever), before the
    # update limits add a key the one-turn set shares.
    deny = deny_for(env)
    env = _update_tier_env(env)
    # Empty, not removed, and set last so no earlier layer can restore one: the
    # gate can vouch only for a key that is present (see the invoker's set).
    env.update(dict.fromkeys(_GH_CREDENTIAL_ENV, ""))
    # The last step before the process. Nothing may change ``env`` after it.
    _assert_no_gh_credentials(env)
    log_path = _HOME / ".genesis" / f"cc_session_{model.replace('/', '_')}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fh = open(log_path, "w")  # noqa: SIM115
    cmd = ["claude", "-p", prompt, "--model", model]
    if effort:
        cmd += ["--effort", effort]
    cmd.append("--dangerously-skip-permissions")
    # No fork subagents in an unattended session (genesis.cc.invoker.FORK_DENY),
    # and no tool that schedules a later turn when the env carries the one-turn
    # assignments (genesis.cc.child_env.deny_for); last, after the positional
    # prompt, so the variadic flag swallows nothing.
    cmd += ["--disallowedTools", ",".join(deny)]
    proc = subprocess.Popen(
        cmd,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        cwd=str(_GENESIS_ROOT),
        env=env,
    )
    log_fh.close()  # child inherited the fd
    return proc


#: Stamped on every update-pipeline session (Tier 1/2 via the orchestrator's
#: spawn_cc, Tier 3 via _spawn_detached_cc). Those sessions run with cwd = the
#: main checkout and are told to resolve the update's merge there, which is the
#: one legitimate hand-edit of the deploy root; scripts/hooks/main_checkout_guard.py
#: exempts a session carrying exactly "1" (it refuses everyone else's file-tool
#: edits there and reports their Bash changes).
UPDATE_TIER_ENV = "GENESIS_UPDATE_TIER"


def _update_tier_env(env: dict[str, str]) -> dict[str, str]:
    env[UPDATE_TIER_ENV] = "1"
    # update.sh runs as one shell command with no limit named, longer than Claude
    # Code's defaults: a 2-hour default and maximum, in both modes of the
    # headless_background lever (genesis.cc.child_env.UPDATE_SHELL_ENV, #6124).
    env.update(UPDATE_SHELL_ENV)
    return env


# Template for the orchestrator subprocess. Baked-in paths avoid genesis imports.
# Uses {}-style placeholders filled by _apply_supervised().
_ORCHESTRATOR_TEMPLATE = """\
import os, sys, subprocess, logging
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [update-orchestrator] %(levelname)s %(message)s",
)
log = logging.getLogger("update-orchestrator")

SUMMARY = Path({summary_file!r})
ESCALATION = Path({escalation_file!r})
REFUSED = Path({refused_file!r})
PID_FILE = Path({pid_file!r})
GENESIS_ROOT = Path({genesis_root!r})
MY_PID = os.getpid()
SCRIPT_FILE = Path(sys.argv[0])
# Every environment variable gh reads as a credential: the invoker's own set
# (genesis.cc.invoker._GH_CREDENTIAL_ENV), substituted when this script is
# written, so a name added there reaches these sessions with no edit here.
GH_CREDENTIAL_ENV = {gh_credential_env!r}
# genesis.cc.child_env's values, substituted when this script is written: the
# one-turn assignments (empty when the headless_background lever is allow),
# the deny that matches them, and the update shell limits (both modes).
SINGLE_TURN_ENV = {single_turn_env!r}
UPDATE_SHELL_ENV = {update_shell_env!r}
DISALLOWED_TOOLS = {disallowed_tools!r}

# The route that started us wrote OUR pid as the deploy marker while it held
# update.lock (systemd-run --scope execs us, so its pid is ours), and we leave it
# alone until we exit: the marker names a live process for the whole run, never a
# finished child's pid that a deploy could take over and we would overwrite.

def cleanup():
    try:
        if PID_FILE.read_text().strip() == str(MY_PID):
            PID_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    if SCRIPT_FILE and SCRIPT_FILE.name.startswith("genesis-update-orch-"):
        try:
            SCRIPT_FILE.unlink(missing_ok=True)
        except Exception:
            pass

def spawn_cc(prompt, model, effort=None):
    try:
        cmd = ["claude", "-p", prompt, "--model", model]
        # Haiku doesn't use an effort setting — callers pass effort=None for it.
        if effort:
            cmd += ["--effort", effort]
        cmd.append("--dangerously-skip-permissions")
        # No fork subagents (genesis.cc.invoker.FORK_DENY) and, in prevent, no
        # tool that schedules a later turn; last, after the prompt.
        cmd += ["--disallowedTools", DISALLOWED_TOOLS]
        # Mirrors genesis.cc.child_env.pin_dispatched_env (this script avoids
        # genesis imports): function hooks stay off in dispatched sessions.
        # GENESIS_UPDATE_TIER mirrors _update_tier_env: these sessions resolve the
        # update's merge in the main checkout, which main_checkout_guard allows
        # only for a session carrying it. SINGLE_TURN_ENV and UPDATE_SHELL_ENV
        # are child_env's own values, substituted when this script was written.
        # The gh credential variables are set empty, last, so nothing inherited
        # survives: empty rather than removed, as the invoker pins them. This
        # script's own environment is left as it was started.
        env = {{
            **os.environ,
            "CLAUDE_CODE_ENABLE_FUNCTION_HOOKS": "0",
            "GENESIS_UPDATE_TIER": "1",
            **SINGLE_TURN_ENV,
            **UPDATE_SHELL_ENV,
            **dict.fromkeys(GH_CREDENTIAL_ENV, ""),
        }}
        proc = subprocess.Popen(
            cmd, start_new_session=True, cwd=str(GENESIS_ROOT), env=env,
        )
        log.info("CC %s started (pid %d)", model, proc.pid)
        proc.wait()
        log.info("CC %s finished (rc=%d)", model, proc.returncode)
        return proc.returncode
    except Exception as e:
        log.error("Failed to spawn CC %s: %s", model, e)
        return 1

# ── Tier 1: Haiku ──
# A refusal record from before this pipeline is not this pipeline's verdict.
REFUSED.unlink(missing_ok=True)
log.info("Starting Tier 1 (Haiku)")
rc1 = spawn_cc({tier1_prompt!r}, "haiku", None)

# ── CC failure detection ──
# If CC exited non-zero but wrote no escalation file, the CC session itself
# failed (rate limit, API outage, crash) — not the update logic.
if rc1 != 0 and not ESCALATION.is_file():
    log.error("Tier 1 CC failed (rc=%d) with no escalation — CC infrastructure issue", rc1)
    SUMMARY.write_text(
        f"tier1_cc_error: CC session exited with code {{rc1}} before completing. "
        "Possible causes: rate limit, API outage, or session crash. "
        "Dismiss and retry when the issue clears."
    )
    cleanup()
    sys.exit(1)

# A refusal over hand-edited systemd units is the user's decision, not a script
# error: no tier above may act on it, whatever a session wrote. update.sh records
# the refusal itself (REFUSED), so a session that overwrote the summary with prose
# cannot escalate past one; a session's own "refused:" summary also stops it,
# since not escalating is the safe direction.
def refused():
    if REFUSED.is_file():
        return True
    try:
        return SUMMARY.read_text().lstrip().startswith("refused:")
    except OSError:
        return False

if refused():
    log.info("update.sh refused (hand-edited units, or an earlier update unfinished); not escalating")
    ESCALATION.unlink(missing_ok=True)

# ── Check escalation ──
if ESCALATION.is_file() and "tier2_needed" in ESCALATION.read_text():
    log.info("Tier 1 escalated -> Tier 2 (Sonnet)")
    ESCALATION.unlink(missing_ok=True)
    rc2 = spawn_cc({tier2_prompt!r}, "sonnet", "high")

    if rc2 != 0 and not ESCALATION.is_file():
        log.error("Tier 2 CC failed (rc=%d) with no escalation", rc2)
        SUMMARY.write_text(
            f"tier2_cc_error: Sonnet CC exited with code {{rc2}}. "
            "Conflicts may still need resolution. Dismiss and retry."
        )
        cleanup()
        sys.exit(1)

    # Check if Tier 3 needed
    if refused():
        log.info("update.sh refused (hand-edited units, or an earlier update unfinished); not escalating")
        ESCALATION.unlink(missing_ok=True)
    if ESCALATION.is_file() and "tier3_needed" in ESCALATION.read_text():
        log.info("Tier 2 escalated -> Tier 3 (user-initiated Opus)")
        SUMMARY.write_text(
            "conflicts_unresolved: Deep merge conflicts require Opus resolution. "
            "Use 'Resolve with Opus' from the dashboard."
        )

cleanup()
log.info("Orchestrator finished")
"""


@blueprint.route("/api/genesis/updates/dismiss", methods=["POST"])
def update_dismiss():
    """Clear stale update state files so the dashboard returns to normal."""
    # Refuse while any deploy is live (marker OR CLI state file) -- don't clear a
    # slow-but-active update's state out from under it. Canonical liveness check
    # so a CLI `update.sh` run counts too, not just the dashboard's PID file.
    # Under update.lock (#2525): update.sh holds it for its whole run, so its
    # state file cannot be deleted between the check and the unlink.
    with holding_update_lock(_PID_FILE) as held:
        if not held or update_in_progress():
            return jsonify({"error": "Update still in progress"}), 409
        for f in (_SUMMARY_FILE, _ESCALATION_FILE, _CONFLICT_FILE, _STATE_FILE):
            f.unlink(missing_ok=True)
        clear_dead_marker(_PID_FILE)
    logger.info("Update state files dismissed by user")
    return jsonify({"status": "dismissed"})


@blueprint.route("/api/genesis/updates/resolve", methods=["POST"])
def update_resolve():
    """User-initiated Tier 3 (Opus) conflict resolution."""
    # No restart-guard check here, unlike /apply: the state this route exists
    # for is a pending conflict, which the guard refuses by design; Tier 3 runs
    # update.sh --post-merge, which applies the guard itself under its own lock.
    # Accept resolve when tier3 was explicitly requested OR when tier2 died
    # leaving conflicts behind (failed state with conflict files present)
    has_escalation = _ESCALATION_FILE.is_file()
    has_conflicts = _CONFLICT_FILE.is_file()
    if not has_escalation and not has_conflicts:
        return jsonify({"error": "No conflicts pending"}), 404

    tier3_prompt = _TIER3_PROMPT.format(
        escalation_file=_ESCALATION_FILE,
        summary_file=_SUMMARY_FILE,
        conflict_file=_CONFLICT_FILE,
        update_script=_UPDATE_SCRIPT,
    )

    # From the in-progress check to the marker write under update.lock (#2525),
    # as in /apply: nothing can take the marker or move the checkout to `live`
    # between the live check and the Tier 3 session's start.
    with holding_update_lock(_PID_FILE) as held:
        if not held:
            return jsonify({"error": _BUSY}), 409
        # Canonical liveness (marker + state file), so a CLI run counts too.
        if update_in_progress():
            return jsonify({"error": "Update session already in progress"}), 409
        clear_dead_marker(_PID_FILE)
        refusal = _live_refusal()
        if refusal is not None:
            return jsonify(refusal[0]), refusal[1]
        proc = _spawn_detached_cc(tier3_prompt, "opus", "max")
        try:
            _PID_FILE.write_text(str(proc.pid))
        except OSError:
            # As in _apply_supervised: a session no marker names would change the
            # checkout unseen by the watchdog and every deploy; stop it.
            proc.kill()
            raise
    logger.info("Tier 3 (Opus) started (pid %d)", proc.pid)

    # Reaper thread prevents zombie — waits for Opus to finish, cleans up PID file.
    # Server stays up during Tier 3 (merge-abort keeps it running), so a daemon
    # thread is safe here (unlike the Tier 1/2 orchestrator).
    import threading

    def _reap():
        proc.wait()
        release_marker(_PID_FILE, proc.pid)
        logger.info("Tier 3 (Opus) finished (rc=%d)", proc.returncode)

    threading.Thread(target=_reap, daemon=True, name="tier3-reaper").start()

    return jsonify({
        "status": "triggered",
        "supervised": True,
        "tier": 3,
        "pid": proc.pid,
    })


@blueprint.route("/api/genesis/updates/progress")
def update_progress():
    """Poll update progress — reads summary, escalation, and state files.

    Returns phase-aware status so the frontend can show appropriate UX:
    - in_progress: update process is alive
    - failed: update finished but with errors/conflicts (not success)
    - stale: state file exists but process is dead and phase != done (a file
      that cannot be read, or names no phase, counts: Dismiss must be offered)
    - phase: current update phase from update_state.json
    - guards / guard / state_unreadable: whether that file still stands between a
      restart and code an update merged and never activated (or a pending merge
      conflict), per scripts/lib/update_state_guard.py

    It never deletes update_state.json: deploy_code_only.sh and the live engine
    read it as the restart guard, and retiring it is the job of update.sh, the
    user's Dismiss, or bootstrap's crash recovery (#3139).
    """
    summary = None
    if _SUMMARY_FILE.is_file():
        with contextlib.suppress(OSError):
            summary = _SUMMARY_FILE.read_text().strip()

    escalation = None
    if _ESCALATION_FILE.is_file():
        with contextlib.suppress(OSError):
            escalation = _ESCALATION_FILE.read_text().strip()

    conflicts = None
    if _CONFLICT_FILE.is_file():
        with contextlib.suppress(json.JSONDecodeError, OSError):
            conflicts = json.loads(_CONFLICT_FILE.read_text())

    # Read update phase from state file. Anything but a JSON object is reported as
    # unreadable, never raised (a JSON array used to answer 500 here).
    phase = None
    state_data = None
    state_exists = _STATE_FILE.exists() or _STATE_FILE.is_symlink()
    if state_exists:
        with contextlib.suppress(ValueError, OSError, RecursionError):
            state_data = json.loads(read_update_state(_STATE_FILE).decode("utf-8"))
        if isinstance(state_data, dict) and isinstance(state_data.get("phase"), str):
            phase = state_data["phase"]
    state_unreadable = state_exists and not isinstance(state_data, dict)

    # Is an update process still running? Canonical liveness check (marker AND
    # state file) so a CLI `update.sh` run counts too -- which also keeps the
    # state-file GC below from unlinking a live CLI run's crash-recovery state.
    in_progress = update_in_progress()

    # Detect failed/stale states.
    # Guard against false positives during the brief window at update end:
    # PID may die moments before the state file is updated to "done".
    # Use a 60s grace period on the state file timestamp.
    failed = (
        not in_progress
        and summary is not None
        and not summary.lower().startswith("success")
    )

    stale = False
    guard = None
    guard_remedy = None
    if not in_progress and state_exists and phase != "done":
        # Only declare stale if state file is older than 60s
        import time
        try:
            age = time.time() - _STATE_FILE.stat().st_mtime
            stale = age > 60
        except OSError:
            stale = True
        # Whether it still guards merged code: the card says so, shows the
        # guard's own remedy (a half-written tree's is not --post-merge, which
        # refuses one) and hides Retry. Asked once, only when a file exists and
        # no update is running.
        guard, _reason, guard_remedy = _state_guard_verdict()

    return jsonify({
        "in_progress": in_progress,
        "summary": summary,
        "escalation": escalation,
        "conflicts": conflicts,
        "phase": phase,
        "failed": failed,
        "stale": stale,
        "guards": guard not in (None, "safe"),
        "guard": guard,
        "guard_remedy": guard_remedy,
        "state_unreadable": state_unreadable,
    })
