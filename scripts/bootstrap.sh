#!/bin/bash
# Genesis full machine bootstrap.
# Run once after cloning on a new machine.
#
# Usage: ./scripts/bootstrap.sh [--force]
#
# Refuses to run while genesis-server is live (--force overrides): bootstrap
# is a setup/repair tool, not a deploy path — see lib/live_system_guard.sh.

set -euo pipefail

# A relative entrypoint puts CDPATH in play, and CDPATH is not merely noise here:
# `cd` SEARCHES it, so this capture could both collect an extra echoed line and
# resolve into a DIFFERENT checkout entirely. Clear CDPATH inside the
# substitution — remove the cause rather than the symptom. stderr stays visible
# so a genuine cd failure still speaks.
SCRIPT_DIR="$(unset CDPATH; cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GENESIS_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# Shared CPU probe for prebuilt binaries (#4730): check_avx2 lives in
# lib/cpu_probe.sh so bootstrap and host-setup probe identically.
# shellcheck source=lib/cpu_probe.sh
. "$SCRIPT_DIR/lib/cpu_probe.sh"

# HOME may be unset in some container environments; derive from passwd (uid,
# not whoami — robust when the name lookup is missing) and fail closed rather
# than proceed with HOME="" (which `set -u` would not catch).
if [[ -z "${HOME:-}" ]]; then
    HOME="$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6)" || HOME=""
    [ -n "$HOME" ] || { echo "ERROR: HOME is unset and could not be resolved from passwd." >&2; exit 1; }
    export HOME
fi

echo "=== Genesis Bootstrap ==="
echo "Genesis root: $GENESIS_ROOT"
echo

# ── Live-system guard — BEFORE anything mutating, including crash recovery.
# update.sh opts out via GENESIS_BOOTSTRAP_ALLOW_LIVE=1; humans use --force.
# shellcheck source=lib/live_system_guard.sh
. "$SCRIPT_DIR/lib/live_system_guard.sh"
# Test fence first: a test pointing this script at live state refuses here,
# before the live-system check's probes and everything after. No-op unless
# GENESIS_TEST_FENCE_LIVE_ROOTS is armed.
refuse_if_test_fenced_live "$GENESIS_ROOT" || exit 97
bootstrap_refuse_if_server_live "$@" || exit 3

# shellcheck source=lib/deploy_marker.sh
. "$SCRIPT_DIR/lib/deploy_marker.sh"
# shellcheck source=lib/deploy_checkout.sh
. "$SCRIPT_DIR/lib/deploy_checkout.sh"
# shellcheck source=lib/deploy_recovery.sh
. "$SCRIPT_DIR/lib/deploy_recovery.sh"

# BEGIN crash-recovery
UPDATE_STATE="$HOME/.genesis/update_state.json"
# A second argument "guard": the shared guard's message, printed just before,
# is the remedy (a half-written checkout, which --post-merge refuses), so the
# generic one is not added to it. "at-tag": the checkout is at the rollback tag,
# so on live the repair (scripts/deploy_candidates repair-move) is named too;
# every other refusal (a merge in progress, the forward "finish with
# --post-merge" case) is not one the repair heals.
_crash_recovery_refuse() {
    local _reason="$1" _current_branch _current_head
    _current_branch="$(git -C "$GENESIS_ROOT" symbolic-ref --short -q HEAD 2>/dev/null || true)"
    _current_head="$(git -C "$GENESIS_ROOT" rev-parse -q --verify 'HEAD^{commit}' 2>/dev/null || true)"
    echo "  REFUSE: $_reason." >&2
    echo "  Current branch/HEAD: ${_current_branch:-<detached>} @ ${_current_head:-<unreadable>}; rollback tag: ${ROLLBACK_TAG:-<missing>} @ ${rb_commit:-<unresolved>}." >&2
    if [ "${2:-}" != guard ]; then
        echo "  Resolve the checkout, then re-run scripts/bootstrap.sh; or finish forward with scripts/update.sh --post-merge (it refuses a half-written tree; then follow its message); or remove ~/.genesis/update_state.json once decided." >&2
        if [ "${2:-}" = at-tag ] && [ "${ORIGINAL_BRANCH:-}" = live ]; then
            echo "  On live, scripts/deploy_candidates repair-move puts a half-written checkout back to the rollback tag (it saves every path it changes first, and says when there is nothing to repair)." >&2
        fi
    fi
    exit 1
}

# The shared rule's verdict on the state (scripts/lib/update_state_guard.py):
# sets _guard_rc (10 = nothing to guard) and _guard_msg (its remedy, printed by
# whoever refuses on it).
_crash_state_guard() {
    _guard_rc=0
    _guard_msg="$(python3 -I -S "$SCRIPT_DIR/lib/update_state_guard.py" "$UPDATE_STATE" "$GENESIS_ROOT" 2>&1)" \
        || _guard_rc=$?
}

# Is update.lock held (an update still running: update.sh, or an engine it left
# orphaned, which keeps update.sh's fd; or a validation hold)? Opened read-only
# and only when it exists, so bootstrap never creates the lock.
_update_lock_held() {
    local _lock="${GENESIS_HOME:-$HOME/.genesis}/locks/update.lock" _fd _rc=0
    [ -e "$_lock" ] || return 1
    # Returns 2 when the lock cannot be opened: "maybe held", said apart so the
    # message names the real cause instead of waiting on a holder.
    exec {_fd}<"$_lock" || return 2
    flock -n "$_fd" || _rc=$?
    exec {_fd}<&-
    [ "$_rc" -ne 0 ]
}

# Is the state a pending merge conflict (scripts/lib/update_state_guard.py, the rule
# update.sh, deploy_code_only.sh and the dashboard share; its exit 3)?
_state_is_conflict_pending() {
    local rc=0
    python3 -I -S "$SCRIPT_DIR/lib/update_state_guard.py" "$UPDATE_STATE" "$GENESIS_ROOT" >/dev/null 2>&1 || rc=$?
    [ "$rc" -eq 3 ]
}

if [ -f "$UPDATE_STATE" ]; then
    echo "--- Detected interrupted update state file ---"
    ROLLBACK_TAG=""
    rb_commit=""
    if ! _state_fields="$(python3 - "$UPDATE_STATE" 2>/dev/null <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as f:
        state = json.load(f)
    if not isinstance(state, dict):
        raise ValueError("state is not an object")
    def text_field(key, default=""):
        value = state.get(key, default)
        if not isinstance(value, str):
            raise ValueError(f"{key} is not a string")
        return value
    pid = state.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int):
        raise ValueError("pid is not an integer")
    fields = [
        text_field("phase", "unknown"),
        str(pid),
        text_field("rollback_tag"),
        text_field("original_branch"),
        text_field("own_head"),
        text_field("deploy_head"),
        "1" if "original_branch" in state else "0",
        # Did the crashed update stop the server? (update.sh's _write_state
        # records the services it stopped; absent in old-format states.)
        "1" if isinstance(state.get("services_stopped"), list)
        and "genesis-server" in state["services_stopped"] else "0",
    ]
    # The live engine's move record (#3492): its target, or "" with none.
    move = state.get("live_move")
    live_to = ""
    if move is not None:
        live_to = move.get("to") if isinstance(move, dict) else None
        if not (isinstance(live_to, str) and len(live_to) in (40, 64)
                and set(live_to) <= set("0123456789abcdef")):
            raise ValueError("live_move.to is not a commit id")
    fields.append(live_to)
    # A hand move's own row (the live engine's, with no update.sh run).
    fields.append("1" if state.get("writer") == "deploy_candidates" else "0")
    if any(ord(char) < 0x20 for value in fields for char in value):
        raise ValueError("control character in state field")
    print("\x1f".join(fields))
except Exception:
    sys.exit(1)
PY
)"; then
        _crash_recovery_refuse "update state is unreadable"
    fi
    IFS=$'\x1f' read -r STATE_PHASE STATE_PID ROLLBACK_TAG ORIGINAL_BRANCH OWN_HEAD DEPLOY_HEAD ORIGINAL_BRANCH_PRESENT \
        STATE_SERVER_STOPPED LIVE_TO STATE_HAND_MOVE <<< "$_state_fields"

    # Is an update still running? update.sh holds update.lock for its whole run
    # (and an engine it ran keeps it through the inherited fd, even after
    # update.sh dies, #3492), so the lock is the answer, not the recorded pid,
    # which a zombie or a reused pid makes look alive. Held, it is update.sh's
    # own step only when the recorded pid is the one running it: update.sh names
    # its pid in GENESIS_BOOTSTRAP_UPDATE_PID on its bootstrap call, or bootstrap
    # is its direct child ($PPID is the recorded pid). The second is how the
    # update.sh before this check calls it (no token), and every install runs
    # that one once, against this bootstrap, on the update that brings it in. A
    # dead recorded pid cannot be bootstrap's running parent; a reused one could
    # only while the lock stays held without update.sh (an orphaned engine), a
    # window pid_max makes remote. Held
    # otherwise, bootstrap refuses: a hand-run bootstrap during a live update
    # (its parent is a shell) now refuses too, the safe direction (a validation
    # hold, flock -s, reads the same). Free, no update is running and the state
    # is a dead one's.
    _lock_rc=0
    _update_lock_held || _lock_rc=$?
    # update.sh's own call first: it goes on whether bootstrap can see the lock
    # as held (0) or cannot open it (2); update.sh holds it either way.
    if [ "$_lock_rc" -ne 1 ] && [ -n "$STATE_PID" ] \
        && { [ "${GENESIS_BOOTSTRAP_UPDATE_PID:-}" = "$STATE_PID" ] || [ "$PPID" = "$STATE_PID" ]; }; then
        echo "  Update process (pid $STATE_PID) is running this bootstrap in phase '$STATE_PHASE' — not interfering."
    elif [ "$_lock_rc" -eq 2 ]; then
        echo "  REFUSE: ${GENESIS_HOME:-$HOME/.genesis}/locks/update.lock cannot be opened (check its owner and mode), so whether an update still holds it is unknown: bootstrap does not run." >&2
        exit 1
    elif [ "$_lock_rc" -eq 0 ]; then
        echo "  REFUSE: an update holds update.lock (phase '$STATE_PHASE', recorded pid $STATE_PID) and did not start this bootstrap: it does not run under it." >&2
        echo "  Re-run scripts/bootstrap.sh once it has finished (nothing holds ${GENESIS_HOME:-$HOME/.genesis}/locks/update.lock); a validation hold (flock -s) reads the same." >&2
        exit 1
    elif [ "$STATE_PHASE" = "done" ]; then
        echo "  Update completed successfully — cleaning up state file."
        rm -f "$UPDATE_STATE"
    elif _state_is_conflict_pending; then
        # A merge-conflict exit (update.sh exit 2): nothing merged, and the state is
        # the resolver's anchor (its rollback tag and old commit) for the later
        # --post-merge. It is not a crash, so it is neither recovered nor recorded.
        echo "  An update stopped on merge conflicts (nothing was merged); its state is kept for the resolver."
    else
        if [ "${STATE_HAND_MOVE:-0}" = 1 ]; then
            echo "  A hand move of the live engine stopped (pid $STATE_PID; nothing holds update.lock); no update ran."
        else
            echo "  Update CRASHED in phase '$STATE_PHASE' (pid $STATE_PID; nothing holds update.lock)."
        fi
        if [ -z "$ROLLBACK_TAG" ] || ! git -C "$GENESIS_ROOT" check-ref-format "refs/tags/$ROLLBACK_TAG" >/dev/null 2>&1; then
            _crash_recovery_refuse "no valid rollback tag is recorded"
        fi
        rb_commit="$(git -C "$GENESIS_ROOT" rev-parse -q --verify "refs/tags/$ROLLBACK_TAG^{commit}" 2>/dev/null)" \
            || _crash_recovery_refuse "rollback tag $ROLLBACK_TAG cannot be resolved to a commit"

        current_branch="$(git -C "$GENESIS_ROOT" symbolic-ref --short -q HEAD 2>/dev/null || true)"
        if [ "$ORIGINAL_BRANCH_PRESENT" = "1" ]; then
            [ -n "$ORIGINAL_BRANCH" ] || _crash_recovery_refuse "the recorded original branch is empty"
            recovery_branch="$ORIGINAL_BRANCH"
        else
            recovery_branch="$current_branch"
        fi

        # update.sh aborts its own conflicted merges before exiting, so a
        # remaining MERGE_HEAD means a kill mid-merge or an external merge.
        # Aborting can discard subsequent work; leave that decision to the operator.
        recovery_git_dir="$(git -C "$GENESIS_ROOT" rev-parse --absolute-git-dir 2>/dev/null)" \
            || _crash_recovery_refuse "cannot read the git directory"
        if [ -e "$recovery_git_dir/MERGE_HEAD" ]; then
            _crash_recovery_refuse "a merge is in progress; save any edits you want to keep, run git -C \"$GENESIS_ROOT\" merge --abort yourself, then re-run scripts/bootstrap.sh"
        fi

        # The state does not say whether migrations ran or which database
        # snapshot matches, so neither a code rollback nor clearing the state is
        # safe once the update reached them. This comes before the "already at
        # the tag" branch: a no-delta update still runs activation when tier-2
        # work is pending, so it reaches these phases with HEAD at the tag.
        case "$STATE_PHASE" in
            migrations|health_check)
                _crash_recovery_refuse "the update died in phase '$STATE_PHASE', after its database migrations may have run; the code was left in place with the database it may have migrated (restore data/genesis.db.pre-update by hand only together with the old code)"
                ;;
            fetching|merging|bootstrap) ;;
            *)
                # update.sh writes only the phases above (and done, handled
                # earlier); anything else is a hand edit or another version.
                _crash_recovery_refuse "unknown update phase '$STATE_PHASE'"
                ;;
        esac

        if genesis_checkout_unmoved "$GENESIS_ROOT" "$rb_commit" "$recovery_branch"; then
            # In the merging phase, a checkout at the tag may still hold part of
            # what the update wrote: a fast-forward killed mid-write (HEAD
            # unmoved, files half new), or on `live` a rebuild's switch killed
            # partway (its move record in the row names the target; only the
            # two-dot range sees what a switch writes). Installing over it would
            # run half-written code. The shared guard decides
            # (scripts/lib/update_state_guard.py: tracked and flagged changes on
            # the paths the range writes, a tracked change elsewhere guards, and
            # the files the range adds), so its verdict and this
            # recovery cannot disagree, and recovery goes on ONLY on its exit
            # 10. Every other exit refuses with what it said: 4 is a half-written
            # tree, 0 a state it guards, and 1, 2, 126 or 127 a guard that
            # crashed or could not run (deploy_code_only.sh's rule).
            if [ "$STATE_PHASE" = "merging" ]; then
                _crash_state_guard
                if [ "$_guard_rc" -ne 10 ]; then
                    printf '%s\n' "${_guard_msg:-(the guard printed nothing; exit $_guard_rc)}" | sed 's/^/  /'
                    if [ "$_guard_rc" -eq 4 ]; then
                        _crash_recovery_refuse "the checkout is at $ROLLBACK_TAG but holds part of an update's checkout" guard
                    fi
                    if [ "$_guard_rc" -eq 6 ]; then
                        _crash_recovery_refuse "the update state cannot be finished forward (see above)" guard
                    fi
                    _crash_recovery_refuse "the update state guard did not clear this state (exit $_guard_rc)" at-tag
                fi
            fi
            dirty_paths=""
            if ! dirty_paths="$(genesis_tracked_dirty_paths "$GENESIS_ROOT")"; then
                dirty_paths="(status unreadable)"
            fi
            if [ -n "$dirty_paths" ]; then
                echo "  WARNING: tracked paths may be an interrupted merge's files or someone's edits; nothing was reset:"
                printf '%s\n' "$dirty_paths" | sed 's/^/    /'
            fi
            echo "  The checkout is already at $ROLLBACK_TAG on $recovery_branch; nothing to undo."
            _crash_code_action="unmoved"
            [ -z "$dirty_paths" ] || _crash_code_action="unmoved-dirty"
        elif [ "$ORIGINAL_BRANCH_PRESENT" != "1" ]; then
            _crash_recovery_refuse "old-format update state and the checkout has moved from its rollback tag"
        else
            case "$STATE_PHASE" in
                merging) ;;
                bootstrap)
                    # bootstrap.sh seeds the schema (create_all_tables) in this
                    # phase, so the database may already match the merged code.
                    _crash_recovery_refuse "the update died in phase 'bootstrap', which can change the database schema; the merged code was left in place with the database"
                    ;;
                *)
                    _crash_recovery_refuse "the checkout is not at the rollback tag of an update that stopped in phase '$STATE_PHASE' (a --post-merge's merged code, or a move by someone else); bootstrap does not tell which"
                    ;;
            esac
            # On `live` the move was a rebuild, and moving it back also means
            # putting back the git hooks the rebuild installed, which only
            # update.sh's own rollback does: bootstrap never rolls live back.
            # Decided before the own-head check, which on `live` cannot see the
            # rebuilt tip until update.sh adopts it (the move record names it).
            # A rollback checkout killed partway back to the tag leaves HEAD at
            # the tip with tag-side files written: the guard's half-written
            # verdict, which --post-merge refuses, so its message is the remedy.
            # A hand move's own row that started off `live` (a first rebuild
            # from main switches there) is judged by the guard too: its move ends
            # on `live`, and a half-written or finished move is never a case for
            # --post-merge. Any other verdict goes on to the checks below.
            if [ "${STATE_HAND_MOVE:-0}" = 1 ] && [ "$ORIGINAL_BRANCH" != live ] && [ -n "$LIVE_TO" ]; then
                _crash_state_guard
                if [ "$_guard_rc" -eq 4 ] || [ "$_guard_rc" -eq 6 ]; then
                    printf '%s\n' "$_guard_msg" | sed 's/^/  /'
                    _crash_recovery_refuse "a hand move of the live engine left its checkout half-written" guard
                fi
                if [ "$_guard_rc" -eq 10 ]; then
                    _crash_recovery_refuse "a hand move of the live engine finished here (no update ran); scripts/deploy_candidates repair-move clears its record" guard
                fi
                case "$_guard_rc" in
                    1 | 2 | 126 | 127)
                        # A guard that crashed or could not run: what it said is
                        # the only clue, and nothing below may act on no verdict.
                        printf '%s\n' "${_guard_msg:-(the guard printed nothing; exit $_guard_rc)}" | sed 's/^/  /'
                        _crash_recovery_refuse "the update state guard could not judge this hand move's row (exit $_guard_rc)" guard
                        ;;
                esac
            fi
            if [ "$ORIGINAL_BRANCH" = live ]; then
                _crash_state_guard
                if [ "$_guard_rc" -eq 4 ] || [ "$_guard_rc" -eq 6 ]; then
                    # 4 a half-written checkout, 6 one finishing forward would get
                    # wrong: the guard's message is the remedy either way.
                    printf '%s\n' "$_guard_msg" | sed 's/^/  /'
                    _crash_recovery_refuse "the update ran on live and its checkout cannot be finished as it is" guard
                fi
                if [ "${STATE_HAND_MOVE:-0}" = 1 ] && [ "$_guard_rc" -eq 10 ]; then
                    # A hand move's own row at its target: the move finished and
                    # nothing bootstraps it (--post-merge is not its remedy).
                    _crash_recovery_refuse "a hand move of the live engine finished here (no update ran); scripts/deploy_candidates repair-move clears its record" guard
                fi
                if genesis_checkout_unmoved "$GENESIS_ROOT" "$OWN_HEAD" "$ORIGINAL_BRANCH" \
                    || { [ -n "$LIVE_TO" ] && genesis_checkout_unmoved "$GENESIS_ROOT" "$LIVE_TO" "$ORIGINAL_BRANCH"; }; then
                    _crash_recovery_refuse "the update ran on live and the checkout is at its rebuilt tip; finish it with scripts/update.sh --post-merge (bootstrap never rolls live back)"
                fi
            fi
            # Only the exact head update.sh recorded as its own merge is undone.
            # It records that head the moment it adopts the merge, so a checkout
            # anywhere else (someone's commit or pull, another branch) is left.
            genesis_checkout_unmoved "$GENESIS_ROOT" "$OWN_HEAD" "$ORIGINAL_BRANCH" \
                || _crash_recovery_refuse "the checkout is not at the merge this update recorded as its own; refusing to change code it does not own"
            if ! genesis_rollback_checkout \
                "$GENESIS_ROOT" "$ROLLBACK_TAG" "$ORIGINAL_BRANCH" "$EPHEMERAL_BACKUP_ROOT" "$rb_commit"; then
                _crash_recovery_refuse "the non-forced rollback checkout was refused; code was left in place"
            fi
            echo "  Recovery checkout returned $ORIGINAL_BRANCH to $ROLLBACK_TAG."
            _crash_code_action="returned"
        fi

        # Record crash recovery
        echo "  Recording crash recovery in update_history..."
        DB_PATH="$GENESIS_ROOT/data/genesis.db"
        if [ -f "$DB_PATH" ]; then
            # Non-fatal, but never silent: a refused INSERT (a CHECK the database
            # has not been migrated past, a missing table, a quarantine) names its
            # error on stderr. Paths travel as argv/env, never spliced into source.
            if ! GENESIS_RECOVERY_DB="$DB_PATH" PYTHONPATH="$GENESIS_ROOT/src" \
                python3 - "$UPDATE_STATE" <<'PY'
import json
import os
import sqlite3
import sys
import uuid
from datetime import datetime, timezone

try:
    from genesis.db.integrity import assert_not_quarantined

    db_path = os.environ["GENESIS_RECOVERY_DB"]
    with open(sys.argv[1], encoding="utf-8") as f:
        state = json.load(f)
    if isinstance(state, dict) and state.get("writer") == "deploy_candidates":
        # A hand move's own row (the live engine's, no update.sh run): no
        # update crashed, so there is no update_history row to record.
        sys.exit(0)
    assert_not_quarantined(db_path)
    # One row per crashed update: the id is derived from what identifies that
    # run in its state, so a bootstrap killed after this commit but before the
    # state file is removed records nothing new when it re-reads the same state.
    # ON CONFLICT(id) only, never INSERT OR IGNORE: OR IGNORE would also swallow
    # a status CHECK this database has not been migrated past.
    run_key = json.dumps(
        [state.get(k) for k in ("pid", "started_at", "rollback_tag", "old_commit")]
    )
    row_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "genesis:update-crash:" + run_key))
    con = sqlite3.connect(db_path, timeout=5)
    try:
        with con:
            con.execute(
                "INSERT INTO update_history (id, old_tag, new_tag, old_commit, new_commit, "
                "status, rollback_tag, failure_reason, started_at, completed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
                (
                    row_id, state.get("old_tag", ""), "", state.get("old_commit", ""), "",
                    "crashed_recovered", state.get("rollback_tag", ""),
                    f"Crashed in phase: {state.get('phase', 'unknown')}",
                    state.get("started_at", ""), datetime.now(timezone.utc).isoformat(),
                ),
            )
    finally:
        con.close()
except Exception as e:
    print(
        f"  WARNING: failed to record crash recovery in update_history: {type(e).__name__}: {e}",
        file=sys.stderr,
    )
    sys.exit(1)
PY
            then
                echo "  WARNING: this crash recovery is NOT recorded in update_history (see the error above)." >&2
            fi
        fi

        # bootstrap never starts genesis-server. What restores a server the crashed
        # update stopped is the restart that update recorded it owed, before the
        # stop (update.sh, restart-owed; written below when the crashed update left
        # none), which only update.sh retires (#3451).
        # This reports the crash: update.sh's own failure record,
        # last_update_failure.json in its writer's format, which the dashboard
        # shows and the version collector alerts on (and then archives; the
        # restart does not depend on it). update.sh's recovery detection also reads
        # it, which an update.sh from before restart-owed relies on. Only when the
        # state says the server was stopped: a crash before the stop leaves an
        # operator's stop alone. An existing file (update.sh's own rollback record)
        # is never replaced.
        FAILURE_FILE="$HOME/.genesis/last_update_failure.json"
        if [ "$STATE_SERVER_STOPPED" = "1" ] && [ ! -e "$FAILURE_FILE" ]; then
            _crash_new_tag="untagged"
            _crash_new_commit=""
            if [ -n "$DEPLOY_HEAD" ]; then
                _crash_new_tag="$(git -C "$GENESIS_ROOT" describe --tags --match 'v*' --abbrev=0 "$DEPLOY_HEAD" 2>/dev/null || echo "untagged")"
                _crash_new_commit="$(git -C "$GENESIS_ROOT" rev-parse --short "$DEPLOY_HEAD" 2>/dev/null || true)"
            fi
            if python3 -I - "$UPDATE_STATE" "$FAILURE_FILE" "$_crash_new_tag" "$_crash_new_commit" \
                "$recovery_branch" "${_crash_code_action:-returned}" <<'PY'
import json
import sys
from datetime import datetime

state_path, failure_path, new_tag, new_commit, branch, action = sys.argv[1:]
with open(state_path, encoding="utf-8") as f:
    state = json.load(f)
phase = state.get("phase", "unknown")
rollback_tag = state.get("rollback_tag", "")
# What the recovery above did to the code: moved it back to the tag, found it
# there already, or found it there with tracked paths changed (left as they are).
done = {
    "returned": f"which returned the code to {rollback_tag}",
    "unmoved": f"which found the code still at {rollback_tag}",
    "unmoved-dirty": (
        f"which found the code at {rollback_tag} with tracked files changed, "
        "and left them as they are"
    ),
}[action]
# The keys and value types of update.sh's writer (_do_rollback, in lib/update_rollback.sh).
data = {
    "old_tag": state.get("old_tag", ""),
    "new_tag": new_tag,
    "old_commit": state.get("old_commit", ""),
    "new_commit": new_commit,
    "rollback_tag": rollback_tag,
    "reason": (
        f"Update crashed in phase '{phase}' after stopping genesis-server; "
        f"recovered by bootstrap.sh, {done}. "
        "genesis-server was not restarted; the next update restarts and health-checks it."
    ),
    "degraded_subsystems": "",
    "original_branch": branch,
    # The checkout is at the rollback tag (recovered above), and the rest of this
    # bootstrap reinstalls that code; not complete when tracked files differ.
    "rollback_complete": action != "unmoved-dirty",
    "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
}
# "x": never replace a file another writer created since the check above.
with open(failure_path, "x", encoding="utf-8") as f:
    json.dump(data, f, indent=4)
PY
            then
                echo "  genesis-server was stopped by the crashed update; the next update.sh run restarts and health-checks it."
            else
                echo "  WARNING: could not write $FAILURE_FILE; this crash is not reported as an update failure. genesis-server may still be down; start it with: systemctl --user start genesis-server.service" >&2
            fi
        fi

        # The restart the crashed update owes the server, when it left none: an
        # update.sh from before restart-owed writes none, and this recovery is then
        # the only thing that knows the server was stopped (the failure record above
        # is archived by the version collector; crashed_recovered is deliberately not
        # a recovery status, because a crash before the stop must not start a server
        # the operator stopped). Same file and format as update.sh's
        # _owe_server_restart. Only update.sh retires it, and only when its own
        # health check of genesis-server passes; no time or activation pays it.
        OWED_FILE="$HOME/.genesis/server_restart_owed.json"
        if [ "$STATE_SERVER_STOPPED" = "1" ] && [ ! -e "$OWED_FILE" ]; then
            # Durable, as update.sh's writer is: the temporary file is fsynced
            # before the rename and the directory after it.
            if python3 -I - "$OWED_FILE" "$STATE_PID" 2>/dev/null <<'PY'
import json
import os
import sys
from datetime import datetime

path, pid = sys.argv[1:]
tmp = path + ".tmp"
data = {
    "pid": int(pid),
    "started_at": "",
    "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
}
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
try:
    os.write(fd, (json.dumps(data) + "\n").encode())
    os.fsync(fd)
finally:
    os.close(fd)
os.replace(tmp, path)
dfd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
try:
    os.fsync(dfd)
finally:
    os.close(dfd)
PY
            then
                echo "  Recorded the restart the crashed update owes genesis-server."
            else
                rm -f "$OWED_FILE.tmp" 2>/dev/null || true
                # The state is the only durable evidence left that an update
                # stopped the server, so it is kept until the record is written.
                # Re-running this recovery is safe: the checkout is then at the
                # rollback tag, the history row is keyed to the run, and an
                # existing failure record is never replaced.
                _crash_recovery_refuse "could not write $OWED_FILE (the restart the crashed update owes genesis-server); the update state is kept so the next run can record it. Free space on $HOME/.genesis's disk or make it writable"
            fi
        fi

        rm -f "$UPDATE_STATE"
        rm -f "$HOME/.genesis/update_in_progress.pid"
        echo "  Crash recovery complete. Continuing bootstrap."
        echo ""
    fi
fi
# END crash-recovery

# --- Managed units: a run summary, and (run by hand) a refusal before any change ---
# update.sh hands us its summary file; run by hand we keep our own and print it at
# the end. A plain update.sh run has already refused a hand-edited unit before
# stopping the server (update.sh --post-merge does not: its merge already
# happened), so the check below is for a run by hand: it refuses here, after crash
# recovery (which never touches units) and before anything else changes. Under
# update.sh the render loop never overwrites an edited unit: it keeps and names it.
if [ -z "${GENESIS_DEPLOY_SUMMARY:-}" ]; then
    mkdir -p "$HOME/tmp"
    GENESIS_DEPLOY_SUMMARY="$(mktemp -p "$HOME/tmp" bootstrap-summary.XXXXXX)"
    _bootstrap_owns_summary=1
fi
export GENESIS_DEPLOY_SUMMARY
if [ -z "${GENESIS_BOOTSTRAP_ALLOW_LIVE:-}" ]; then
    _mu_rc=0
    _mu_out="$(python3 -I -S "$SCRIPT_DIR/lib/managed_units.py" check --repo "$GENESIS_ROOT" \
        --unit-dir "$HOME/.config/systemd/user" --upto HEAD --accept-legacy \
        --take "${GENESIS_TAKE_TEMPLATES:-}")" || _mu_rc=$?
    if [ "$_mu_rc" -eq 4 ]; then
        echo "REFUSED: these systemd units were edited by hand and would be overwritten:"
        printf '%s\n' "$_mu_out" | grep REFUSED || true
        echo "Nothing was changed. Move each change into ~/.config/systemd/user/<unit>.d/*.conf"
        echo "(a drop-in, which updates never touch), or replace it with the template, keeping"
        echo "a backup:  GENESIS_TAKE_TEMPLATES='<unit> ...' scripts/bootstrap.sh"
        # Only a summary file bootstrap created itself; a caller's is not ours.
        if [ "${_bootstrap_owns_summary:-0}" = "1" ]; then
            rm -f "$GENESIS_DEPLOY_SUMMARY"
        fi
        exit 4
    elif [ "$_mu_rc" -ne 0 ]; then
        echo "  WARNING: could not check the installed units for hand edits; any unit that"
        echo "  differs from its template will be kept rather than overwritten."
    fi
fi

# BEGIN live-repair-kit (#3492 D2; extracted by tests/test_scripts/test_live_repair_kit.py)
# The live-move repair kit, installed outside the checkout it may have to repair,
# from HEAD's blobs (never the working tree). After crash recovery, which refuses
# on a half-written tree (the old kit then stays, the version that wrote the
# state), and after the units check, which promises no change when it refuses.
python3 -I -S "$SCRIPT_DIR/lib/live_repair_kit.py" install "$GENESIS_ROOT" "$HOME" \
    || echo "  WARNING: the live-move repair kit was not installed; the installed one, if any, is kept."
# END live-repair-kit

# --- Prerequisites ---
echo "--- Checking and installing prerequisites ---"

# Detect package manager
if command -v apt-get &>/dev/null; then
    PKG_MGR="apt"
elif command -v dnf &>/dev/null; then
    PKG_MGR="dnf"
elif command -v yum &>/dev/null; then
    PKG_MGR="yum"
else
    PKG_MGR=""
fi

install_pkg() {
    local pkg_apt="$1"
    local pkg_dnf="${2:-$1}"
    local output rc
    if [[ -z "$PKG_MGR" ]]; then
        echo "  ERROR: No package manager found. Install $pkg_apt manually."
        return 1
    fi
    # `|| rc=$?` on every capture, NOT a bare assignment followed by `rc=$?`.
    # Under `set -e` (line 10) an assignment whose value is a command substitution
    # INHERITS that substitution's exit status and fires errexit, so a bare
    # `output=$(...)` never reaches a following `rc=$?` when the install fails —
    # the diagnostic block below would be dead code on the exact path it exists
    # for. MEASURED: a bare call to this function with a failing install printed
    # NOTHING and died; with `|| rc=$?` it prints the failure line and still
    # returns non-zero. (Every current call site happens to use `|| …`, which
    # disables errexit inside the function and hid this — so it was latent, not
    # live. The next bare call site would have lost the diagnostics silently.)
    rc=0
    if [[ "$PKG_MGR" == "apt" ]]; then
        output=$(sudo apt-get install -y -qq "$pkg_apt" 2>&1) || rc=$?
    else
        output=$(sudo "$PKG_MGR" install -y -q "$pkg_dnf" 2>&1) || rc=$?
    fi
    if [[ $rc -ne 0 ]]; then
        # Show the last meaningful line of output for diagnostics.
        # The `|| last_line=""` matters: `set -o pipefail` is also on, so when the
        # install produced only blank lines `grep -v` exits 1, the pipeline exits
        # 1, and this assignment would abort the function BEFORE the echo — losing
        # the very "no output" fallback written for that case.
        local last_line
        last_line=$(echo "$output" | grep -v '^\s*$' | tail -1) || last_line=""
        echo "  install failed (exit $rc): ${last_line:-no output}"
    fi
    return $rc
}

# TMPDIR management — /tmp may be a small tmpfs (512MB on containers).
# pip needs space for large wheels; redirect to ~/tmp/ if /tmp is tight.
_tmp_avail=$(df -BM /tmp 2>/dev/null | awk 'NR==2{gsub(/M/,"",$4); print $4}' || echo "0")
if [[ "${_tmp_avail:-0}" -lt 2048 ]]; then
    mkdir -p "$HOME/tmp"
    export TMPDIR="$HOME/tmp"
    echo "  /tmp is small (${_tmp_avail}MB free) — using $TMPDIR for pip downloads"
fi

# Update package index once before any installs
echo "  Updating package index..."
if [[ "$PKG_MGR" == "apt" ]]; then
    if ! timeout 120 sudo apt-get update -qq 2>/dev/null; then
        echo "  WARNING: Package index update failed — installs may use stale index"
    fi
elif [[ "$PKG_MGR" == "dnf" || "$PKG_MGR" == "yum" ]]; then
    # check-update exits 100 when updates are available — not an error
    sudo "$PKG_MGR" check-update -q 2>/dev/null; true
fi

# Python 3.12-3.14 required (upper bound mirrors pyproject's requires-python)
# shellcheck source=lib/python312.sh
. "$SCRIPT_DIR/lib/python312.sh"
if command -v python3.12 &>/dev/null; then
    echo "  Python: $(python3.12 --version)"
elif command -v python3 &>/dev/null && python3 -c "import sys; sys.exit(0 if (3, 12) <= sys.version_info[:2] < (3, 15) else 1)" 2>/dev/null; then
    if genesis_new_venv_wants_python312 "$GENESIS_ROOT/.venv" python3; then
        echo "  $(python3 --version) found, but Genesis is tested on 3.12 — installing python3.12..."
        # Installed further down for everything else, too late for this venv.
        command -v curl &>/dev/null || install_pkg curl || true
        if ! genesis_install_python312_uv; then
            echo "  WARNING: could not install python3.12; continuing on $(python3 --version), which CI does not test"
            # Survives update.sh's tail of this output.
            echo "python3.12 could not be installed; a new venv uses $(python3 --version). To retry, delete $GENESIS_ROOT/.venv and re-run." >> "$GENESIS_DEPLOY_SUMMARY" || true
        fi
    fi
    echo "  Python: $("$(genesis_python_bin)" --version)"
else
    _found_ver=$(python3 --version 2>/dev/null || echo "not found")
    echo "  Python 3.12-3.14 required (found: $_found_ver) — run install.sh to install it"
    echo "  Or install manually and re-run bootstrap."
    exit 1
fi
PYTHON_BIN=$(genesis_python_bin)
PYTHON_VERSION=$("$PYTHON_BIN" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')

# python3-venv (needed for venv creation on Debian/Ubuntu)
if [[ "$PKG_MGR" == "apt" ]]; then
    if ! "$PYTHON_BIN" -c "import ensurepip" &>/dev/null; then
        echo "  python3.${PYTHON_VERSION#*.}-venv not found — installing..."
        install_pkg "python${PYTHON_VERSION}-venv" || install_pkg python3-venv || {
            echo "ERROR: Could not install python3-venv."
            exit 1
        }
    fi
fi

# pip (may be missing on minimal installs)
if ! "$PYTHON_BIN" -m pip --version &>/dev/null; then
    echo "  pip not found — installing..."
    install_pkg python3-pip || { echo "WARNING: Could not install pip. Venv install may fail."; }
fi

# git
if ! command -v git &>/dev/null; then
    echo "  git not found — installing..."
    install_pkg git || { echo "ERROR: Could not install git."; exit 1; }
fi
echo "  git: $(git --version | head -1)"

# curl (health checks, backups, API calls)
if ! command -v curl &>/dev/null; then
    echo "  curl not found — installing..."
    install_pkg curl || { echo "ERROR: Could not install curl."; exit 1; }
fi

# jq (safety hook JSON parsing — required for PreToolUse hooks)
if ! command -v jq &>/dev/null; then
    echo "  jq not found — installing..."
    install_pkg jq || { echo "ERROR: Could not install jq."; exit 1; }
fi

# sqlite3 CLI (DB dumps in backup.sh, ad-hoc debugging)
# Package name: "sqlite3" on apt, "sqlite" on dnf/yum
if ! command -v sqlite3 &>/dev/null; then
    echo "  sqlite3 not found — installing..."
    install_pkg sqlite3 sqlite || echo "  WARNING: Could not install sqlite3. Ad-hoc DB queries will require Python."
fi

# gh (GitHub CLI — backup push, recon gatherer, release workflow, onboarding)
if ! command -v gh &>/dev/null; then
    echo "  gh not found — installing..."
    if ! install_pkg gh; then
        echo "  WARNING: gh unavailable — backup push, release workflow, and GitHub recon will not work."
        echo "           Install manually: https://github.com/cli/cli/blob/trunk/docs/install_linux.md"
    fi
fi

# ripgrep (portability checks, code search)
if ! command -v rg &>/dev/null; then
    echo "  ripgrep not found — installing..."
    install_pkg ripgrep || echo "  WARNING: Could not install ripgrep."
fi

# rclone (inbox sync via Dropbox)
if ! command -v rclone &>/dev/null; then
    echo "  rclone not found — installing..."
    install_pkg rclone || echo "  WARNING: Could not install rclone. Inbox sync will be unavailable."
fi

# ffmpeg (video processing skill)
if ! command -v ffmpeg &>/dev/null; then
    echo "  ffmpeg not found — installing..."
    install_pkg ffmpeg || echo "  WARNING: Could not install ffmpeg. Video processing will be unavailable."
fi

# Utility tools
for tool in unzip htop tmux tree; do
    if ! command -v "$tool" &>/dev/null; then
        echo "  $tool not found — installing..."
        install_pkg "$tool" || echo "  WARNING: Could not install $tool."
    fi
done

# Git identity (required for commits on fresh installs). The signed-in GitHub
# account's noreply address when gh has one, so a squash merge gets no
# Co-authored-by trailer and no machine name reaches a public commit. A name or
# email already set is kept; only the missing one is filled in.
# shellcheck source=scripts/lib/git_identity.sh
. "$SCRIPT_DIR/lib/git_identity.sh"
genesis_ensure_git_identity "$GENESIS_ROOT"

# Node.js >= 22 (required by the pinned Claude Code release), raised to the
# pinned GitNexus engine range (^22.18.0 || >=24.11.0) so an install does not
# strand GitNexus on a Node its pin refuses — see scripts/lib/gitnexus_version.sh.
_node_version_ok() {
    command -v node &>/dev/null || return 1
    local ver
    # Guarded for the same reason as install_pkg: a broken `node` makes this
    # pipeline non-zero under pipefail, and a bare assignment would abort the
    # caller instead of returning "not ok". Latent today (every call site is
    # `if _node_version_ok`), which is exactly how this class hides.
    ver=$(node --version 2>/dev/null | sed 's/^v//') || ver=""
    local major="${ver%%.*}" minor="${ver#*.}"
    minor="${minor%%.*}"
    [[ "$major" =~ ^[0-9]+$ && "$minor" =~ ^[0-9]+$ ]] || return 1
    { [[ "$major" -eq 22 && "$minor" -ge 18 ]] \
        || [[ "$major" -eq 24 && "$minor" -ge 11 ]] \
        || [[ "$major" -gt 24 ]]; } 2>/dev/null
}
if ! _node_version_ok; then
    if command -v node &>/dev/null; then
        echo "  Node.js $(node --version) is too old (need ^22.18.0 or >=24.11.0) — upgrading..."
    else
        echo "  Node.js not found — installing..."
    fi
    install_pkg nodejs || true
    if ! _node_version_ok; then
        echo "  WARNING: Node.js ^22.18.0 or >=24.11.0 not available. Claude Code will not work."
        echo "           Install via: curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -"
        echo "                        sudo apt-get install -y nodejs"
    fi
fi
if _node_version_ok; then
    echo "  Node: $(node --version)"
else
    echo "  Node: $(node --version 2>/dev/null || echo 'not available') (needs ^22.18.0 or >=24.11.0)"
fi

# --- Claude Code version pin (install or align to the pinned version) ---
# Node/npm are set up above. Align the local Claude Code to the repo pin so a
# bump reaches the container via `bootstrap.sh` too (not just install.sh).
# Non-fatal (`|| true`): `set -e` is active — a CC hiccup must not abort bootstrap.
_cc_env="$SCRIPT_DIR/lib/cc_version.sh"
if [ -f "$_cc_env" ]; then
    echo "--- Aligning Claude Code to pinned version ---"
    # shellcheck source=/dev/null
    source "$_cc_env"
    unset CC_SUPPRESSION_STATE
    cc_ensure_local || true
    # bootstrap must not abort on a CC hiccup (set -e is live), but it also must
    # not swallow the suppression outcome — this was the one caller with no
    # signal at all: `|| true` discarded the return code AND nothing read the
    # state, so bootstrap completed cleanly over a failed suppression check.
    # The shared predicate (scripts/lib/cc_version.sh), never a local list of
    # good states: a reader that did not know a new state would warn falsely.
    if ! cc_suppression_verified; then
        echo "  WARNING: CC auto-updater suppression not verified" \
             "(${CC_SUPPRESSION_STATE:-unverified}) — CC may self-update past" \
             "the pin; the daily genesis-cc-settings-align timer will retry" \
             "and its unit goes red if it cannot"
    fi
    cc_shadow_scan || true
fi

# bubblewrap (sandbox for codex exec — optional)
if ! command -v bwrap &>/dev/null; then
    echo "  bubblewrap not found — installing..."
    install_pkg bubblewrap || echo "  WARNING: Could not install bubblewrap. Codex sandbox will use bypass mode."
fi

# Codex CLI (optional — cross-vendor adversarial verification)
if _node_version_ok; then
    if ! command -v codex &>/dev/null; then
        echo "  Codex CLI not found — installing (optional)..."
        npm install -g @openai/codex 2>/dev/null || echo "  WARNING: Could not install Codex CLI. Adversarial verification will use CC invoker fallback."
    fi
    if command -v codex &>/dev/null; then
        echo "  Codex: $(codex --version 2>/dev/null || echo 'installed')"
        # Create default config if not present
        CODEX_CONFIG_DIR="$HOME/.codex"
        CODEX_CONFIG="$CODEX_CONFIG_DIR/config.toml"
        if [[ ! -f "$CODEX_CONFIG" ]]; then
            mkdir -p "$CODEX_CONFIG_DIR"
            cat > "$CODEX_CONFIG" <<'CODEXCFG'
model = "gpt-5.4"
model_reasoning_effort = "medium"
CODEXCFG
            echo "  Created default Codex config at $CODEX_CONFIG"
        fi
        echo "  NOTE: Run 'codex auth login' to enable cross-vendor adversarial verification"
    fi
fi
echo

# --- Code Intelligence Tools ---
echo "--- Installing code intelligence tools ---"

# codebase-memory-mcp (code graph — 66 languages)
# The kill-switch path resolves through the ONE shared site — an override via
# CODEBASE_MEMORY_MCP_DISABLE_FILE is honoured here the same way the launcher
# and indexer honour it, and an UNRESOLVABLE path refuses rather than falling
# through to an install the machine may have disabled.
_cbm_disable=""
if [ -r "$SCRIPT_DIR/lib/cbm_disable_file.sh" ]; then
    # shellcheck source=lib/cbm_disable_file.sh
    . "$SCRIPT_DIR/lib/cbm_disable_file.sh"
    _cbm_disable="$(genesis_cbm_disable_file 2>/dev/null)" || _cbm_disable=""
fi
# Setup is deliberately manual (configure needs a pinned binary); whether it is
# still owed is reported at the end of this run, after .mcp.json is rendered.

# GitNexus (blast radius, impact analysis, execution flows)
# Exact, shared pin — GitNexus index storage formats can change between
# releases. Installing an older binary after a newer rebuild makes the
# otherwise-healthy index unreadable. Bump only after index + query E2E.
_GITNEXUS_PIN_READY=0
_gitnexus_pin_file="$SCRIPT_DIR/lib/gitnexus_version.sh"
if [ -r "$_gitnexus_pin_file" ]; then
    # shellcheck source=lib/gitnexus_version.sh
    if source "$_gitnexus_pin_file"; then
        if [[ "${GENESIS_GITNEXUS_VERSION:-}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
            && declare -F genesis_gitnexus_node_supported >/dev/null \
            && declare -F genesis_gitnexus_resolve_binary >/dev/null \
            && declare -F genesis_gitnexus_installed_version >/dev/null \
            && declare -F genesis_gitnexus_installed_is_pinned >/dev/null \
            && declare -F genesis_gitnexus_ensure_pin >/dev/null; then
            _GITNEXUS_PIN_READY=1
        fi
    fi
fi
if [ "$_GITNEXUS_PIN_READY" -ne 1 ]; then
    echo "  WARNING: GitNexus pin metadata unavailable — GitNexus skipped (non-critical)"
elif ! genesis_gitnexus_node_supported; then
    echo "  WARNING: GitNexus ${GENESIS_GITNEXUS_VERSION} requires Node ^22.18.0 or >=24.11.0; found $(node --version 2>/dev/null || echo unavailable) — skipped"
else
    if ! genesis_gitnexus_resolve_binary >/dev/null; then
        echo "  GitNexus not found — installing reviewed pin..."
    else
        echo "  GitNexus: checking reviewed pin..."
    fi
    if genesis_gitnexus_ensure_pin; then
        :
    else
        _gitnexus_rc=$?
        if [ "$_gitnexus_rc" -eq 2 ]; then
            echo "  WARNING: newer GitNexus $(genesis_gitnexus_installed_version 2>/dev/null || echo unknown) left installed; refusing automatic downgrade to ${GENESIS_GITNEXUS_VERSION}"
        elif [ "$_gitnexus_rc" -eq 3 ]; then
            echo "  WARNING: unrecognized GitNexus version output left installed; refusing unsafe replacement with ${GENESIS_GITNEXUS_VERSION}"
        else
            echo "  WARNING: GitNexus install/upgrade failed (non-critical)"
        fi
    fi
    if genesis_gitnexus_resolve_binary >/dev/null; then
        if genesis_gitnexus_installed_is_pinned; then
            echo "  GitNexus: $(genesis_gitnexus_installed_version 2>/dev/null)"
        else
            echo "  WARNING: stale GitNexus $(genesis_gitnexus_installed_version 2>/dev/null || echo unknown) remains on disk but will not be registered or indexed"
        fi
    fi
fi

# Serena (Python LSP — symbols, references, rename)
if ! command -v uv &>/dev/null; then
    echo "  uv not found — installing..."
    # Download-to-temp before executing (see B9 note above): avoids running a
    # truncated installer if the transfer drops mid-stream.
    _uv_installer=$(mktemp 2>/dev/null) || _uv_installer=""
    if [[ -n "$_uv_installer" ]] \
        && curl -LsSf "https://astral.sh/uv/$GENESIS_UV_VERSION/install.sh" -o "$_uv_installer" 2>/dev/null; then
        sh "$_uv_installer" 2>/dev/null || echo "  WARNING: uv install failed (non-critical)"
    else
        echo "  WARNING: uv installer download failed (non-critical)"
    fi
    [[ -n "$_uv_installer" ]] && rm -f "$_uv_installer"
    export PATH="$HOME/.local/bin:$PATH"
fi
# shellcheck source=lib/serena_install.sh
. "$SCRIPT_DIR/lib/serena_install.sh"
if command -v uv &>/dev/null; then
    _install_serena
fi
if command -v serena &>/dev/null; then
    echo "  Serena: $(serena --version 2>/dev/null || echo 'installed')"
fi

# SkillSpector (NVIDIA — skill-security scanner; external dep, not vendored).
# The scheduled skill-security scan resolves the binary from this stable path.
SKILLSPECTOR_DIR="$HOME/.genesis/deps/skillspector"
if [[ ! -x "$SKILLSPECTOR_DIR/.venv/bin/skillspector" ]]; then
    echo "  SkillSpector not found — installing..."
    mkdir -p "$HOME/.genesis/deps"
    # timeout guards a hung TCP connection (else bootstrap stalls indefinitely on
    # this OPTIONAL dep); one retry rides out a transient blip. 300s ≈ 5x a normal
    # --depth 1 clone / small pip install; on failure bootstrap continues. B8.
    # A clone that dies mid-transfer leaves a PARTIAL .git, so clear the dir before
    # each attempt and gate on a completion marker (pyproject.toml/setup.py — a
    # populated worktree), NOT bare .git, else a partial clone wedges every future
    # run (skip-because-.git-exists → pip against an incomplete tree, forever).
    _ss_clone() { rm -rf "$SKILLSPECTOR_DIR"; timeout 300 git clone --depth 1 https://github.com/NVIDIA/SkillSpector.git "$SKILLSPECTOR_DIR" 2>/dev/null; }
    if [[ ! -f "$SKILLSPECTOR_DIR/pyproject.toml" && ! -f "$SKILLSPECTOR_DIR/setup.py" ]]; then
        _ss_clone || { sleep 2; _ss_clone; } \
            || echo "  WARNING: SkillSpector clone failed (skill-security scan will no-op until installed)"
    fi
    if [[ -f "$SKILLSPECTOR_DIR/pyproject.toml" || -f "$SKILLSPECTOR_DIR/setup.py" ]]; then
        "$PYTHON_BIN" -m venv "$SKILLSPECTOR_DIR/.venv" 2>/dev/null \
            && timeout 300 "$SKILLSPECTOR_DIR/.venv/bin/pip" install -q "$SKILLSPECTOR_DIR" 2>/dev/null \
            || echo "  WARNING: SkillSpector install failed (non-critical)"
    fi
fi
if [[ -x "$SKILLSPECTOR_DIR/.venv/bin/skillspector" ]]; then
    echo "  SkillSpector: installed at $SKILLSPECTOR_DIR/.venv/bin/skillspector"
fi

# OfficeCLI (iOfficeAI — high-fidelity .xlsx/.pptx/.docx renderer for the
# deliverable-builder skill; optional external binary, not vendored). The runtime
# capability probe (_init_office_deliverables) resolves this pinned path; absent
# → the skill falls back to pandoc/CSV and `office_deliverables` shows degraded.
OCLI_VERSION="1.0.143"
OCLI_DIR="$HOME/.genesis/deps/officecli"
# Arch → release asset. OfficeCLI ships linux x64 + arm64; any other arch skips
# (skill falls back to pandoc/CSV) — never fatal.
case "$(uname -m)" in
    x86_64)        OCLI_ARCH="x64" ;;
    aarch64|arm64) OCLI_ARCH="arm64" ;;
    *)             OCLI_ARCH="" ;;
esac
# Literal SHA256 pins — committed + review-gated. NOT fetched from the release's
# SHA256SUMS: that is trust-on-first-use (a compromised release swaps binary AND
# checksum in lockstep). Bump these deliberately whenever OCLI_VERSION changes.
OCLI_SHA256_x64="6a29c598a789b57c92c03e560907d3f131a4bd0a068785b1d338a86fc31a58a7"  # pragma: allowlist secret  (public release checksum, not a secret)
OCLI_SHA256_arm64="c50298e4698fcd1b15fe1a0f096405ad260b5c84d4440882582d0bba1e57bd49"  # pragma: allowlist secret  (public release checksum, not a secret)
if [[ -z "$OCLI_ARCH" ]]; then
    echo "  OfficeCLI: unsupported arch $(uname -m) — skipping (deliverable-builder uses pandoc/CSV)"
elif ! check_avx2; then
    # Optional binary: a CPU that cannot run it skips like an unsupported
    # arch (above), never aborts the whole bootstrap for it. SIGILL is
    # never the error message — the requirement is named here (#4730).
    # Quarantine an already-installed copy: the runtime selects the pinned
    # path by existence + exec-bit + checksum alone, so leaving a verified
    # binary in place would still report OfficeCLI ok on a CPU that
    # SIGILLs on it. Remove it, as the checksum/smoke refusals below do.
    rm -f "$OCLI_DIR/officecli-linux-$OCLI_ARCH"
    echo "  OfficeCLI: skipping — needs AVX2 (x86-64-v3); this CPU lacks it (deliverable-builder uses pandoc/CSV)"
    # Survives update.sh's tail of this output (see the Python path below),
    # so an update run still names the refusal.
    echo "OfficeCLI unavailable: needs AVX2 (x86-64-v3); this CPU lacks it, so no OfficeCLI binary was kept or installed (deliverable-builder uses pandoc/CSV)." >> "$GENESIS_DEPLOY_SUMMARY" || true
else
    OCLI_BIN="$OCLI_DIR/officecli-linux-$OCLI_ARCH"
    _ocli_sha_var="OCLI_SHA256_$OCLI_ARCH"; OCLI_SHA256="${!_ocli_sha_var}"
    # Trust the on-disk binary ONLY if it matches the committed literal hash.
    # This is the idempotency guard AND the anti-tamper check in one: a matching
    # hash means it's exactly the pinned version (skip), while a stale binary from
    # an older pin, or a tampered one that merely reports the right --version,
    # fails the hash and gets re-fetched. (Version-awareness falls out for free —
    # a version bump changes the pinned hash, so the old binary no longer matches.)
    _ocli_verify() { [[ -f "$OCLI_BIN" ]] && echo "${OCLI_SHA256}  ${OCLI_BIN}" | sha256sum -c - >/dev/null 2>&1; }
    if _ocli_verify; then
        chmod +x "$OCLI_BIN"  # ensure executable even on the already-verified path
    else
        echo "  OfficeCLI $OCLI_VERSION ($OCLI_ARCH) not present/verified — installing..."
        mkdir -p "$OCLI_DIR"
        OCLI_URL="https://github.com/iOfficeAI/OfficeCLI/releases/download/v${OCLI_VERSION}/officecli-linux-${OCLI_ARCH}"
        # curl is PRIMARY: a public release asset needs no auth, so it works on a
        # fresh install with no gh login. gh is the fallback. timeout guards a hung
        # connection (~35MB binary; 300s is generous); one retry rides out a blip.
        _ocli_fetch() {
            rm -f "$OCLI_BIN"
            timeout 300 curl -fSL "$OCLI_URL" -o "$OCLI_BIN" 2>/dev/null \
                || ( cd "$OCLI_DIR" && timeout 300 gh release download "v${OCLI_VERSION}" \
                        --repo iOfficeAI/OfficeCLI --pattern "officecli-linux-${OCLI_ARCH}" --clobber 2>/dev/null )
        }
        _ocli_fetch || { sleep 2; _ocli_fetch; } \
            || echo "  WARNING: OfficeCLI download failed (deliverable-builder uses pandoc/CSV until installed)"
        # Verify the freshly-downloaded binary against the committed pin; refuse on mismatch.
        if _ocli_verify; then
            chmod +x "$OCLI_BIN"
        elif [[ -f "$OCLI_BIN" ]]; then
            rm -f "$OCLI_BIN"
            echo "  WARNING: OfficeCLI checksum mismatch — refusing binary (deliverable-builder uses pandoc/CSV)"
        fi
    fi
    if [[ -x "$OCLI_BIN" ]]; then
        # Post-verify smoke test (#4730): a checksum-matching binary that
        # cannot execute (e.g. SIGILL) must not be reported as installed.
        # Optional binary, so refuse it and fall back — never exit 1 here.
        # The probe runs in an enclosing command group whose output is
        # redirected, and the warning stays outside it: redirecting the
        # binary alone does not stop the parent shell printing its own
        # "Illegal instruction" diagnostic when the child dies by SIGILL,
        # and SIGILL is never the error message (#4730).
        if ! { "$OCLI_BIN" --version; } >/dev/null 2>&1; then
            echo "  WARNING: OfficeCLI --version check failed — binary may be corrupted or incompatible (deliverable-builder uses pandoc/CSV)" >&2
            rm -f "$OCLI_BIN"
            # Survives update.sh's tail of this output (see the Python path
            # below), so an update run still names the refusal.
            echo "OfficeCLI unavailable: --version check failed — binary may be corrupted or incompatible, so it was removed (deliverable-builder uses pandoc/CSV)." >> "$GENESIS_DEPLOY_SUMMARY" || true
        else
            echo "  OfficeCLI: installed at $OCLI_BIN ($OCLI_VERSION)"
        fi
    fi
fi
echo

# --- Python venv ---
echo "--- Setting up Python venv ---"
VENV_DIR="$GENESIS_ROOT/.venv"
if [[ ! -d "$VENV_DIR" ]] || [[ ! -x "$VENV_DIR/bin/python" ]] || [[ ! -x "$VENV_DIR/bin/pip" ]]; then
    [[ -d "$VENV_DIR" ]] && { echo "  Existing venv is broken — recreating..."; rm -rf "$VENV_DIR"; }
    echo "  Creating venv (using $PYTHON_BIN)..."
    "$PYTHON_BIN" -m venv "$VENV_DIR"
fi
if ! genesis_upgrade_uv_python "$VENV_DIR"; then
    echo "  WARNING: could not finish upgrading uv's Python: ${GENESIS_UV_PYTHON_ERROR:-no reason given}"
    # These survive update.sh's tail of this output.
    echo "uv's Python could not be fully upgraded (${GENESIS_UV_PYTHON_ERROR:-no reason given}); the next update that applies a change tries again." >> "$GENESIS_DEPLOY_SUMMARY" || true
fi
if [ -n "${GENESIS_UV_PYTHON_MOVED:-}" ]; then
    echo "  uv's Python: $GENESIS_UV_PYTHON_MOVED"
    echo "uv's Python moved: $GENESIS_UV_PYTHON_MOVED. Until they restart, a Claude Code session started before this cannot use the payment vault, and the graph census cannot prove its memory servers." >> "$GENESIS_DEPLOY_SUMMARY" || true
fi
if [ -n "${GENESIS_UV_MOVED:-}" ]; then
    echo "uv moved to the pinned version: $GENESIS_UV_MOVED." >> "$GENESIS_DEPLOY_SUMMARY" || true
fi
if [ -n "${GENESIS_UV_BEHIND:-}" ]; then
    echo "uv is at $GENESIS_UV_BEHIND, below the pinned $GENESIS_UV_VERSION, and could not update itself, so its Python may lag." >> "$GENESIS_DEPLOY_SUMMARY" || true
fi
if [ -n "${GENESIS_UV_PIN_STALE:-}" ]; then
    echo "The pinned uv ($GENESIS_UV_VERSION) is over $GENESIS_UV_PIN_MAX_AGE_DAYS days old, so hosts on uv's Python may lag on patches. It moves by a reviewed change to scripts/lib/python312.sh; an edit on this host would stop the next update." >> "$GENESIS_DEPLOY_SUMMARY" || true
fi

# --- Graph engine (FalkorDB) provisioning ---
# BEFORE the editable install: pyproject.toml declares the same falkordblite
# pin, so installing the hash-pinned wheel first is what makes the editable
# install find it satisfied instead of fetching it on TLS alone. Except for the
# two refusals below (the OS floor, and a hash-pinned wheel that did not
# install), the same guarded-source contract as the resilience libs:
# provisioning itself never aborts bootstrap. The engine (redis-server,
# redis-cli and the module) lands in the venv, is verified against the digests
# committed in lib/falkordb-engine-digests.txt, and is copied to the
# version-tag dir under ~/.genesis/deps/falkordb that the unit runs; nothing
# about the system changes. The unit rendered below is
# left DISABLED, so a box where the engine check fails (after the hashed wheel
# installed) is fully functional — the memory graph keeps using its in-process
# NetworkX projection.
echo "--- Graph engine (optional) ---"
if [[ -f "$SCRIPT_DIR/lib/falkordb_install.sh" ]]; then
    # shellcheck source=lib/falkordb_install.sh
    source "$SCRIPT_DIR/lib/falkordb_install.sh"
    # The one hard stop here (owner ruling): below the OS floor the editable
    # install below cannot succeed, because pyproject.toml declares the wheel and
    # pip would fall back to compiling the engine from source. Refuse in one
    # line instead, before the package install changes anything.
    if ! falkordb_os_floor_ok; then
        echo "  ERROR: $(falkordb_os_floor_message)." >&2
        echo "         Stopping before the package install." >&2
        exit 1
    fi
    falkordb_provision "$VENV_DIR"
    # The second hard stop (owner ruling): the hash-pinned wheel was refused, and
    # the editable install below would fetch the same mandatory wheel with no
    # hash check. A network failure stops here exactly as that install would.
    if [[ "${FALKORDB_PIP_REFUSED:-}" == "1" ]]; then
        echo "  ERROR: the graph engine's hash-pinned wheel did not install (see above)." >&2
        echo "         Stopping before the package install, which would fetch it unverified." >&2
        exit 1
    fi
else
    echo "  WARNING: lib/falkordb_install.sh missing — skipping graph-engine provisioning"
    # Nothing could be verified, so the unit is neither rendered nor rewritten.
    falkordb_unit_keep_existing() { FALKORDB_KEEP_REASON="unverified"; return 0; }
fi
echo

echo "  Syncing dependencies..."
# Worktree guard + editable install + import verification — shared with
# install.sh so the guard can't drift between the two entry points.
# shellcheck source=lib/venv_setup.sh
. "$SCRIPT_DIR/lib/venv_setup.sh"
_ei_rc=0
editable_install_guarded "$GENESIS_ROOT" "$VENV_DIR" || _ei_rc=$?
if [ "$_ei_rc" -eq 1 ]; then
    # Blocked: bootstrap from a worktree would poison the system-wide
    # editable install — abort instead of continuing half-configured.
    exit 1
elif [ "$_ei_rc" -ne 0 ]; then
    echo "  FAIL: pip install completed but Genesis is not importable."
    echo "  Re-run: $VENV_DIR/bin/pip install -e $GENESIS_ROOT --verbose"
    exit 1
fi
# The browser packages, after the core and never fatal: a browser package that
# cannot install leaves the browser tools refusing with the repair step, not a
# half-configured machine. The engine and Chromium download later, in
# genesis-browser-stack.service, started below once the units are rendered.
echo "  Syncing browser packages..."
install_browser_extra "$GENESIS_ROOT" "$VENV_DIR" \
    || echo "  WARNING: browser packages incomplete (non-fatal; the browser tools say what to repair)"
# The test and payments extras, the same way: after the core, never fatal. An
# install runs its own test suite, and the card vault needs the payments packages.
echo "  Syncing test and payments packages..."
install_runtime_extras "$GENESIS_ROOT" "$VENV_DIR" \
    || echo "  WARNING: test/payments packages incomplete (non-fatal; see above)"
install_transcript_analytics_extra "$GENESIS_ROOT" "$VENV_DIR" \
    || echo "  WARNING: optional transcript analytics packages could not be installed"
echo

# --- Skill-security trusted baseline ---
# Bless the skills installed the FIRST time bootstrap runs, so the scheduled
# scan files findings only for NEW/untrusted skills (a raw scan flags ~every
# capable skill as CRITICAL). --if-missing: bootstrap runs on every update, and
# re-seeding here would silently bless every skill added since the last one.
# Trusting a new skill is a deliberate act: add its name to the allowlist.
echo "--- Seeding skill-security trusted allowlist ---"
"$VENV_DIR/bin/python" -m genesis.security.skill_scan --seed-trusted --if-missing 2>&1 | tail -1 || true
echo

# --- Baseline procedures ---
# Seed procedural_memory with battle-tested baseline procedures (CORE/LIBRARY,
# deterministic IDs, idempotent upsert) and regenerate the PreToolUse advisor's
# trigger cache from the DB. Without this the shipped advisor cache references
# procedure IDs that aren't DB rows, so advisory surfacing isn't tracked.
echo "--- Seeding baseline procedures ---"
# Non-fatal, but surface a failure instead of swallowing it (a silent miss would
# leave advisory surfacing untracked with no signal). Capture, then check for the
# success line rather than relying on the exit code through the pipe.
# Defense-in-depth (incident IR-2): bound the seed with `timeout 300`. Seeding
# normally finishes in seconds; if the DB write lock is ever contended (a mid-
# deploy server revival deadlocked it, hanging bootstrap ~30 min silently), fail
# FAST at 5 min — the `|| true` keeps it non-fatal and the WARNING below fires.
SEED_OUT="$(timeout 300 "$VENV_DIR/bin/python" "$GENESIS_ROOT/scripts/seed_procedures.py" 2>&1)" || true
echo "$SEED_OUT" | tail -2
if ! echo "$SEED_OUT" | grep -q "Seeded .* procedures"; then
    echo "  WARNING: baseline procedure seeding did not complete — advisor surfacing tracking may be degraded."
fi
echo

# --- Secrets ---
echo "--- Checking secrets ---"
# shellcheck source=lib/secrets_path.sh
. "$SCRIPT_DIR/lib/secrets_path.sh"
SECRETS_FILE="$(genesis_secrets_path "$GENESIS_ROOT")"
if [[ -f "$SECRETS_FILE" ]]; then
    echo "  secrets.env exists"
else
    if [[ -f "$GENESIS_ROOT/secrets.env.example" ]]; then
        mkdir -p -m 0700 "$(dirname "$SECRETS_FILE")"
        cp "$GENESIS_ROOT/secrets.env.example" "$SECRETS_FILE"
        chmod 600 "$SECRETS_FILE"
        echo "  Copied secrets.env.example -> secrets.env"
        echo "  *** EDIT secrets.env NOW with your API keys ***"
    else
        echo "  WARNING: No secrets.env or secrets.env.example found"
    fi
fi
echo

# --- Identity seed files (auto-generated at runtime, gitignored) ---
echo "--- Checking identity seed files ---"
for f in TRIAGE_CALIBRATION.md USER_KNOWLEDGE.md USER.md; do
    if [[ ! -f "$GENESIS_ROOT/src/genesis/identity/$f" ]]; then
        if [[ -f "$GENESIS_ROOT/src/genesis/identity/$f.example" ]]; then
            cp "$GENESIS_ROOT/src/genesis/identity/$f.example" "$GENESIS_ROOT/src/genesis/identity/$f"
            echo "  Copied $f.example -> $f"
        fi
    else
        echo "  $f exists"
    fi
done
echo

# --- Claude Code project config ---
echo "--- Setting up Claude Code config ---"
"$VENV_DIR/bin/python" "$GENESIS_ROOT/scripts/setup_claude_config.py"
echo

# --- Launchers ---
echo "--- Verifying launchers ---"
for launcher in "$GENESIS_ROOT/.claude/hooks/genesis-hook" "$GENESIS_ROOT/.claude/mcp/run-mcp-server"; do
    if [[ -f "$launcher" ]]; then
        chmod +x "$launcher"
        echo "  OK: $(basename "$launcher")"
    else
        echo "  WARNING: Launcher not found: $launcher"
    fi
done
echo

# --- Install identity (stable per-install UUID) ---
# Materialize ~/.genesis/install.json so the prepare-commit-msg hook can
# stamp the Install: trailer from its first commit. Owned by
# genesis.contribution.identity (create-on-first-access); non-fatal.
echo "--- Ensuring install identity ---"
if "$VENV_DIR/bin/python" -c "from genesis.contribution.identity import get_install_id; print(get_install_id()[:8])" 2>/dev/null; then
    echo "  Install identity present"
else
    echo "  WARNING: could not materialize install identity (non-fatal)"
fi
echo

# --- Release fingerprints (install-specific leak-detection patterns) ---
# Generate ~/.genesis/release-fingerprints.txt from local config so the
# contribution sanitizer + pre-push/commit-msg hooks match THIS install's
# private strings — WITHOUT any private byte living in tracked source (the
# public tree ships only generic CLASS patterns). Non-fatal: a fresh clone
# with no local config produces a valid header-only file and never aborts
# setup. Secret-sync (pushing the patterns to the public repo's
# GENESIS_PRIVATE_PATTERNS Actions secret, which the CI private-scan reads) is
# OPT-IN via GENESIS_SYNC_PRIVATE_PATTERNS=1 — pushing install-private data to
# GitHub should be a deliberate choice, not an unconditional setup side effect.
echo "--- Generating release fingerprints ---"
if [[ "${GENESIS_SYNC_PRIVATE_PATTERNS:-0}" == "1" ]]; then
    _fp_args="--sync-secret"
else
    _fp_args="--write"
fi
if "$VENV_DIR/bin/python" -m genesis.contribution.fingerprints "$_fp_args"; then
    :
else
    echo "  WARNING: could not generate release fingerprints (non-fatal — generic class patterns still protect)"
fi
echo

# --- Git hooks (worktree safety, push guards) ---
echo "--- Installing git hooks ---"
HOOKS_SRC="$GENESIS_ROOT/scripts/hooks"
# Handle both regular repos (.git/hooks) and worktrees (.git is a file)
GIT_COMMON_DIR=$(cd "$GENESIS_ROOT" && _gcd=$(git rev-parse --git-common-dir 2>/dev/null) && cd "$_gcd" && pwd || echo "")
if [[ -n "$GIT_COMMON_DIR" ]] && [[ -d "$GIT_COMMON_DIR/hooks" ]]; then
    HOOKS_DST="$GIT_COMMON_DIR/hooks"
elif [[ -d "$GENESIS_ROOT/.git/hooks" ]]; then
    HOOKS_DST="$GENESIS_ROOT/.git/hooks"
else
    echo "  WARNING: .git/hooks not found — skipping"
    HOOKS_DST=""
fi
if [[ -n "$HOOKS_DST" ]]; then
    # Phase 6: prefer sync-hooks.sh if available — it handles the
    # full set (HOOKS_TO_SYNC in sync-hooks.sh) + helper scripts
    # (emit_bugfix_audit.py) + version tracking via
    # .genesis-hook-versions. Legacy loop remains as a fallback for
    # very old installs that don't have sync-hooks.sh yet.
    if [[ -x "$HOOKS_SRC/sync-hooks.sh" ]]; then
        "$HOOKS_SRC/sync-hooks.sh" --quiet || echo "  WARNING: sync-hooks.sh exited non-zero (may be user-modified — leaving alone)"
        echo "  + hooks synced via sync-hooks.sh"
    else
        for hook in pre-commit pre-push pre-merge-commit; do
            if [[ -f "$HOOKS_SRC/$hook" ]]; then
                cp "$HOOKS_SRC/$hook" "$HOOKS_DST/$hook"
                chmod +x "$HOOKS_DST/$hook"
                echo "  + $hook"
            fi
        done
    fi
fi
echo

# --- MCP Server Registration (Code Intelligence) ---
echo "--- Registering code intelligence MCP servers ---"
# _register_mcp lives in scripts/lib/mcp_register.sh — shared with install.sh
# so fresh installs and updates register (and drift-heal) identically.
# shellcheck source=lib/mcp_register.sh
. "$SCRIPT_DIR/lib/mcp_register.sh"

if [ -x "$GENESIS_ROOT/.claude/mcp/run-gitnexus" ]; then
    _register_mcp "gitnexus" "user" "$GENESIS_ROOT/.claude/mcp/run-gitnexus" "mcp"
fi
# Register managed setup even without a PATH provider. Registration never
# activates it; the launcher requires immutable settings and native enablement.
_register_mcp "codebase-memory-mcp" "user" "$GENESIS_ROOT/.claude/mcp/run-codebase-memory"
if _serena_registration_available; then
    # `-s project` writes .mcp.json keyed to the git-root of the CURRENT dir (no
    # flag overrides this), so register from the repo root regardless of the
    # caller's cwd — else bootstrap run from elsewhere writes to the wrong repo. B5.
    ( cd "$GENESIS_ROOT" && _register_serena "$GENESIS_ROOT" )
fi
# grep-app (grep.app) — literal/regex code search over ~1M public GitHub repos.
# Registered as `grep-app`, NOT the `grep` that grep.app's own docs use: a name
# Genesis owns is one whose entries it can safely heal, and it leaves an
# operator's own `grep` server alone.
# No API key and no local binary: it is a REMOTE server, so there is nothing to
# gate on `command -v`. User scope so it reaches worktree sessions too, which is
# where most work here happens; project scope would cover only the main tree.
# Registering does not start anything and costs nothing when unused.
_register_mcp_http "grep-app" "user" "$GENESIS_GREP_MCP_URL"
echo

# --- Code Intelligence Indexing ---
# No indexer spawns here: setup_claude_config.py (invoked earlier) queues an
# index-request marker (scripts/lib/index_marker.py) that the idle-gated runner
# (genesis-code-intel.timer -> scripts/code_intel_runner.sh) consumes when the
# box is quiet. Inline full-mode spawns on every bootstrap once wedged the
# container in a D-state I/O storm; all indexing now flows through the queue.
echo "--- Code intelligence indexing: queued for the idle-gated runner ---"
echo

# --- Timezone ---
echo "--- Configuring timezone ---"
# Read from secrets.env if set, otherwise prompt
GENESIS_TIMEZONE=""
if [[ -f "$SECRETS_FILE" ]]; then
    # Check both USER_TIMEZONE (canonical) and GENESIS_TIMEZONE (alias)
    GENESIS_TIMEZONE=$(grep -oP '^USER_TIMEZONE=\K.*' "$SECRETS_FILE" 2>/dev/null || true)
    [[ -z "$GENESIS_TIMEZONE" ]] && GENESIS_TIMEZONE=$(grep -oP '^GENESIS_TIMEZONE=\K.*' "$SECRETS_FILE" 2>/dev/null || true)
fi
if [[ -z "$GENESIS_TIMEZONE" ]]; then
    CURRENT_TZ=$(timedatectl show -p Timezone --value 2>/dev/null || echo "UTC")
    if [[ -t 0 ]]; then
        # Interactive — ask the user
        echo "  Current timezone: $CURRENT_TZ"
        read -rp "  Enter timezone (e.g. UTC) or press Enter to keep [$CURRENT_TZ]: " INPUT_TZ
        GENESIS_TIMEZONE="${INPUT_TZ:-$CURRENT_TZ}"
    else
        # Non-interactive — use current or UTC
        GENESIS_TIMEZONE="$CURRENT_TZ"
        echo "  Using timezone: $GENESIS_TIMEZONE (non-interactive)"
    fi
fi
# Validate the resolved timezone against the system's known zones — but only when
# timedatectl can enumerate them (a minimal image may not), so we never force UTC
# on a box we simply couldn't validate against. B6.
if command -v timedatectl &>/dev/null; then
    _tz_list=$(timedatectl list-timezones 2>/dev/null || true)
    if [[ -n "$_tz_list" ]] && ! grep -qxF "$GENESIS_TIMEZONE" <<<"$_tz_list"; then
        echo "  WARNING: '$GENESIS_TIMEZONE' is not a recognized timezone — falling back to UTC"
        GENESIS_TIMEZONE="UTC"
    fi
fi
if command -v timedatectl &>/dev/null; then
    sudo timedatectl set-timezone "$GENESIS_TIMEZONE" 2>/dev/null && \
        echo "  System timezone set to $GENESIS_TIMEZONE" || \
        echo "  WARNING: Could not set timezone (sudo required). Set manually: sudo timedatectl set-timezone $GENESIS_TIMEZONE"
else
    echo "  WARNING: timedatectl not found. Set timezone manually."
fi
# Persist to secrets.env for future runs
if [[ -f "$SECRETS_FILE" ]] && ! grep -q "^GENESIS_TIMEZONE=" "$SECRETS_FILE" 2>/dev/null; then
    # Ensure a trailing newline before appending, else a secrets.env that doesn't
    # end in \n concatenates the new key onto the last existing line. B7.
    [[ -s "$SECRETS_FILE" && -n "$(tail -c1 "$SECRETS_FILE")" ]] && printf '\n' >> "$SECRETS_FILE"
    echo "GENESIS_TIMEZONE=$GENESIS_TIMEZONE" >> "$SECRETS_FILE"
    echo "  Saved to secrets.env"
fi
echo

# --- Runtime state ---
echo "--- Initializing runtime state ---"
mkdir -p "$HOME/.genesis"
# The setup-complete marker is written at the VERY END (after "Bootstrap
# complete"), NOT here: it gates the fresh-install onboarding prompt
# (genesis_session_context.py) and ego cadence, so a bootstrap that crashes
# mid-run must not leave the box looking fully onboarded. B1.

# SQLite data dir — set nodatacow (chattr +C) at creation. On btrfs, CoW +
# SQLite WAL means write-amplification and chronic fragmentation; the flag only
# takes effect on files created AFTER it is set on the directory, so it must be
# applied before the first DB write. Best-effort: non-btrfs filesystems refuse
# it harmlessly (the awareness tick's nodatacow drift check backstops btrfs).
mkdir -p "$GENESIS_ROOT/data"
chattr +C "$GENESIS_ROOT/data" 2>/dev/null || true

# CC temp directory (keeps /tmp clean — CC uses TMPDIR)
CC_TMP_DIR="$HOME/.genesis/cc-tmp"
mkdir -p "$CC_TMP_DIR"
chmod 700 "$CC_TMP_DIR"

# Watchgod config. The watchgod (scripts/tmp_watchgod.sh) guards whole
# filesystems and measures cc-tmp's real capacity itself — statvfs plus the
# btrfs quota on the volume — so the only thing it needs from here is where
# cc-tmp lives. The v1 keys this block used to write (a 500 MB budget, a
# "sacred ground", a hand-propagated volume capacity) are gone with the budget
# they served. Install-local overrides — observe mode, thresholds, extra
# watched paths — belong in watchgod.local.conf, which nothing regenerates.
mkdir -p "$HOME/.genesis/config"
cat > "$HOME/.genesis/config/watchgod.conf" <<WEOF
CC_TMP_DIR=$CC_TMP_DIR
WEOF
echo "  CC temp: ${CC_TMP_DIR}"

echo "  ~/.genesis/ initialized"
echo

# BEGIN etc-dropins (extracted by tests/test_scripts/test_bootstrap_etc_dropins.py)
# Root-owned config files Genesis writes (here, and in the memory and network
# resilience libs) go through one step: stamped, and a file edited by hand is
# KEPT and named rather than overwritten. Its summary lines join this run's.
# shellcheck source=lib/managed_etc.sh
. "$SCRIPT_DIR/lib/managed_etc.sh"
GENESIS_ETC_SUMMARY_OK=1

# genesis_etc_put never aborts; these two steps always did when sudo could not
# write (e.g. sudo needs a password and there is no terminal). Keep that: such a
# sudo now fails at the inspection, so `uninspected` aborts like `failed`.
_bootstrap_etc_failed() {
    echo "ERROR: could not write $1 with sudo (see above); bootstrap stops here."
    exit 1
}

# --- Journal size cap ---
echo "--- Capping systemd journal size ---"
JOURNALD_DROP_IN="/etc/systemd/journald.conf.d/genesis-size-cap.conf"
# The cap is 2% of the filesystem that holds the journal, rounded down to a
# multiple of 64 MiB, then held between 200 and 1024 MiB. MEASURED (#5284): a busy
# install writes about 130 MB of journal a day, so 200 MB held only ~35 hours.
# 2% reaches ~72 hours from a ~22 GiB filesystem up; smaller disks keep the 200
# floor (owner ruling), and 1024 bounds the largest. The 64 step keeps small size
# drift from rewriting the drop-in on every run.
_journal_size=""
for _journal_path in /var/log/journal /var/log; do
    _journal_size=$(df --output=size -B1 "$_journal_path" 2>/dev/null | tail -n 1) || _journal_size=""
    _journal_size=${_journal_size//[[:space:]]/}
    [[ "$_journal_size" =~ ^[0-9]+$ ]] && break
    _journal_size=""
done
if [ -n "$_journal_size" ]; then
    # shellcheck disable=SC2017  # deliberate order: whole MiB, then 2%, then floor to the 64 step
    JOURNAL_CAP_MB=$(( 10#$_journal_size / 1048576 * 2 / 100 / 64 * 64 ))  # 10#: never octal
    if [ "$JOURNAL_CAP_MB" -lt 200 ]; then JOURNAL_CAP_MB=200; fi
    if [ "$JOURNAL_CAP_MB" -gt 1024 ]; then JOURNAL_CAP_MB=1024; fi
else
    JOURNAL_CAP_MB=200
    echo "  Note: could not read the journal filesystem size; using the 200MB floor"
fi
JOURNALD_CONTENT=$'[Journal]\nSystemMaxUse='"${JOURNAL_CAP_MB}M"
# A drop-in still holding the earlier, unstamped 200M content is Genesis's own,
# not a hand edit (genesis_etc_migrate, lib/managed_etc.sh).
genesis_etc_migrate "$JOURNALD_DROP_IN" $'[Journal]\nSystemMaxUse=200M' \
    || _bootstrap_etc_failed "$JOURNALD_DROP_IN"
genesis_etc_put "$JOURNALD_DROP_IN" "$JOURNALD_CONTENT" "" dropin
case "$GENESIS_ETC_RESULT" in
    written|taken)
        sudo systemctl restart systemd-journald 2>/dev/null || true
        echo "  Journal capped at ${JOURNAL_CAP_MB}MB" ;;
    unchanged|migrated) echo "  Journal cap already set (${JOURNAL_CAP_MB}MB)" ;;
    failed|uninspected) _bootstrap_etc_failed "$JOURNALD_DROP_IN" ;;
    *) ;;  # kept: genesis_etc_put said why
esac
echo

# --- sshd dead-client detection ---
# A dropped SSH connection must HUP its session promptly. With
# ClientAliveInterval 0 (Ubuntu default) a half-open TCP connection keeps the
# pty — and any foreground `claude` on it — alive for the kernel TCP timeout
# (~2h), executing headless. Incident 2026-07-13: the orphaned session kept
# mutating a worktree while the user's resume ran a second executor over the
# same conversation. 15s x 4 -> a dead client is detected in ~60s.
# OpenSSH is FIRST-value-wins and Ubuntu includes sshd_config.d/*.conf
# alphabetically BEFORE the main config, so the file is named 00- to sort
# ahead of any distro drop-in that might also set these keywords.
echo "--- sshd dead-client detection (ClientAlive) ---"
SSHD_DROP_IN="/etc/ssh/sshd_config.d/00-genesis-clientalive.conf"
SSHD_CONTENT=$'# Genesis: detect dead SSH clients fast so an orphaned foreground session\n# cannot keep executing headless (see duplicate-session guard).\nClientAliveInterval 15\nClientAliveCountMax 4'
# sshd lives in /usr/sbin, which minimal/non-login shells may not have on
# PATH — check both so the hardening never silently skips on a real install.
if ! command -v sshd >/dev/null 2>&1 && [[ ! -x /usr/sbin/sshd ]]; then
    echo "  sshd not installed — skipping"
else
    genesis_etc_put "$SSHD_DROP_IN" "$SSHD_CONTENT" "" sshd validate
    _sshd_result="$GENESIS_ETC_RESULT"
    if [[ "$_sshd_result" == failed || "$_sshd_result" == uninspected ]]; then
        if [[ "$GENESIS_ETC_ATTEMPTED" == 1 ]]; then
            genesis_etc_rollback "$SSHD_DROP_IN" "sshd drop-in write failed" || _bootstrap_etc_failed "$SSHD_DROP_IN"
        else
            genesis_etc_finalize discard
        fi
        _bootstrap_etc_failed "$SSHD_DROP_IN"
    fi
    if [[ "$_sshd_result" == written || "$_sshd_result" == taken || "$_sshd_result" == migrated ]]; then
        if ! sudo sshd -t 2>/dev/null; then
            genesis_etc_rollback "$SSHD_DROP_IN" "sshd -t rejected the config" || _bootstrap_etc_failed "$SSHD_DROP_IN"
            _sshd_result="rejected"
        elif [[ "$_sshd_result" != migrated ]]; then
            sudo systemctl reload ssh 2>/dev/null || sudo systemctl reload sshd 2>/dev/null || true
        fi
    fi
    genesis_etc_finalize commit
    if [[ "$_sshd_result" != rejected && "$_sshd_result" != kept-* ]]; then
        # Verify the EFFECTIVE value — another drop-in sorting earlier would
        # silently win (first-value-wins), leaving dead-client detection off.
        # `|| SSHD_EFFECTIVE=""` is load-bearing: this is TOP LEVEL, so under
        # `set -o pipefail` a failing `sshd -T` (or a grep that matches nothing)
        # would otherwise abort bootstrap here with no message.
        SSHD_EFFECTIVE=$(sudo sshd -T 2>/dev/null | grep -i '^clientaliveinterval ' | awk '{print $2}') || SSHD_EFFECTIVE=""
        if [[ "$SSHD_EFFECTIVE" == "15" ]]; then
            if [[ "$_sshd_result" == unchanged || "$_sshd_result" == migrated ]]; then
                echo "  ClientAlive already configured and effective (15s x 4)"
            else
                echo "  ClientAlive configured (15s x 4 -> dead client HUP'd in ~60s)"
            fi
        else
            echo "  WARNING: effective ClientAliveInterval is '$SSHD_EFFECTIVE', not 15 —"
            echo "  another sshd config sets it first (OpenSSH is first-value-wins)."
            echo "  Check: grep -ri clientalive /etc/ssh/sshd_config /etc/ssh/sshd_config.d/"
        fi
    fi
fi
# END etc-dropins
echo

# --- slot-first interactive claude ---
# Interactive `claude` outside tmux joins the persistent cc-N slot pool
# (scripts/cc-slot.sh manual mode) instead of running on a bare tty. Every
# door — SSH slot hostnames, manual SSH, the dashboard web terminal — then
# converges on the same attach-or-create tmux sessions: a dropped SSH or a
# closed browser tab just detaches (same process, reattachable), and walking
# in twice can never spawn a second claude for one slot. This replaces the
# 2026-07-14 uniquely-named tmux-wrap (cc-manual-<ts>-<pid>), whose
# never-reattach design manufactured orphans; the sentinel refresh below
# swaps existing installs to this wrapper automatically. Opt out per-shell
# with GENESIS_NO_TMUX_WRAP=1. Non-tty and print-mode (-p) invocations are
# never wrapped.
echo "--- slot-first interactive claude (bashrc) ---"
BASHRC="$HOME/.bashrc"
read -r -d '' TMUX_WRAP_BLOCK <<'WRAPEOF' || true
# >>> genesis tmux-wrap >>>
# Managed by Genesis bootstrap.sh — edits inside this block are overwritten.
# Interactive `claude` outside tmux lands in a persistent cc-N tmux slot
# (lowest free; attach-or-create via scripts/cc-slot.sh manual). A dropped
# SSH or closed browser tab just detaches the session — reattach with
# `tmux attach -t cc-N`. Opt out: GENESIS_NO_TMUX_WRAP=1.
claude() {
    local arg genesis_root=__GENESIS_ROOT__
    for arg in "$@"; do
        case "$arg" in
            -p|--print|--version|-v|--help|-h) command claude "$@"; return $? ;;
        esac
    done
    if [ -t 0 ] && [ -t 1 ] && [ -z "${TMUX:-}" ] && [ -z "${GENESIS_NO_TMUX_WRAP:-}" ] \
        && [ -x "$genesis_root/scripts/cc-slot.sh" ] \
        && command -v tmux >/dev/null 2>&1; then
        "$genesis_root/scripts/cc-slot.sh" manual "$@"
    elif [ -t 0 ] && [ -t 1 ] && [ -x "$genesis_root/scripts/slot_exec.sh" ]; then
        # Interactive but not taking a slot (already inside tmux, or opted out):
        # still give this claude a systemd scope of its own, so it is never left
        # in a login scope that systemd-oomd would kill whole. Non-tty calls (a
        # session's Bash tool runs `claude mcp ...` here) stay in their caller's
        # scope.
        "$genesis_root/scripts/slot_exec.sh" "${GENESIS_SLOT:-bare}" -- claude "$@"
    else
        command claude "$@"
    fi
}
# <<< genesis tmux-wrap <<<
WRAPEOF
_tmux_wrap_root=$(printf '%q' "$GENESIS_ROOT")
_tmux_wrap_patsub_replacement_was_set=0
if shopt -q patsub_replacement 2>/dev/null; then
    _tmux_wrap_patsub_replacement_was_set=1
    shopt -u patsub_replacement
fi
TMUX_WRAP_BLOCK="${TMUX_WRAP_BLOCK//__GENESIS_ROOT__/${_tmux_wrap_root}}"
if [ "$_tmux_wrap_patsub_replacement_was_set" -eq 1 ]; then
    shopt -s patsub_replacement
fi
unset _tmux_wrap_root _tmux_wrap_patsub_replacement_was_set
touch "$BASHRC"
if grep -qF "# >>> genesis tmux-wrap >>>" "$BASHRC" 2>/dev/null; then
    # Replace the existing block in place (idempotent update path). Capture the
    # python rc (`|| _tw_rc=$?` keeps set -e from aborting): 0 = rewritten,
    # 2 = damaged block left untouched (do NOT claim it refreshed), other = a
    # real write error to surface.
    _tw_rc=0
    GENESIS_TMUX_WRAP_BLOCK="$TMUX_WRAP_BLOCK" python3 - "$BASHRC" <<'PYEOF' || _tw_rc=$?
import os
import sys
import tempfile

path = sys.argv[1]
begin = "# >>> genesis tmux-wrap >>>"
end = "# <<< genesis tmux-wrap <<<"
block = os.environ["GENESIS_TMUX_WRAP_BLOCK"]
lines = open(path).read().splitlines()

# Locate the FIRST well-formed begin..end pair and replace only that. A BEGIN
# with NO matching END after it is a damaged/half-written block (e.g. a prior
# crash mid-append) — the old code set `skipping=True` at BEGIN and cleared it
# only at END, so a missing END swallowed everything from BEGIN to EOF,
# DELETING any user content below the block. Refuse that: leave ~/.bashrc
# untouched and warn.
b = next((i for i, ln in enumerate(lines) if ln.strip() == begin), None)
if b is not None:
    e = next((i for i in range(b + 1, len(lines)) if lines[i].strip() == end), None)
    if e is None:
        sys.stderr.write(
            "  WARNING: ~/.bashrc has an unterminated genesis tmux-wrap block "
            "(missing end sentinel) — leaving it untouched; fix it manually.\n")
        sys.exit(2)  # distinct rc: the caller must NOT claim it refreshed
    out = lines[:b] + lines[e + 1:]
else:
    out = lines

text = "\n".join(out).rstrip("\n")
new = (text + "\n\n" if text else "") + block + "\n"

# Atomic write: a temp file in the SAME dir + os.replace (atomic rename on
# POSIX) so a crash between open and write can never leave ~/.bashrc truncated.
d = os.path.dirname(path) or "."
fd, tmp = tempfile.mkstemp(dir=d, prefix=".bashrc.genesis-tmp.")
try:
    with os.fdopen(fd, "w") as f:
        f.write(new)
    os.replace(tmp, path)
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
PYEOF
    if [ "$_tw_rc" -eq 0 ]; then
        echo "  tmux-wrap block refreshed in ~/.bashrc"
    elif [ "$_tw_rc" -eq 2 ]; then
        echo "  tmux-wrap block left untouched — ~/.bashrc has a damaged block; fix it manually (see warning above)"
    else
        echo "  WARNING: could not update tmux-wrap block in ~/.bashrc (rc=$_tw_rc)"
    fi
else
    printf '\n%s\n' "$TMUX_WRAP_BLOCK" >> "$BASHRC"
    echo "  tmux-wrap block installed in ~/.bashrc"
fi

# Retired duplicate-session guard (2026-07-16): its session-owner registry is
# dead data on every install — the guard proved false-positive by construction
# under persistent slots (a slot claude serves many conversations over days;
# pid liveness ≠ still-executing-that-transcript). Clean up leftovers so stale
# conflict files can't mislead anyone reading ~/.genesis.
rm -rf "$HOME/.genesis/session-owners"
rm -f "$HOME/.genesis/session-guard.disabled"
echo

# --- Memory resilience (systemd-oomd pressure-kill + swap invariant) ---
# Guarded: a tree mid-update/partial checkout without the lib must degrade,
# not abort bootstrap under set -e (the lib's own never-abort contract).
if [[ -f "$SCRIPT_DIR/lib/memory_resilience.sh" ]]; then
    # systemd-oomd is a SEPARATE apt/dnf package, absent on minimal installs.
    # memory_resilience_apply *silently skips* pressure-kill setup when it's
    # missing (it only warns to setup output), so a box can look bootstrapped
    # while sitting unprotected against the OOM-thrash wedge — the exact
    # silent-skip gap a sibling install exposed. Provision it here so the oomd
    # layer self-deploys everywhere. install_pkg is idempotent (no-op when
    # present) and degrades to a warning on failure; memory_resilience_apply
    # still guards on PSI/systemd independently, so this never forces oomd on a
    # kernel that can't support it.
    # (dnf arg: Fedora ships oomd inside the main systemd package; the
    # installable subpackage there is systemd-oomd-defaults.)
    install_pkg systemd-oomd systemd-oomd-defaults || echo "  WARNING: Could not install systemd-oomd — if the next step reports 'systemd-oomd not available', pressure-kill protection is off."
    # shellcheck source=lib/memory_resilience.sh
    source "$SCRIPT_DIR/lib/memory_resilience.sh"
    memory_resilience_apply
    # PID/task ceiling: raise the per-user-slice TasksMax above systemd's stock
    # 33% default (the fork-exhaustion blind spot — many concurrent CC sessions
    # spawn MCP subprocess trees and hit `Cannot fork` while memory/CPU read
    # green). Same lib, same never-abort contract; surfaces via the posture check
    # (pid_ceiling_effective_ok) when sudo/etc is unavailable.
    pid_budget_apply
else
    echo "  WARNING: lib/memory_resilience.sh missing — skipping OOM-resilience setup"
fi
echo

# --- Network resilience (KeepConfiguration + networkd and Tailscale watchdogs) ---
# Same guarded-source contract as memory resilience: a partial checkout without
# the lib degrades to a warning, never aborts bootstrap under set -e.
if [[ -f "$SCRIPT_DIR/lib/network_resilience.sh" ]]; then
    # shellcheck source=lib/network_resilience.sh
    source "$SCRIPT_DIR/lib/network_resilience.sh"
    network_resilience_apply
else
    echo "  WARNING: lib/network_resilience.sh missing — skipping network-resilience setup"
fi
echo

# --- Systemd service sync ---
echo "--- Syncing systemd service files ---"
SYSTEMD_USER_DIR="$HOME/.config/systemd/user"
# A session without the user manager's env vars (a CC session, an ssh shell)
# gets no answer from `systemctl --user`, and the graph engine's keep check
# reads no answer as "state unknown": an INACTIVE engine's unit would then be
# kept on its old binaries for good. Seed them the way update.sh does, the bus
# only when its socket is there.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
if [[ -z "${DBUS_SESSION_BUS_ADDRESS:-}" && -S "$XDG_RUNTIME_DIR/bus" ]]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
fi
SYSTEMD_TEMPLATE_DIR="$GENESIS_ROOT/scripts/systemd"
SERVICES_UPDATED=0

if [[ -d "$SYSTEMD_TEMPLATE_DIR" ]]; then
    mkdir -p "$SYSTEMD_USER_DIR"
    # shellcheck source=lib/managed_units.sh
    . "$SCRIPT_DIR/lib/managed_units.sh"
    GENESIS_MU_PREV="$(genesis_mu_prev_from_state)"
    mkdir -p "$HOME/tmp"
    _mu_dir="$(mktemp -d -p "$HOME/tmp" bootstrap-units.XXXXXX)"
    _mu_render="$_mu_dir/render"
    genesis_mu_precheck "$SYSTEMD_USER_DIR" "$_mu_dir"
    # Detect Claude Code binary directory for systemd PATH injection
    # Resolve the Claude Code binary dir. `dirname ""` collapses to "." and
    # exits 0 when claude isn't on PATH yet, so split the pipeline and resolve
    # the real npm prefix explicitly.
    _cc_path="$(command -v claude 2>/dev/null || true)"
    # Needed in both branches: the npm prefix's bin is where `npm install -g`
    # (gitnexus, and claude via cc_ensure_local in scripts/lib/cc_version.sh)
    # actually lands — nvm's bin after an nvm fallback, ~/.npm-global, or a
    # system prefix. A pinned claude already on PATH (e.g. /usr/local/bin)
    # resolves `command -v` while GitNexus lands in the nvm bin; rendering only
    # claude's dir would leave it invisible to the units. Same empty/`/usr`
    # guards as install.sh; hardcoding ~/.npm-global would miss nvm.
    _cc_prefix="$(npm config get prefix 2>/dev/null || true)"
    [ -n "$_cc_prefix" ] || _cc_prefix="/usr/local"
    [ "$_cc_prefix" = "/usr" ] && _cc_prefix="/usr/local"
    if [[ -n "$_cc_path" ]]; then
        CC_BIN_DIR="$(dirname "$_cc_path")"
    else
        CC_BIN_DIR="$_cc_prefix/bin"
    fi
    if [[ "$_cc_prefix/bin" != "$CC_BIN_DIR" ]]; then
        CC_BIN_DIR="$CC_BIN_DIR:$_cc_prefix/bin"
    fi

    for template in "$SYSTEMD_TEMPLATE_DIR"/*.service.template "$SYSTEMD_TEMPLATE_DIR"/*.timer.template "$SYSTEMD_TEMPLATE_DIR"/*.slice.template; do
        [[ -f "$template" ]] || continue
        svc_name=$(basename "$template" .template)

        target="$SYSTEMD_USER_DIR/$svc_name"
        case "$svc_name" in
            genesis-cbm-query.service | genesis-cbm-query-clients.slice)
                # Links reach the shared writer's keep/named-take policy below;
                # it never writes through them. Other nonregular paths refuse.
                if [[ ! -L "$target" && -e "$target" && ! -f "$target" ]]; then
                    echo "  ERROR: refusing nonregular managed Codebase unit: $target" >&2
                    exit 1
                fi ;;
        esac
        # The graph engine's unit is rendered only from an engine verified this
        # run, and never moves an ACTIVE engine onto new binaries unasked
        # (lib/falkordb_install.sh, falkordb_unit_keep_existing). Provisioning
        # returns 0 when it skips or fails, so without this a failed provision
        # would render a unit with no engine paths at all.
        if [[ "$svc_name" == "genesis-falkordb.service" ]] \
            && falkordb_unit_keep_existing "$target"; then
            if [[ ! -f "$target" ]]; then
                echo "  Skipped: $svc_name not rendered (graph engine not verified)"
                continue
            fi
            # Keeping the unit does not keep what it loads: say whether that
            # module is still on disk and executable.
            _kept_module="$(falkordb_unit_loaded_module "$target" 2>/dev/null || true)"
            if [[ -n "$_kept_module" && ! -x "$_kept_module" ]]; then
                echo "  WARNING: kept $svc_name, but the module it loads is missing or not executable ($_kept_module):"
                echo "           the engine will not start until bootstrap verifies the graph engine."
            elif [[ "${FALKORDB_KEEP_REASON:-}" == "active" ]]; then
                echo "  Kept: $svc_name (the running graph engine stays on its current module;"
                echo "        switch with GENESIS_FALKORDB_SWITCH=1 scripts/update.sh --take-template $svc_name,"
                echo "        then systemctl --user restart genesis-falkordb)"
            elif [[ "${FALKORDB_KEEP_REASON:-}" == "state_unknown" ]]; then
                echo "  Kept: $svc_name (could not ask the user manager whether the graph engine is running,"
                echo "        so it is not moved onto new binaries; switch with"
                echo "        GENESIS_FALKORDB_SWITCH=1 scripts/update.sh --take-template $svc_name)"
            else
                echo "  Kept: $svc_name (graph engine not verified this run; unit not re-rendered)"
            fi
            continue
        fi
        # Escape every replacement for the `s|...|...|` grammar (`\`, `&`, `|`)
        # the same way install.sh's renderer does: a `&` in $HOME or a `|` in a
        # resolved engine path would corrupt the expression or make sed
        # fail outright, and a failing render aborts bootstrap — the UPDATE
        # path — under set -e.
        _sed_repl_esc() { printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'; }
        _systemd_exec_esc() { printf '%s' "$1" | sed -e 's/[\\"]/\\&/g' -e 's/%/%%/g'; }
        _home_exec_esc=$(_sed_repl_esc "$(_systemd_exec_esc "$HOME")")
        _repo_exec_esc=$(_sed_repl_esc "$(_systemd_exec_esc "$GENESIS_ROOT")")
        _venv_exec_esc=$(_sed_repl_esc "$(_systemd_exec_esc "$GENESIS_ROOT/.venv")")
        _ccbin_exec_esc=$(_sed_repl_esc "$(_systemd_exec_esc "$CC_BIN_DIR")")
        _home_esc=$(_sed_repl_esc "$HOME")
        _venv_esc=$(_sed_repl_esc "$GENESIS_ROOT/.venv")
        _repo_esc=$(_sed_repl_esc "$GENESIS_ROOT")
        _ccbin_esc=$(_sed_repl_esc "$CC_BIN_DIR")
        # Every token any template uses must appear here, and `sed` will NOT
        # tell you when one is missing — an unknown `__TOKEN__` passes through
        # verbatim into a unit that then installs and enables reporting success.
        # __AZ_ROOT__ is the instance that proves it: install.sh gained the
        # expression, this loop never did, and agent-zero.service rendered here
        # with a literal `WorkingDirectory=__AZ_ROOT__` (MEASURED on a live
        # install). Parity with install.sh is pinned by
        # tests/test_scripts/test_systemd_template_placeholders.py.
        _az_root_esc=$(_sed_repl_esc "${AZ_ROOT:-$HOME/agent-zero}")
        # The graph engine's four paths, as the engine check placed them in
        # falkordb_provision above (already escaped for the unit's quotes). When
        # that lib is absent or the engine is unverified they are empty, and the
        # falkordb unit never reaches this render (the keep check above).
        _redis_bin_esc=$(_sed_repl_esc "$(_falkordb_redis_server_bin 2>/dev/null || true)")
        _redis_cli_esc=$(_sed_repl_esc "$(_falkordb_redis_cli_bin 2>/dev/null || true)")
        _falkordb_mod_esc=$(_sed_repl_esc "$(_falkordb_module_path 2>/dev/null || true)")
        _falkordb_digests_esc=$(_sed_repl_esc "$(_falkordb_digests_path 2>/dev/null || true)")
        # Resolved again here, not reused from $SECRETS_FILE above, so a step that
        # moved the file earlier in this run renders the unit to where it now is.
        # `%` doubled: systemd expands specifiers in EnvironmentFile=, so a bare `%`
        # would make the unit load a different file than the resolver picked.
        # Its own assignment, so set -e stops the render if it fails (inside the
        # escape below the failure would be masked and render `EnvironmentFile=-`).
        # SECRETS_PATH is not followed here: the unit gets the resolver's own file. A
        # shell value never reaches the server, and a user-manager value cannot be
        # rendered faithfully (systemd shell-quotes it, and a relative path is not a
        # valid EnvironmentFile), so either one is named in a warning instead.
        _secrets_file=$(SECRETS_PATH= genesis_secrets_path "$GENESIS_ROOT")
        if [[ -n "$(printenv SECRETS_PATH || true)" ]] || { systemctl --user show-environment 2>/dev/null || true; } | grep '^SECRETS_PATH=' >/dev/null; then
            echo "  WARNING: SECRETS_PATH is set, but the units load $_secrets_file; the server may load another file" >&2
        fi
        if [[ -z "$_secrets_file" ]]; then
            echo "ERROR: could not resolve the secrets file for the unit render" >&2
            exit 1
        fi
        _secrets_file_esc=$(_sed_repl_esc "$(printf '%s' "$_secrets_file" | sed -e 's/%/%%/g')")
        sed -e "s|__HOME__|$_home_esc|g" \
            -e "s|__HOME_EXEC__|$_home_exec_esc|g" \
            -e "s|__REPO_EXEC__|$_repo_exec_esc|g" \
            -e "s|__VENV_EXEC__|$_venv_exec_esc|g" \
            -e "s|__CC_BIN_EXEC__|$_ccbin_exec_esc|g" \
            -e "s|__VENV__|$_venv_esc|g" \
            -e "s|__REPO_DIR__|$_repo_esc|g" \
            -e "s|__CC_BIN_DIR__|$_ccbin_esc|g" \
            -e "s|__AZ_ROOT__|$_az_root_esc|g" \
            -e "s|__REDIS_SERVER__|$_redis_bin_esc|g" \
            -e "s|__REDIS_CLI__|$_redis_cli_esc|g" \
            -e "s|__FALKORDB_MODULE__|$_falkordb_mod_esc|g" \
            -e "s|__FALKORDB_DIGESTS__|$_falkordb_digests_esc|g" \
            -e "s|__SECRETS_FILE__|$_secrets_file_esc|g" \
            "$template" > "$_mu_render"
        # Written only when the installed unit is Genesis's own render; a unit
        # edited by hand is kept and named (lib/managed_units.sh).
        genesis_install_managed_unit "scripts/systemd/$svc_name.template" "$_mu_render" "$target"
    done
    rm -rf "$_mu_dir"
    # --- Qdrant legacy-default migration ---
    # Qdrant has no template (install.sh writes it inline with the detected
    # binary path), so the loop above can never heal its legacy defaults the
    # way it heals genesis-server and agent-zero. Run the ONE shared migration
    # (lib/qdrant_unit.sh, also used by install.sh Step 11) here, before the
    # daemon-reload below, so the normal update path (update.sh invokes this
    # script) migrates an existing install too. Only the exact old defaults
    # (MemoryMax=4G, OOMScoreAdjust=-500) change; a custom value is preserved.
    # shellcheck source=lib/qdrant_unit.sh
    . "$SCRIPT_DIR/lib/qdrant_unit.sh"
    if [[ -f "$SYSTEMD_USER_DIR/qdrant.service" ]]; then
        _qd_rc=0
        genesis_qdrant_unit_migrate "$SYSTEMD_USER_DIR/qdrant.service" || _qd_rc=$?
        if [[ "${GENESIS_QDRANT_MIGRATED:-0}" = "1" ]]; then
            SERVICES_UPDATED=1
            genesis_mu_summary "updated qdrant.service: legacy MemoryMax/OOMScoreAdjust defaults migrated; try-restart after daemon-reload"
        fi
        # rc=2 means a rewrite failed, and that can happen with a PARTIAL
        # migration too (one directive written, the next failed) — record it
        # independently of GENESIS_QDRANT_MIGRATED, exactly as install.sh does
        # through setup_warn, so the deploy summary never reports a clean
        # migration for a unit that still carries a legacy default.
        if [[ "$_qd_rc" = "2" ]]; then
            genesis_mu_summary "WARNING qdrant.service: legacy-default migration could not be fully written (see above); any directive migrated before the failure stays migrated"
        fi
    fi
    if [[ "$GENESIS_MU_CHANGED" = "1" ]]; then SERVICES_UPDATED=1; fi
    # Always reload before enabling — cheap + idempotent, and covers a prior run
    # that wrote a unit then crashed before reloading (files unchanged this run,
    # but systemd's in-memory view stale). B3.
    systemctl --user daemon-reload 2>/dev/null || true
    if [[ "$SERVICES_UPDATED" = "1" ]]; then
        echo "  systemd daemon reloaded (units changed)"
    fi
    # OOMScoreAdjust is an EXEC-time property: daemon-reload alone does NOT
    # re-apply it to the running process, so a migrated qdrant needs the
    # restart to take effect. try-restart is a no-op when qdrant is not
    # running, and it is requested ONLY when the migration rewrote the unit.
    if [[ "${GENESIS_QDRANT_MIGRATED:-0}" = "1" ]]; then
        if ! systemctl --user try-restart qdrant.service 2>/dev/null; then
            genesis_mu_summary "WARNING qdrant.service: migrated unit was written, but try-restart failed; new limits are not live yet"
        fi
    fi
    # Retire graph engine copies no unit runs: everything under the deps dir
    # except this run's verified copy and the one the unit (as it now stands,
    # rendered or kept) loads. Never prunes when the unit's module is unreadable.
    # After daemon-reload, so systemd already reads the unit this decided from.
    if declare -F falkordb_prune_engines >/dev/null; then
        falkordb_prune_engines "$SYSTEMD_USER_DIR/genesis-falkordb.service"
    fi
    # Arm the graph engine verified this run: enable it, and start it when it
    # is not running; a running engine is never restarted, an operator opt-out
    # or a masked unit is left alone, and a failed start is a WARNING
    # (lib/falkordb_install.sh, falkordb_enable_unit). After daemon-reload, like
    # the timer enables below.
    if declare -F falkordb_enable_unit >/dev/null; then
        falkordb_enable_unit "$SYSTEMD_USER_DIR/genesis-falkordb.service"
    fi

    # A user manager stops at logout without lingering, taking every enabled
    # timer with it — `Persistent=true` only replays the miss once the manager
    # next starts, which for a daily watcher may be never. Mirror install.sh.
    if command -v loginctl &>/dev/null; then
        if ! loginctl show-user "$(whoami)" 2>/dev/null | grep -q "Linger=yes"; then
            if loginctl enable-linger "$(whoami)" 2>/dev/null; then
                echo "  + linger enabled for $(whoami)"
            else
                echo "  WARNING: could not enable linger (timers stop on logout)"
            fi
        fi
    fi

    # Enable + start every rendered timer (idempotent), EXCEPT timers that are a
    # deliberate setup step. Without this a fresh install/repair leaves the
    # housekeeping timers (watchdog, disk-hygiene) rendered but dead. The backup
    # timer is intentionally skipped: it needs a passphrase + a verify run before
    # it should fire (see the "Backups are NOT auto-enabled" note below and
    # SETUP.md "Backups") — auto-enabling a 6h schedule here gives a false sense
    # of safety while data is still local-only.
    for template in "$SYSTEMD_TEMPLATE_DIR"/*.timer.template; do
        [[ -f "$template" ]] || continue
        timer_name=$(basename "$template" .template)
        case "$timer_name" in
            genesis-backup.timer) continue ;;  # deliberate setup step — see note below
        esac
        if [ "$timer_name" = genesis-transcript-analytics.timer ] && [ -f "$SYSTEMD_USER_DIR/$timer_name" ]; then
            transcript_analytics_apply_timer "$VENV_DIR" "$GENESIS_ROOT"
            continue
        fi
        # A timer the operator switched off stays off: `systemctl disable` alone
        # is undone here on the next update, and `mask` cannot work on a unit that
        # lives in ~/.config/systemd/user (systemctl(1), "mask").
        if genesis_timer_opted_out "$timer_name"; then
            echo "  - $timer_name not enabled (listed in $GENESIS_DISABLED_TIMERS)"
            genesis_mu_summary "skipped $timer_name: listed in $GENESIS_DISABLED_TIMERS"
            continue
        fi
        if [ -f "$SYSTEMD_USER_DIR/$timer_name" ]; then
            systemctl --user enable --now "$timer_name" 2>/dev/null && \
                echo "  + $timer_name enabled + started" || true
        fi
    done

    # Enable the cc-tmp cold-start apply SERVICE (WantedBy=default.target, not a
    # timer — the loop above only enables timers). Enable-only (not --now): it is
    # meant to fire in the CC-quiet cold-start window before genesis-server, so
    # arming it for the next boot is correct; the paired timer handles periodic
    # attempts. Without this an existing install would render but never activate it.
    if [ -f "$SYSTEMD_USER_DIR/genesis-cc-tmp-align.service" ]; then
        systemctl --user enable genesis-cc-tmp-align.service 2>/dev/null && \
            echo "  + genesis-cc-tmp-align.service enabled (cold-start cc-tmp apply)" || true
    fi

    # The browser stack's downloads (the Camoufox engine and Chromium the packages
    # above pin, about 1.5 GB the first time) run in their own oneshot, started
    # without waiting: never inside bootstrap, nor update.sh's stop window when it
    # runs bootstrap. A run with nothing to do exits in seconds; the daily timer
    # enabled above retries a failure.
    if [ -f "$SYSTEMD_USER_DIR/genesis-browser-stack.service" ]; then
        if systemctl --user start --no-block genesis-browser-stack.service 2>/dev/null; then
            echo "  + genesis-browser-stack.service started (journalctl --user -u genesis-browser-stack)"
        else
            echo "  WARNING: could not start genesis-browser-stack.service (run scripts/install_browser_stack.sh)"
        fi
    fi
else
    echo "  Template directory $SYSTEMD_TEMPLATE_DIR not found — skipping"
fi

# tmp-watchgod is now a template in scripts/systemd/ — handled by the loop above.

# Check smbclient for Tier 2 backup (optional — only if NAS configured in secrets.env)
if [ -f "$SECRETS_FILE" ]; then
    if grep -q 'GENESIS_BACKUP_NAS=' "$SECRETS_FILE" 2>/dev/null; then
        if ! command -v smbclient >/dev/null 2>&1; then
            echo "  WARNING: smbclient not installed — Tier 2 backup to NAS won't work"
            echo "  Install with: sudo apt-get install -y smbclient"
        fi
    fi
fi

# NOTE: Backups are NOT auto-enabled here. The genesis-backup.{service,timer}
# unit FILES are installed by the template-sync loop above, but the timer is
# left disabled: backup is a deliberate setup step (both tiers + passphrase +
# a verify run — see SETUP.md "Backups") handled in the onboarding skill.
# Auto-enabling a 6h schedule on bootstrap just because GENESIS_BACKUP_REPO is
# set gives a false sense of safety (large data is local-only until Tier 2/NAS
# is configured) and isn't a switch to flip for every new user. Enable with:
#   systemctl --user enable --now genesis-backup.timer

# --- VNC stack (collaborative browser mode) ---
echo "--- Setting up VNC stack ---"
if bash "$GENESIS_ROOT/scripts/setup-vnc.sh" 2>&1 | sed 's/^/  /'; then
    echo "  VNC stack ready"
else
    echo "  VNC setup failed (non-fatal — run scripts/setup-vnc.sh manually)"
fi
echo

# --- Memory restore ---
BACKUP_DIR="$GENESIS_ROOT/data/cc-memory-backup"
if [[ -d "$BACKUP_DIR" ]]; then
    echo "--- Restoring CC memory ---"
    bash "$GENESIS_ROOT/scripts/restore_cc_memory.sh" "$GENESIS_ROOT"
    echo
fi

# --- User-level CLAUDE.md seed ---
# CC auto-discovers ~/.claude/CLAUDE.md as user-level instructions alongside
# the project-level file. Install scripts (host-setup.sh, update.sh) manage
# the sentinel blocks; this seed provides the initial structure.
if [ ! -f "$HOME/.claude/CLAUDE.md" ]; then
    mkdir -p "$HOME/.claude"
    cat > "$HOME/.claude/CLAUDE.md" <<'UCLSEED'
# This Genesis Install — User-Level Configuration

Install-specific overlay to the project CLAUDE.md. Populated by
scripts/host-setup.sh and refreshed by scripts/update.sh. The
<!-- begin:SECTION --> / <!-- end:SECTION --> blocks below are
managed by install scripts — edit at your own risk. The "Personal Notes"
section is safe to hand-edit; install scripts preserve it.

<!-- begin:container-specs -->
## Container
- **Specs**: (run host-setup.sh to detect and populate)
<!-- end:container-specs -->

<!-- begin:network-identity -->
## Network Identity
- (run host-setup.sh or update.sh to populate)
<!-- end:network-identity -->

<!-- begin:github-config -->
## GitHub
- **Working Repo**: (set by installer)
- **Backups Repo**: (set by installer)
- **Public Distribution**: (set by installer)
- **Voice/Edge Repo**: (set by installer)
<!-- end:github-config -->

## Personal Notes

(Install scripts preserve this section. Add any machine-specific
reminders here.)
UCLSEED
    echo "--- Seeded ~/.claude/CLAUDE.md (run host-setup.sh to populate) ---"
    echo
fi

# --- Settings.local ---
LOCAL_SETTINGS="$GENESIS_ROOT/.claude/settings.local.json"
LOCAL_TEMPLATE="$GENESIS_ROOT/config/settings.local.json.template"
if [[ ! -f "$LOCAL_SETTINGS" && -f "$LOCAL_TEMPLATE" ]]; then
    echo "--- Copying settings.local.json template ---"
    cp "$LOCAL_TEMPLATE" "$LOCAL_SETTINGS"
    echo "  Copied template to .claude/settings.local.json"
    echo
fi

# --- Plugin check ---
echo "--- Checking Claude Code plugins ---"
SKILLS_DIR="$HOME/.claude/skills"
PLUGINS_DIR="$HOME/.claude/plugins"

check_plugin() {
    local name="$1"
    if [[ -d "$SKILLS_DIR/$name" ]] || find "$PLUGINS_DIR" -maxdepth 3 -type d -name "$name" 2>/dev/null | grep -q .; then
        return 0
    fi
    return 1
}

MISSING_CRITICAL=""
MISSING_HELPFUL=""

for plugin in superpowers hookify commit-commands; do
    if ! check_plugin "$plugin"; then
        MISSING_CRITICAL="$MISSING_CRITICAL $plugin"
    fi
done

for plugin in code-review feature-dev firecrawl claude-md-management security-guidance claude-code-setup pyright-lsp; do
    if ! check_plugin "$plugin"; then
        MISSING_HELPFUL="$MISSING_HELPFUL $plugin"
    fi
done

if [[ -n "$MISSING_CRITICAL" ]]; then
    echo "  Genesis strongly recommends these plugins:$MISSING_CRITICAL"
    echo "  Install via Claude Code plugin manager."
fi
if [[ -n "$MISSING_HELPFUL" ]]; then
    echo "  These are also helpful to have:$MISSING_HELPFUL"
fi
if [[ -z "$MISSING_CRITICAL" && -z "$MISSING_HELPFUL" ]]; then
    echo "  All recommended plugins installed."
fi
echo

# --- Genesis's own Claude Code plugins (plugins/, e.g. genesis-secret-redact) ---
# Registered at user scope so every session on the install loads them; they load in place from this checkout,
# so later deploys need nothing here. Lever: cc_plugins.<name> in genesis.yaml. Never aborts bootstrap.
echo "--- Genesis Claude Code plugins ---"
if [[ -f "$SCRIPT_DIR/cc_plugins.py" && -x "$VENV_DIR/bin/python" ]]; then
    "$VENV_DIR/bin/python" "$SCRIPT_DIR/cc_plugins.py" apply --repo-root "$GENESIS_ROOT" \
        || echo "  WARNING: Genesis Claude Code plugins not installed (see above); re-attempted on the next update"
else
    echo "  WARNING: scripts/cc_plugins.py or the venv is missing; Genesis Claude Code plugins not installed"
fi
echo

# Last, so they survive update.sh's `| tail -10` of this output. The kept count
# comes from the summary, not GENESIS_MU_KEPT: setup-vnc.sh keeps its units in a
# child process whose counter never reaches this shell.
_mu_kept_count="$(grep -c '^kept ' "$GENESIS_DEPLOY_SUMMARY" 2>/dev/null || true)"
_etc_kept_count="$(grep -c '^kept-etc ' "$GENESIS_DEPLOY_SUMMARY" 2>/dev/null || true)"
if [[ "${_bootstrap_owns_summary:-0}" = "1" ]]; then
    if [[ -s "$GENESIS_DEPLOY_SUMMARY" ]]; then
        echo "--- What this run changed outside the checkout ---"
        sed 's/^/  /' "$GENESIS_DEPLOY_SUMMARY"
    fi
    rm -f "$GENESIS_DEPLOY_SUMMARY"
fi
if [[ "${_mu_kept_count:-0}" -gt 0 ]]; then
    echo "  ${_mu_kept_count} systemd unit(s) KEPT, not overwritten: edited by hand or not a regular file."
fi
if [[ "${_etc_kept_count:-0}" -gt 0 ]]; then
    echo "  ${_etc_kept_count} /etc file(s) KEPT, not overwritten: edited by hand or not a regular file."
fi
# codebase-memory-mcp: one line only when it is registered but not set up (or OK).
# Run by hand only: under update.sh (which hands us its summary) update.sh prints
# the same line in its own end-of-run summary, so printing here would duplicate it.
if [[ "${_bootstrap_owns_summary:-0}" = "1" ]]; then
    # shellcheck source=lib/cbm_setup_notice.sh
    . "$SCRIPT_DIR/lib/cbm_setup_notice.sh"
    genesis_cbm_setup_notice "$VENV_DIR/bin/python" "$GENESIS_ROOT" "  "
fi

# setup-complete written only now that all bootstrap work has finished (B1) — the
# marker gates the fresh-install onboarding prompt + ego cadence, so an interrupted
# bootstrap must not have written it early.
touch "$HOME/.genesis/setup-complete"

echo "=== Bootstrap complete ==="
echo "Start Claude Code: claude"
