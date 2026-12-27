#!/bin/bash
# deploy_code_only.sh — the everyday code-only deploy, serialized with update.sh.
#
# Runtime code is an editable install (the venv's .pth points at src/), so most
# changes need no reinstall: pull main, restart genesis-server. Done by hand that
# takes no lock, so it lands in the middle of another session's validation or of
# update.sh. This script is that path with the discipline update.sh already has.
#
# Usage: scripts/deploy_code_only.sh [deploy|pull|restart] [--wait N]
#                                    [--allow-killing <item,...|all>]
#        scripts/deploy_code_only.sh status [--verify <token>]
#
#   deploy   (the default) fetch main and run every check, then stop
#            genesis-server, fast-forward, and start it again (stopped first, so
#            no request runs against a mix of old and new modules).
#   pull     pull main and sync the git hook copies; NO restart. For a change the
#            tree applies by itself (Claude Code hooks, docs), or to stage code
#            for a later restart. Any range is accepted: the report names every
#            change the running server has not loaded, and the next step.
#   restart  restart genesis-server on the tree as it stands; no fetch.
#   On `live`, the integration branch scripts/deploy_candidates builds from the
#            deploy manifest, nothing is fast-forwarded from upstream (that would
#            drop every candidate): pull and deploy run the engine's rebuild
#            instead (fetch main, retire merged candidates, re-merge the rest at
#            their pinned commits), under the lock and marker this run holds, and
#            name each candidate it retired or left out. pull then reports as
#            above and does not restart. deploy stops the server first, as above,
#            then rebuilds, then starts it with the same checks and health wait;
#            on `live` it always restarts. A refused rebuild prints the engine's
#            reason, puts back the excused files it reset (their backups stay),
#            starts a server deploy stopped again on the unchanged tree, and does
#            nothing else. restart runs on `live` as it stands.
#   status   read-only, takes no lock: the commit the server booted from, HEAD,
#            the server's MainPID and invocation, and what runs beside the commit
#            (runtime-edits, runtime-overrides), and the validation bracket's
#            token; --verify <token> answers whether it still holds (below).
#            Run from a linked worktree, it reports the main checkout, through
#            the main checkout's own copy of this script and its libs.
#   --wait N seconds to queue for the lock (default 7200, the same two hours a
#            validation's hold may run, or GENESIS_DEPLOY_LOCK_WAIT)
#   --allow-killing <item,...|all>  deploy and restart only: restart even though
#            these sessions the server launched are running. Each item is what
#            the refusal below prints: a process as <pid>@<start> (so a reused
#            pid is not covered) or an id the server reported. `all` also
#            proceeds when something the check needs cannot be read or asked
#
# Every mode except status runs with:
#   the update.lock, EXCLUSIVE and QUEUING (update.sh keeps `flock -n`, so it
#     REFUSES while a validation holds the lock shared);
#   refusals BEFORE anything changes: a linked worktree, an unfinished update.sh
#     run, a branch other than main (or `live` when the deploy manifest names
#     this repository; a manifest it cannot read refuses), a
#     dirty tree, a unit that runs a different venv or from a different directory, a live foreign deploy marker, and a
#     venv that does not match the pyproject.toml being deployed (that one needs
#     update.sh, which reinstalls; on `live` only the rebuild can name that
#     pyproject.toml, so it is checked AFTER the move: deploy starts the server
#     again on the rebuilt tree, pull reports the remedy as the next step; both
#     queue a critical alert and exit 1). deploy and restart also refuse untracked
#     files under src/, config/ or pyproject.toml, and a server running outside
#     the unit (update.sh's fallback), which a restart would not replace, and,
#     just before the server is first touched, a Claude Code session the server
#     launched (dispatched work, a Telegram turn, a reflection), because a
#     restart ends it: the work the SERVER reports it would cancel (GET
#     /api/genesis/inflight; a session from before its Claude process starts
#     until after its result is delivered), or a live Claude process below the
#     server (scripts/lib/server_sessions.py). That refusal lists each item, and
#     is lifted by --allow-killing. Run in the foreground it also marks the caller's
#     own session; launched detached (as below) it cannot, since its parent is
#     the user manager, so a session the server started must hand a restart off.
#     The scan is the last step before the stop or restart, but a session the
#     server spawns in the moments between them is still ended unlisted (#2870),
#     and so is the short tail other subsystems run after their Claude call
#     returns (a chat turn saving and delivering its reply, for one: #2917).
#     A server that is not running has no sessions to end. Just
#     before the restart, four of these are checked again (HEAD must be the
#     exact commit this run checked, on the branch it checked; no tracked change; no untracked
#     runtime file; no server outside the unit). If one fails while the server
#     is untouched, it is a refusal. If deploy has already stopped the server,
#     it is restarted on the tree as it stands, health-checked, and the run ends
#     in a critical alert: refusing then would leave it down;
#   the deploy marker for the whole run (the watchdog defers; a dashboard update
#     or a restore cannot start underneath).
# pull and deploy add a bounded fetch and a fast-forward-only merge (on `live`,
# the rebuild). deploy and
# restart add a Guardian pause (no false "Genesis down" alert or paid diagnosis)
# and a health wait sized the way update.sh sizes its own. deploy on main skips the stop
# and the restart when the files the server loads (src/, config/,
# pyproject.toml, and the scripts it keeps imported: _RUNTIME_RELOAD_SCRIPTS in
# lib/deploy_status.sh) are the ones it booted from, after the merge and at every
# commit HEAD has held since the boot (the server imports src/ lazily, so a
# pulled tree's module stays loaded after a later commit restores the files).
# The fast-forward never overwrites a file git ignores: git refuses it at the
# merge, as it refuses an untracked one.
#
# "The commit the server booted from" is read from HEAD's reflog at the unit's
# start time (scripts/lib/serving_commit.py), and is "unknown" whenever the reflog
# cannot prove it. It is the tree at boot: a module the server imports later
# loads whatever is on disk then, so after a pull a server can run a mix.
#
# ON FAILURE: ALERT AND HOLD, no auto-revert (owner decision, 2026-09-06). The
# tree IS the install, so moving it backwards under every live session (hooks,
# scripts and agent definitions resolve from it) is a bigger hazard than a bad
# deploy. A critical alert is queued and the tree is left where it is.
#
# Pending DB migrations apply when the server boots, with no pre-migration
# snapshot — the same as any bare restart (owner ruling, 2026-09-26).
#
# It is long-running (up to the lock wait plus the health window) and restarts
# the server the calling session may depend on, so launch deploy and restart
# DETACHED, as a transient systemd unit, never under a tool timeout or a session's
# background job (both die with the session).
#   scripts/deploy_detached.sh code-only [deploy|restart] [--wait N] [--allow-killing <items>]
# does that in one command: it checks linger, forwards only the variables that
# are set (`--setenv=NAME` with NAME unset hands the unit NAME="", MEASURED on
# systemd 255), and verifies the launch. By hand: substitute your checkout for
# $HOME/genesis, and the mode you want for `deploy`. The unit name carries the
# time to the nanosecond, so a second launch queues on the lock instead of
# failing on a name in use. It needs linger
# (`loginctl show-user "$(id -u)" -p Linger` prints Linger=yes), or the unit dies
# at logout:
#   XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}" \
#   DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=/run/user/$(id -u)/bus}" \
#   systemd-run --user --collect --unit "genesis-deploy-code-only-$(date +%s%N)" \
#     --working-directory="$HOME/genesis" --setenv=PATH="$PATH" \
#     --setenv=SSH_AUTH_SOCK --setenv=GENESIS_HOME \
#     /bin/bash -c 'mkdir -p ~/tmp; exec ./scripts/deploy_code_only.sh deploy > ~/tmp/deploy-code-only-$(date +%Y%m%d-%H%M%S%N).log 2>&1'
#
# Exit codes: 0 done (or nothing to do) · 200 lock wait timed out · 1 any
# refusal or failure (the message says which; refusals change nothing) · 130 and
# 143 interrupted (SIGINT, SIGTERM), after the exit trap ran. status --verify:
# 0 the token holds, 1 it does not.
#
# Validating against the live server? Hold the lock SHARED for your whole run:
#   flock -s -w 7200 "${GENESIS_HOME:-$HOME/.genesis}/locks/update.lock" <your command>
# and deploy BEFORE you take it (a deploy inside your own hold waits on itself).
# A daemon your command leaves behind keeps holding the lock. While validators'
# holds overlap, a waiting deploy can starve: flock grants a late shared request
# ahead of a queued exclusive one, so the deploy may run out its --wait.
# The hold stops locked deploys, not every restarter (the watchdog, the
# dashboard's service routes, Guardian recovery) and not a bare `git pull`. So
# bracket the run: take the `bracket:` token `status` prints at the start, and
# run `status --verify <token>` at the end. The script decides; exit 0 is a
# valid run. A token exists only when the server is up, its boot commit is known,
# HEAD's runtime files are the ones it booted from and were at every commit HEAD
# held since the boot (after a pull of code, even one a later commit undid:
# restart first), and nothing under src/, config/, pyproject.toml or a script
# the server uses (the two lists in lib/deploy_status.sh) is edited outside
# git; otherwise it prints "unknown (<why>)", which no token matches. It
# covers the boot commit, the MainPID, systemd's invocation id (a pid can be
# reused, an invocation cannot), the scripts the server runs afresh as they
# stand at HEAD (_RUNTIME_FRESH_SCRIPTS: a pull of one voids the token and
# needs no restart) and a fingerprint of the ignored runtime files
# (a config/*.local.yaml, which git status never lists) and of the user overlays
# in ~/.genesis/config, which the loaders prefer. HEAD may move over docs, or
# over hooks and scripts the server never runs, without invalidating the run.
# Status prints the captured MainPID, invocation, edits and overrides used by
# its bracket calculation. These captures are separate reads, not an atomic
# snapshot of systemd, git and the filesystem.
# It is a TRIPWIRE, not a certificate: "valid" means none of those changes
# happened, not that nothing the server runs changed. It cannot see, and reads
# valid through: a change to the venv's installed packages (imported lazily
# too); the other files the server reads from ~/.genesis/config (a user
# outreach.yaml, genesis.yaml, modules/: only the *.local.yaml overlays are
# fingerprinted); a script the server reaches only through a systemd unit it
# starts or a Claude Code session it launches; an edit under src/, config/,
# pyproject.toml or a listed script made and undone
# without moving HEAD (by hand, a stash and its pop, a checkout of a file from
# another commit), including one present at boot; and a reflog rewritten or backdated (`git reflog expire
# --rewrite`, a move made with GIT_COMMITTER_DATE, a clock stepped back). Proving
# what the server runs needs the server to report its own identity.

set -euo pipefail

if [ -z "${HOME:-}" ]; then
    HOME="$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6)" || HOME=""
    [ -n "$HOME" ] || { echo "ERROR: HOME is unset and could not be resolved from passwd." >&2; exit 1; }
    export HOME
fi

die() { echo "ERROR: $*" >&2; exit 1; }
# A positive whole number by VALUE: `00` and `000` are zero, whatever they look like.
_positive_int() { [[ "$1" =~ ^[0-9]+$ ]] && [ "$((10#$1))" -gt 0 ]; }

# Every cd below runs with CDPATH unset: with CDPATH set, `cd` resolves a relative
# name against it and prints the directory it chose, which then lands in the
# captured path.
# GENESIS_DEPLOY_ROOT is a TEST seam: tests point it at a fixture tree so no test
# ever restarts the real runtime. Unset, it is the checkout this script lives in.
GENESIS_ROOT="${GENESIS_DEPLOY_ROOT:-$(unset CDPATH; cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)}"
# Test fence first (sourced): refuse before any side effect when a test points
# this script at live state. Libs load from THIS script's directory — the
# fixture GENESIS_DEPLOY_ROOT names has no scripts/lib — and the guard itself
# is a no-op unless GENESIS_TEST_FENCE_LIVE_ROOTS is set.
_SELF_DIR="$(unset CDPATH; cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/live_system_guard.sh
. "$_SELF_DIR/lib/live_system_guard.sh"
refuse_if_test_fenced_live "$GENESIS_ROOT" || exit 97
VENV_DIR="${GENESIS_DEPLOY_VENV:-$GENESIS_ROOT/.venv}"
UPDATE_STATE_FILE="$HOME/.genesis/update_state.json"
LOCK_FILE="${GENESIS_HOME:-$HOME/.genesis}/locks/update.lock"
# The loopback address, not a name: nothing in the resolver's configuration can
# point the health request elsewhere.
HEALTH_URL="http://127.0.0.1:5000/api/genesis/health"
LOCK_HELD_RC=200

# CC sessions lack the D-Bus env `systemctl --user` needs (same guard as update.sh).
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"

# Libs load from THIS script's directory: under the test seam the target tree is
# a fixture with no scripts/lib. (_SELF_DIR is resolved above, for the test fence.)
# shellcheck source=lib/guardian_pause.sh
. "$_SELF_DIR/lib/guardian_pause.sh"
# shellcheck source=lib/deploy_marker.sh
. "$_SELF_DIR/lib/deploy_marker.sh"
# shellcheck source=lib/alert_queue.sh
. "$_SELF_DIR/lib/alert_queue.sh"
# shellcheck source=lib/deploy_status.sh
. "$_SELF_DIR/lib/deploy_status.sh"
# The checkout checks and the collision scan, shared with update.sh (needs
# deploy_marker.sh's EPHEMERAL_DIRTY_RE, sourced above).
# shellcheck source=lib/deploy_checkout.sh
. "$_SELF_DIR/lib/deploy_checkout.sh"
# shellcheck source=lib/checkout_lock.sh
. "$_SELF_DIR/lib/checkout_lock.sh"
# Mutating, printing recovery helpers shared with update.sh.
# shellcheck source=lib/deploy_recovery.sh
. "$_SELF_DIR/lib/deploy_recovery.sh"
# shellcheck source=lib/server_session_refusal.sh
. "$_SELF_DIR/lib/server_session_refusal.sh"
# shellcheck source=lib/shared_mcp_units.sh
. "$_SELF_DIR/lib/shared_mcp_units.sh"
# The helpers that run AFTER the merge are read now, like the libs above: the
# merge may replace them on disk, and this run must use the versions it started
# with (`python3 -c "$CODE" args…` sees the same sys.argv as running the file).
# GENESIS_DEPLOY_PORT_PROBE is a TEST seam, like GENESIS_DEPLOY_ROOT: the
# fixture substitutes it so no test ever probes the live server's port.
_PORT_PROBE_PY="$(cat "${GENESIS_DEPLOY_PORT_PROBE:-$_SELF_DIR/lib/port_owned_by.py}")"
_MANIFEST_DELTA_PY="$(cat "$_SELF_DIR/lib/manifest_delta.py")"
_SERVING_COMMIT_PY="$(cat "$_SELF_DIR/lib/serving_commit.py")"
# Read for genesis_live_checkout (deploy_checkout.sh), which runs this copy.
_LIVE_CHECKOUT_PY="$(cat "$_SELF_DIR/lib/live_checkout.py")"
# The startup-progress reader (#5988), stdlib only. Missing, it reads as "no
# record", which is the health wait as it was before the module existed.
_STARTUP_PROGRESS_PY="$(cat "$_SELF_DIR/../src/genesis/util/startup_progress.py" 2>/dev/null || true)"

# Kept whole for the status hand-over below (the parse consumes "$@").
_ORIG_ARGS=("$@")
MODE=""
VERIFY=""
ALLOW_KILLING=""
# Two hours: a validation's documented hold is `flock -s -w 7200`, and a detached
# deploy that gave up sooner would leave nobody to retry it.
WAIT_S="${GENESIS_DEPLOY_LOCK_WAIT:-7200}"
while [ $# -gt 0 ]; do
    case "$1" in
        deploy|pull|restart|status)
            [ -z "$MODE" ] || die "one mode at a time (got '$MODE' and '$1')."
            MODE="$1"; shift ;;
        --wait) WAIT_S="${2:?--wait needs a value}"; shift 2 ;;
        --verify) VERIFY="${2:?--verify needs the token status printed}"; shift 2 ;;
        --allow-killing) ALLOW_KILLING="${2:?--allow-killing needs the sessions the refusal named (comma-separated) or all}"; shift 2 ;;
        --no-pull) die "--no-pull is now the restart mode: scripts/deploy_code_only.sh restart" ;;
        --no-restart) die "--no-restart is now the pull mode: scripts/deploy_code_only.sh pull" ;;
        *) die "unknown argument: $1 (modes: deploy, pull, restart, status)" ;;
    esac
done
MODE="${MODE:-deploy}"
[ -z "$VERIFY" ] || [ "$MODE" = status ] || die "--verify belongs to status (scripts/deploy_code_only.sh status --verify <token>)."
if [ -n "$ALLOW_KILLING" ]; then
    case "$MODE" in
        deploy|restart) ;;
        *) die "--allow-killing belongs to deploy and restart, the modes that restart the server." ;;
    esac
    genesis_check_allow_killing_items
fi
case "$WAIT_S" in
    ''|*[!0-9]*) die "the lock wait must be a whole number of seconds (got: $WAIT_S)" ;;
esac

# ── A linked worktree is never a deploy target ────────────────────────
# Git answers this (genesis_is_primary_checkout, in the shared lib); a path test
# alone misses a worktree added anywhere.
genesis_checkout_git_dirs "$GENESIS_ROOT"
# status is read-only, and validators usually work in a worktree: from one, it
# reports the main checkout, whose .git is the common dir.
if [ "$MODE" = status ] && [ -n "$_git_dir" ] && [ -n "$_common_dir" ] \
    && [ "$(unset CDPATH; cd -- "$_git_dir" && pwd -P)" != "$_common_dir" ] \
    && [ "$(basename -- "$_common_dir")" = .git ]; then
    GENESIS_ROOT="$(dirname -- "$_common_dir")"
    _git_dir="$_common_dir"
    echo "(from a linked worktree: reporting the main checkout, $GENESIS_ROOT)"
    # What `status` hashes and reports (the runtime path lists in lib/deploy_status.sh)
    # belongs to the tree being reported, and this worktree's copy, sourced above, can
    # be older or newer than main's. Hand over to the main checkout's own script with
    # the same arguments. GENESIS_DEPLOY_ROOT is dropped so that script takes its root
    # from where it lives; the guard variable stops a second hand-over. A main
    # checkout with no copy of this script keeps this one (and its lists).
    _main_self="$GENESIS_ROOT/scripts/deploy_code_only.sh"
    if [ -z "${GENESIS_DEPLOY_STATUS_HANDOVER:-}" ] && [ -f "$_main_self" ] \
        && [ "$(readlink -f -- "$_main_self")" != "$(readlink -f -- "${BASH_SOURCE[0]}")" ]; then
        exec env -u GENESIS_DEPLOY_ROOT GENESIS_DEPLOY_STATUS_HANDOVER=1 \
            bash "$_main_self" "${_ORIG_ARGS[@]}"
    fi
fi
genesis_is_primary_checkout "$GENESIS_ROOT" "$_git_dir" "$_common_dir" \
    || die "deploy_code_only.sh must run against the main checkout, not a worktree ($GENESIS_ROOT)."

# ── Checks a restart depends on ───────────────────────────────────────
# A server outside the unit, such as update.sh's nohup fallback after a failed
# restart, is out of systemctl's reach: stopping the unit leaves it serving (and
# lazily importing) from a tree the fast-forward is about to change, and a
# restart would not replace it. The server's process lock names its pid; one
# that is alive, is a `genesis serve`, and is not the unit's MainPID is outside.
# Sets _OUTSIDE_PID.
_server_outside_unit() {
    local lock="$HOME/.genesis/genesis-server.lock" pid main cmd
    [ -f "$lock" ] || return 1
    pid="$(tr -dc '0-9' < "$lock" 2>/dev/null || true)"
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null || return 1
    cmd="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)"
    [[ "$cmd" == *"genesis serve"* ]] || return 1
    main="$(systemctl --user show genesis-server -p MainPID --value 2>/dev/null || true)"
    [ "$pid" != "$main" ] || return 1
    _OUTSIDE_PID="$pid"
}

# Untracked files under what the server loads (the editable install imports a
# new module there; startup globs YAML under config/), less the paths update.sh
# excuses. Prints them; nothing when there are none. Unreadable dies.
_untracked_runtime() {
    local st
    st="$(git -C "$GENESIS_ROOT" status --porcelain --no-renames --untracked-files=all \
        -- src config pyproject.toml)" || die "cannot read the working tree's status — nothing changed."
    printf '%s\n' "$st" | grep '^??' | grep -vE "$EPHEMERAL_DIRTY_RE" || true
}

if [ "$MODE" = status ]; then
    _status_main "$VERIFY" && exit 0
    exit 1
fi

echo ""
echo "  Genesis code-only deploy ($MODE)"
echo "  ────────────────────────"

# ── The lock: exclusive, queuing ──────────────────────────────────────
mkdir -p "$(dirname "$LOCK_FILE")"
exec {_UPDATE_LOCK_FD}>"$LOCK_FILE"
if ! flock -w "$WAIT_S" "$_UPDATE_LOCK_FD"; then
    echo "ERROR: $LOCK_FILE still held after ${WAIT_S}s — update.sh, restore.sh or a" >&2
    echo "       validation hold (flock -s) is running. Nothing changed; retry when it ends." >&2
    exit "$LOCK_HELD_RC"
fi
echo "  Lock held (exclusive): $LOCK_FILE"

# Cleanup arms the moment the lock is ours. It resumes the Guardian and releases
# the marker (each a no-op unless taken), and alerts on a failure that happened
# AFTER the tree moved or the server was touched: the still-running server gives
# no sign of it otherwise.
_PHASE="checks"
_ALERTED=""
_RESET_NOTE=""
# Added to the failure alert below when a step knows more than the phase says.
_ALERT_DETAIL=""
# The next step the pull report names instead of a restart (lib/deploy_status.sh);
# cleared so an inherited value can change neither the report nor `status`.
_PENDING_NEXT=""
# Set by the pull on `live` whose rebuilt tree the venv cannot run.
_PULL_VENV_MISMATCH=""
# Set by the deploy on `live` whose rebuilt tree the venv cannot run: it still
# restarts, then ends in its own alert.
_VENV_MISMATCH=""
_cleanup() {
    local rc=$?
    # A second signal during cleanup must not cut it short (skipping the marker
    # release or the Guardian resume).
    trap '' INT TERM
    # A server this run stopped and has not started again goes back up on the
    # tree as it stands, before anything else: never left down.
    local _restarted_note=""
    if [ -n "${_STOPPED:-}" ]; then
        if systemctl --user start genesis-server {_UPDATE_LOCK_FD}>&- 2>/dev/null; then
            _restarted_note=" genesis-server, stopped for this deploy, was started again on that tree without a health check."
        else
            _restarted_note=" genesis-server was stopped for this deploy and could NOT be started again: it is DOWN."
        fi
    fi
    local _resets_note=""
    if [ -n "${_RESET_NOTE:-}" ]; then
        _resets_note=" Local edits saved under $EPHEMERAL_BACKUP_ROOT for the reset files:$_RESET_NOTE."
    fi
    if [ "$rc" -ne 0 ] && [ -z "$_ALERTED" ] && [ "$_PHASE" != "checks" ]; then
        local _sha
        _sha="$(git -C "$GENESIS_ROOT" rev-parse HEAD 2>/dev/null || echo unknown)"
        queue_alert critical deploy-code-only \
            "code-only deploy failed at phase $_PHASE ($_sha)" \
            "The code-only deploy ($MODE) stopped at phase '$_PHASE'. The tree is at $_sha and was NOT reverted (by design).${_restarted_note}${_resets_note}${_ALERT_DETAIL:+ $_ALERT_DETAIL} If the merge ran but no restart did, a running server still has the old code in memory and imports new files lazily. Converge by hand: journalctl --user -u genesis-server -n 50, then scripts/deploy_code_only.sh restart."
    fi
    _guardian_resume
    _release_deploy_marker
}
trap _cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# ── Refusals: nothing has changed yet ─────────────────────────────────
# BEGIN update-state-refusal
# An update.sh run's state file refuses this deploy while it still guards code that
# run merged and never activated, or a merge conflict it is waiting on. The rule is
# scripts/lib/update_state_guard.py, the one update.sh, bootstrap, the live engine
# and the dashboard use (#3139): exit 10 means nothing to guard (a finished run, or
# one that stopped before merging anything); any other exit, a check that crashed or
# could not run included, refuses with the guard's own remedy. Under the exclusive
# lock no update.sh can be running. A leftover that guards nothing is removed before
# a mode that moves HEAD (deploy, pull): once HEAD moves, a "fetching" or "merging"
# state no longer sits at its rollback tag and would read as guarding merged code
# it never merged (the supervised Apply clears it the same way).
if [ -e "$UPDATE_STATE_FILE" ] || [ -L "$UPDATE_STATE_FILE" ]; then
    _state_rc=0
    _state_msg="$(python3 -I -S "$_SELF_DIR/lib/update_state_guard.py" "$UPDATE_STATE_FILE" "$GENESIS_ROOT" 2>&1)" \
        || _state_rc=$?
    [ "$_state_rc" -eq 10 ] \
        || die "${_state_msg:-$UPDATE_STATE_FILE could not be checked (exit $_state_rc), so it is kept.}"
    if [ "$MODE" = deploy ] || [ "$MODE" = pull ]; then
        rm -f "$UPDATE_STATE_FILE" \
            || die "$UPDATE_STATE_FILE guards nothing but could not be removed before the pull; remove it, then re-run."
    fi
fi
# END update-state-refusal
# `live`, the integration branch scripts/deploy_candidates builds from the deploy
# manifest, is never pulled into: a fast-forward from upstream would drop every
# candidate. restart runs on it as it stands; pull and deploy move it with the
# engine's rebuild (#2978, #6003).
_ON_LIVE=""
_live_rc=0
genesis_live_checkout "$GENESIS_ROOT" || _live_rc=$?
case "$_live_rc" in
    0)
        _ON_LIVE=1
        # Spelled as _checkout_unmoved reads it before the restart (`--short`,
        # which prints heads/live when a tag shares the name).
        _branch="$(git -C "$GENESIS_ROOT" symbolic-ref --short -q HEAD || true)"
        ;;
    1)
        # No override here: GENESIS_ALLOW_NON_DEPLOY_BRANCH is update.sh's alone.
        genesis_deploy_branch_ok "$GENESIS_ROOT" \
            || die "$GENESIS_ROOT is on '${_branch:-a detached HEAD}', not $DEPLOY_BRANCH."
        ;;
    *)
        die "cannot tell whether $GENESIS_ROOT is on the live branch the deploy manifest builds (the manifest or git could not be read). Nothing was deployed."
        ;;
esac
# The engine of `live` takes its root from its own path, never from the
# environment, so it rebuilds the checkout it lives in: that must be this one.
# GENESIS_DEPLOY_CANDIDATES_ENGINE is a TEST seam, read only beside the
# GENESIS_DEPLOY_ROOT one: a stub stands in for the engine, which would otherwise
# rebuild this script's own checkout rather than the fixture.
_ENGINE="$_SELF_DIR/deploy_candidates.py"
if [ -n "${GENESIS_DEPLOY_ROOT:-}" ] && [ -n "${GENESIS_DEPLOY_CANDIDATES_ENGINE:-}" ]; then
    _ENGINE="$GENESIS_DEPLOY_CANDIDATES_ENGINE"
fi
if [ -n "$_ON_LIVE" ] && [ "$MODE" != restart ] && [ "$_ENGINE" = "$_SELF_DIR/deploy_candidates.py" ] \
    && [ "$(unset CDPATH; cd -- "$_SELF_DIR/.." && pwd -P)" != "$(unset CDPATH; cd -- "$GENESIS_ROOT" && pwd -P)" ]; then
    die "the live engine $_ENGINE acts on the checkout it lives in, not $GENESIS_ROOT: run that checkout's own scripts/deploy_code_only.sh. Nothing changed."
fi
# After the branch check, on purpose: anything sourced before it runs first, so a
# candidate editing it could switch the refusal off.
# shellcheck source=scripts/lib/gnu_timeout.sh
. "$_SELF_DIR/lib/gnu_timeout.sh"
# Unreadable refuses (see genesis_tracked_dirty_paths for why it is read apart).
_dirty="$(genesis_tracked_dirty_paths "$GENESIS_ROOT")" \
    || die "cannot read the working tree's status — nothing was deployed."
if [ -n "$_dirty" ]; then
    echo "ERROR: $GENESIS_ROOT has uncommitted tracked changes. Nothing was deployed:" >&2
    echo "$_dirty" >&2
    genesis_has_flagged_entries "$GENESIS_ROOT" \
        && echo "  (A listed path git status does not show is flagged: see 'git ls-files -v'; clear it with git update-index --no-assume-unchanged or --no-skip-worktree.)" >&2
    exit 1
fi
# The dependency gate asks $VENV_DIR, so the unit must RUN $VENV_DIR: its python
# path is fixed in the unit file at install time and need not be this checkout's
# .venv. Compared as directories, never by resolving the interpreter (a venv's
# python is a symlink to the base one). Unreadable refuses. bootstrap renders the
# unit for this checkout's .venv, and `update.sh --post-merge` runs bootstrap
# whether or not there is anything to merge.
_unit_python="$(systemctl --user show genesis-server -p ExecStart --value 2>/dev/null \
    | sed -n 's/^{ path=\([^ ;]*\) .*$/\1/p' | head -n 1 || true)"
[ -n "$_unit_python" ] || die "cannot read which python genesis-server runs (systemctl show ExecStart)."
[ "$(realpath -m "$(dirname "$_unit_python")")" = "$(realpath -m "$VENV_DIR/bin")" ] \
    || die "genesis-server runs $_unit_python, not $VENV_DIR — run scripts/update.sh --post-merge, whose bootstrap renders the unit for this checkout's venv."
_unit_dir_is_ours \
    || die "genesis-server runs in ${_UNIT_DIR:-a working directory systemctl did not report}, not $GENESIS_ROOT — run scripts/update.sh --post-merge, whose bootstrap renders the unit for this checkout."
# What this run checked, and what a restart must find: HEAD now, or the upstream
# commit once a fast-forward lands.
_CHECKED="$(git -C "$GENESIS_ROOT" rev-parse HEAD)"
if [ "$MODE" != pull ]; then
    _extra="$(_untracked_runtime)"
    if [ -n "$_extra" ]; then
        echo "ERROR: untracked files under src/, config/ or pyproject.toml would load with the restart. Nothing was deployed:" >&2
        echo "$_extra" >&2
        exit 1
    fi
    if _server_outside_unit; then
        die "a genesis server outside the systemd unit (pid $_OUTSIDE_PID) holds the server lock; stopping or restarting the unit would not replace it — stop it, or run scripts/update.sh, which does."
    fi
fi
# The deploy marker is taken NOW, before any pull, in every mode: a live foreign
# holder (a dashboard update between its tiers, a restore) is refused before the
# tree moves, and nothing can take the marker between our check and our restart.
# Released by _cleanup.
_marker_rc=0
_acquire_deploy_marker || _marker_rc=$?
if [ "$_marker_rc" -eq 2 ]; then
    die "cannot write the deploy marker $DEPLOY_MARKER_FILE — without it the watchdog could restart genesis-server mid-deploy."
elif [ "$_marker_rc" -ne 0 ]; then
    die "a live deploy (pid $DEPLOY_MARKER_HOLDER) holds $DEPLOY_MARKER_FILE — a dashboard update or a restore is running."
fi

# _extras_advisory <what> <pyproject text>: a WARNING, never a refusal, when the
# optional groups every install installs (INSTALL_EXTRAS in the gate) are not all
# present. A failed non-fatal extras step legitimately leaves them incomplete,
# so the deploy goes on. Only `missing:` / `unsatisfied:` lines warn, so anything
# else the gate prints (it could not tell, a group the pyproject does not declare,
# or a gate that predates --extras and reads it as a checkout path) stays silent.
# Plain update.sh would stop at "Already up to date"
# on a current tree, so the remedy names --post-merge, which always reinstalls.
_extras_advisory() {
    local what="$1" pyproject="$2" out rc=0
    out="$(printf '%s\n' "$pyproject" | "$VENV_DIR/bin/python" -P "$_SELF_DIR/lib/venv_matches_pyproject.py" --extras 2>/dev/null)" || rc=$?
    [ "$rc" -eq 1 ] || return 0
    # Packages only: a group the pyproject does not declare is not something a
    # reinstall fixes (tests/test_scripts/test_venv_matches_pyproject.py keeps the
    # install set declared), so it is no reason to warn here.
    out="$(printf '%s\n' "$out" | grep -E '^(missing|unsatisfied):')" || return 0
    echo "WARNING: the venv lacks optional packages every install installs ($what's pyproject.toml); the deploy continues. Install them with scripts/update.sh --post-merge:" >&2
    printf '%s\n' "$out" | sed 's/^/         /' >&2
}

# Does the venv match the pyproject.toml read from stdin (<what> names that
# tree)? A code-only deploy never reinstalls, so any difference goes to the
# command in <remedy>, which does. Exit 3 is the one difference a reinstall
# cannot fix: this interpreter is outside the incoming requires-python (too old,
# or too new for its upper bound).
# _DEPS_RC keeps the gate's exit (3: the Python version, which no reinstall fixes).
_DEPS_RC=0
_deps_ok() {
    local what="$1" remedy="$2" out rc=0 pyproject
    pyproject="$(cat)"
    out="$(printf '%s\n' "$pyproject" | "$VENV_DIR/bin/python" -P "$_SELF_DIR/lib/venv_matches_pyproject.py" "$GENESIS_ROOT" 2>&1)" || rc=$?
    _DEPS_RC="$rc"
    case "$rc" in
        0)
            _extras_advisory "$what" "$pyproject"
            return 0
            ;;
        3) echo "ERROR: $what needs a Python version (its requires-python) that this venv does not run, and a reinstall cannot change that:" >&2 ;;
        *) echo "ERROR: the venv does not match $what's pyproject.toml — run $remedy instead:" >&2 ;;
    esac
    echo "$out" | sed 's/^/         /' >&2
    return 1
}

# _deploy_health_paths <NAME> <ref>: a path list the repo's own deploy-health
# snapshot keeps at <ref> (read by AST, no import), never re-listed here. Prints
# one path per line; nothing if unreadable.
_deploy_health_paths() {
    local name="$1" ref="$2" src
    src="$(git -C "$GENESIS_ROOT" show "$ref:src/genesis/observability/snapshots/deploy_health.py" 2>/dev/null)" || return 0
    DH_SRC="$src" "$VENV_DIR/bin/python" -I -S -c '
import ast, os, sys
for node in ast.parse(os.environ["DH_SRC"]).body:
    if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == sys.argv[1] for t in node.targets):
        print("\n".join(ast.literal_eval(node.value)))
' "$name" 2>/dev/null || true
}

# What the tmp watchgod runs from the tree at <ref>: its script and the libs it
# sources, read from its own `source` lines rather than listed here.
_watchgod_paths() {
    local src
    src="$(git -C "$GENESIS_ROOT" show "$1:scripts/tmp_watchgod.sh" 2>/dev/null)" || return 0
    echo scripts/tmp_watchgod.sh
    printf '%s\n' "$src" | grep -oE '\$_SCRIPT_DIR/lib/[A-Za-z0-9_]+\.sh' | sed 's#^\$_SCRIPT_DIR/#scripts/#' || true
}

# Each list is the union of its pre-merge and incoming versions: the running
# processes loaded the old list, and the next ones load the new.
_both_refs() {
    { "$@" "$_head"; "$@" "$_upstream"; } | sort -u
}

# The pre-restart identity and manifest, read while the old server is ALIVE (a
# stopped unit reports MainPID 0, and its manifest then belongs to nobody). They
# are what makes the health check about the RESTARTED unit rather than about
# whatever answers on the port, and the baseline for the subsystem delta. Read
# once per run.
_BASELINE_READ=""
_read_baseline() {
    [ -z "$_BASELINE_READ" ] || return 0
    _SERVER_PID_BEFORE="$(systemctl --user show genesis-server -p MainPID --value 2>/dev/null || true)"
    _SERVER_INV_BEFORE="$(systemctl --user show genesis-server -p InvocationID --value 2>/dev/null || true)"
    _MANIFEST_BEFORE="$(cat "$HOME/.genesis/bootstrap_manifest.json" 2>/dev/null || true)"
    _read_serving
    echo "  The server booted from ${SERVING:-an unknown commit ($SERVING_WHY)}."
    _BASELINE_READ=1
}

# The last word before any restart, as close to it as the script can put it: the
# checkout must still be exactly the commit this run checked (_CHECKED), with no
# tracked change and no untracked file under what the server loads, and no
# server may be running outside the unit. The lock serializes deploys, not a
# bare git command or an editor, so this is checked here, not only at the start.
# Returns 1 with _BLOCKED saying why; the caller decides what a "no" means (a
# refusal while the server is untouched, see _restart_or_refuse).
_checkout_unmoved() {
    local head br
    head="$(git -C "$GENESIS_ROOT" rev-parse HEAD 2>/dev/null || echo unreadable)"
    br="$(git -C "$GENESIS_ROOT" symbolic-ref --short -q HEAD || true)"
    [ "$head" = "$_CHECKED" ] && [ "$br" = "$_branch" ] && return 0
    _BLOCKED="the checkout moved during this run (now ${br:-a detached HEAD} at $head; this run checked $_CHECKED) — something outside the lock changed it"
    return 1
}
_ready_to_restart() {
    local st dirty extra
    _checkout_unmoved || return 1
    if ! st="$(git -C "$GENESIS_ROOT" status --porcelain --no-renames --untracked-files=all 2>/dev/null)"; then
        _BLOCKED="cannot read the working tree's status before the restart"
        return 1
    fi
    dirty="$(printf '%s\n' "$st" | grep -v '^??' | grep -vE "$EPHEMERAL_DIRTY_RE" | grep -v '^$' || true)"
    if [ -n "$dirty" ]; then
        _BLOCKED="tracked files changed during this run: $(printf '%s\n' "$dirty" | head -n 5 | cut -c4- | paste -sd ' ' -)"
        return 1
    fi
    extra="$(printf '%s\n' "$st" | grep '^?? ' | cut -c4- | grep -E '^(src/|config/|pyproject\.toml$)' \
        | sed 's/^/?? /' | grep -vE "$EPHEMERAL_DIRTY_RE" | cut -c4- || true)"
    if [ -n "$extra" ]; then
        _BLOCKED="untracked files under src/, config/ or pyproject.toml would load: $(printf '%s\n' "$extra" | head -n 5 | paste -sd ' ' -) — commit or move them aside"
        return 1
    fi
    if _server_outside_unit; then
        _BLOCKED="a server outside the systemd unit (pid $_OUTSIDE_PID) holds the server lock, and a restart would not replace it — stop it, or run scripts/update.sh, which does"
        return 1
    fi
}

# After a "no" from the checks above: while the server is untouched, a refusal
# (nothing changed, nobody paged). Once deploy has stopped it, refusing would
# leave it down, so the restart goes ahead on the tree as it stands, with the
# health and identity checks, and the run ends in a critical alert naming why
# the tree was not the one checked (owner ruling on #2557, 2026-09-29).
_UNVERIFIED=""
_restart_or_refuse() {
    [ -n "$_STOPPED" ] || die "$_BLOCKED — nothing was restarted."
    [ -z "$_UNVERIFIED" ] || return 0
    _UNVERIFIED="$_BLOCKED"
    SHA="$(git -C "$GENESIS_ROOT" rev-parse HEAD 2>/dev/null || echo unreadable)"
    echo "  WARNING: $_UNVERIFIED." >&2
    echo "  The server is stopped, so it is restarted on the tree as it stands ($SHA), health-checked, and alerted." >&2
}

# deploy's stop before the fast-forward (on `live`, the rebuild). _STOPPED stays set until the server is
# started again; the exit trap starts it if this run ends first, so a failure
# never leaves it down.
_STOPPED=""
_PAUSED_THIS_RUN=""
_stop_for_deploy() {
    _read_baseline
    _guardian_pause
    _PAUSED_THIS_RUN=1
    # The session scan is the LAST thing before the stop: the Guardian pause above
    # can take two bounded ssh calls, and a session spawned during them would
    # otherwise die unlisted. A refusal here is still phase "checks": the exit trap
    # resumes the Guardian and pages no one.
    _refuse_if_sessions
    _PHASE="stopping"
    if [ -n "$_ON_LIVE" ]; then
        echo "  Stopping genesis-server before the rebuild…"
    else
        echo "  Stopping genesis-server before the fast-forward…"
    fi
    _STOPPED=1
    systemctl --user stop genesis-server {_UPDATE_LOCK_FD}>&-
    _PHASE="stopped"
}

# Flags for every git call here that could start git's auto-maintenance. It runs
# in the FOREGROUND (gc.autoDetach=false) so nothing outlives the script or keeps
# the lock fd, but then `git maintenance run --auto` runs inside the bounded fetch
# and inside the fast-forward while the server is stopped: minutes on a checkout
# with many unreachable objects, failing the fetch and stretching the outage
# (#3737). So auto-maintenance is off for these calls; ordinary git use elsewhere
# still runs it, detached. Measured on git 2.43: maintenance.auto=false stops the
# maintenance process; gc.auto=0 alone already stops the gc and prune, and covers
# a git that runs `gc --auto` directly. An older git ignores an unknown key.
_GIT_NO_AUTO_MAINT=(-c gc.autoDetach=false -c maintenance.auto=false -c gc.auto=0)

# The files the range $_head..$_upstream changes under the given paths.
# --no-renames: with rename detection on (git's default), a file MOVED out of a
# path lists only its destination.
_range_changed() { git -C "$GENESIS_ROOT" diff --no-renames --name-only "$_head" "$_upstream" -- "$@"; }

# Advisory, for the range $_head..$_upstream: what this deploy does NOT activate.
# scripts/hooks is on the snapshot's list but is applied here: the tree runs the
# Claude Code hooks, and the git hook copies are synced after the move.
_activation_notes() {
    local _tier2 _guardian _watchgod _activation _host _wg
    mapfile -t _tier2 < <(_both_refs _deploy_health_paths TIER2_PATHS | grep -vx 'scripts/hooks' || true)
    mapfile -t _guardian < <(_both_refs _deploy_health_paths GUARDIAN_HOST_PATHS)
    mapfile -t _watchgod < <(_both_refs _watchgod_paths)
    if [ "${#_tier2[@]}" -eq 0 ] || [ "${#_guardian[@]}" -eq 0 ]; then
        echo "  NOTE: cannot read the deploy-health path lists at either end of this range;"
        echo "        the notes on activation paths and host Guardian code are skipped."
    fi
    if [ "${#_tier2[@]}" -gt 0 ]; then
        _activation="$(_range_changed "${_tier2[@]}" || true)"
        if [ -n "$_activation" ]; then
            echo "  NOTE: this range changes activation paths a code-only deploy does not apply"
            echo "        (systemd units, the bootstrap, the Claude Code pin, dependencies). Run scripts/update.sh for those:"
            echo "$_activation" | sed 's/^/          /'
        fi
    fi
    if [ "${#_guardian[@]}" -gt 0 ]; then
        _host="$(_range_changed "${_guardian[@]}" || true)"
        if [ -n "$_host" ]; then
            echo "  NOTE: this range changes code the host Guardian runs; the host keeps the old copy"
            echo "        until scripts/update.sh redeploys it:"
            echo "$_host" | sed 's/^/          /'
        fi
    fi
    if [ "${#_watchgod[@]}" -gt 0 ]; then
        _wg="$(_range_changed "${_watchgod[@]}" || true)"
        if [ -n "$_wg" ]; then
            echo "  NOTE: this range changes code genesis-tmp-watchgod runs from the tree; the running"
            echo "        watchgod keeps its old copy until it restarts (scripts/update.sh restarts it):"
            echo "$_wg" | sed 's/^/          /'
        fi
    fi
}

# ── Excused local edits a move would overwrite ───────────────────────
# AGENTS.md and config/procedure_triggers.yaml are machine-written and excused by
# the dirty-tree refusal, so a move over a local edit to one would abort. They are
# backed up (the timestamp-pid root is shared with update.sh) and reset to HEAD
# first. Which ones is the predicate passed in: _needs_reset on main, where the
# range is known (edited AND changed by it); _needs_reset_live on `live`, where
# the rebuild's tip is not known until it runs (edited at all). _reset holds them.
_RESETTABLE=(AGENTS.md config/procedure_triggers.yaml)
_reset=()
_excused_edit() {
    git -C "$GENESIS_ROOT" ls-files --error-unmatch "$1" >/dev/null 2>&1 \
        && ! git -C "$GENESIS_ROOT" diff --quiet HEAD -- "$1" 2>/dev/null
}
_needs_reset() { _excused_edit "$1" && [ -n "$(_range_changed "$1")" ]; }
_needs_reset_live() { _excused_edit "$1"; }

# Before any stop: back up each edit <predicate> names, while the server is
# still untouched.
_backup_resets() {
    local f
    _reset=()
    for f in "${_RESETTABLE[@]}"; do
        if "$1" "$f"; then
            _reset+=("$f")
        fi
    done
    for f in "${_reset[@]}"; do
        if ! _ephemeral_backup "$f" "$EPHEMERAL_BACKUP_ROOT"; then
            die "could not back up local edits to $f under $EPHEMERAL_BACKUP_ROOT — server NOT stopped; nothing changed."
        fi
        echo "  Backed up local edits to $f: $EPHEMERAL_BACKUP_ROOT/$f"
    done
}

# After the stop (or where a stop would be): a stop hook or another writer may
# have changed a file since the first copy (its newer content is saved apart
# rather than over the first), or first dirtied one during the stop.
_backup_late_resets() {
    local f r
    for f in "${_reset[@]}"; do
        _ephemeral_backup_is_current "$f" "$EPHEMERAL_BACKUP_ROOT" && continue
        if ! _ephemeral_backup "$f" "$EPHEMERAL_BACKUP_ROOT/late"; then
            die "could not back up local edits to $f under $EPHEMERAL_BACKUP_ROOT/late — leaving the edit in place."
        fi
        echo "  Backed up updated local edits to $f: $EPHEMERAL_BACKUP_ROOT/late/$f"
    done
    for f in "${_RESETTABLE[@]}"; do
        for r in "${_reset[@]}"; do
            [ "$r" = "$f" ] && continue 2
        done
        if "$1" "$f"; then
            if ! _ephemeral_backup "$f" "$EPHEMERAL_BACKUP_ROOT/late"; then
                die "could not back up local edits to $f under $EPHEMERAL_BACKUP_ROOT/late — leaving the edit in place."
            fi
            echo "  Backed up local edits made during the stop to $f: $EPHEMERAL_BACKUP_ROOT/late/$f"
            _reset+=("$f")
        fi
    done
}

# Reset each backed-up file to HEAD for the <what> (merge, rebuild), with
# genesis-checkout.lock held.
_apply_resets() {
    local f
    for f in "${_reset[@]}"; do
        echo "  Resetting $f to HEAD for the $1; its local edits are saved under $EPHEMERAL_BACKUP_ROOT."
        if genesis_without_checkout_lock git -C "$GENESIS_ROOT" checkout HEAD -- "$f"; then
            _RESET_NOTE="$_RESET_NOTE $f"
        else
            die "could not reset $f to HEAD; its local edit is left in place and backed up under $EPHEMERAL_BACKUP_ROOT."
        fi
    done
}

# A rebuild that refused moved nothing: each file _apply_resets reset gets its
# edit back from its newest backup (late/ when the stop dirtied it again), the
# index part first, then the file, under genesis-checkout.lock. A file that
# changed again since its reset (a writer during the engine's run, which held
# no lock of ours) is left as it is: the backup would overwrite newer content.
# The lock wait is short: the server may still be stopped. Clears _RESET_NOTE
# of each file put back; one that is not is named.
_restore_resets() {
    local f d note=""
    [ -n "$_RESET_NOTE" ] || return 0
    if ! GENESIS_CHECKOUT_LOCK_WAIT_S=30 genesis_checkout_lock "$GENESIS_ROOT"; then
        echo "  The checkout is busy (genesis-checkout.lock): the reset files are left reset." >&2
        return 0
    fi
    _retire_stale_index_lock
    for f in $_RESET_NOTE; do
        d="$EPHEMERAL_BACKUP_ROOT/late/$f"
        [ -d "$d" ] || d="$EPHEMERAL_BACKUP_ROOT/$f"
        if ! git -C "$GENESIS_ROOT" diff --quiet HEAD -- "$f" 2>/dev/null \
            || ! git -C "$GENESIS_ROOT" diff --cached --quiet HEAD -- "$f" 2>/dev/null; then
            echo "  $f changed again after its reset; left as it is (its earlier edits are under $EPHEMERAL_BACKUP_ROOT)." >&2
            note="$note $f"
            continue
        fi
        if { [ ! -s "$d/index.patch" ] \
                || genesis_without_checkout_lock git -C "$GENESIS_ROOT" apply --cached --whitespace=nowarn "$d/index.patch"; } \
            && if [ -e "$d/current" ]; then cp -p "$d/current" "$GENESIS_ROOT/$f"; else rm -f "$GENESIS_ROOT/$f"; fi; then
            echo "  Put back the local edits to $f (a copy stays under $EPHEMERAL_BACKUP_ROOT)."
        else
            note="$note $f"
        fi
    done
    genesis_checkout_unlock
    _RESET_NOTE="$note"
}

# BEGIN stale-index-lock (#3792): a dead git's .git/index.lock would make every
# index write that follows fail; retire it when no process holds it. Called with
# genesis-checkout.lock held.
_retire_stale_index_lock() {
    local _sil_rc=0 _sil_out
    _sil_out="$(python3 -I -S "$_SELF_DIR/lib/stale_index_lock.py" "$GENESIS_ROOT" 2>&1)" || _sil_rc=$?
    case "$_sil_rc" in
        0) case "$_sil_out" in *"left "*) echo "  $_sil_out" ;; esac ;;
        3)
            echo "  $_sil_out"
            queue_alert warning deploy-code-only "code-only deploy: cleared a stale .git/index.lock" "$_sil_out"
            ;;
        *) echo "  WARNING: ${_sil_out:-stale-index-lock check failed (exit $_sil_rc)}" ;;
    esac
}
# END stale-index-lock

# ── Pull ──────────────────────────────────────────────────────────────
# The pull for <branch>: a bounded fetch of that branch's configured upstream,
# the dependency gate on the INCOMING pyproject.toml, then a fast-forward. The
# branch is an argument so that another way of advancing the tree can sit
# beside this one, dispatched on the branch, without touching the lock, marker,
# restart or health sections. Sets _PULL_FROM to HEAD before the merge.
_pull() {
    local branch="$1"
    local _hidden_dirty="" _hidden_line="" _hidden_path="" _hidden_range=""
    _fetch_timeout="${GENESIS_DEPLOY_FETCH_TIMEOUT:-120}"
    # `timeout 0` means NO limit, and so does `timeout 00`: judge the VALUE, never
    # the spelling.
    _positive_int "$_fetch_timeout" \
        || die "GENESIS_DEPLOY_FETCH_TIMEOUT must be a positive number of seconds (got: $_fetch_timeout)"
    _fetch_timeout=$((10#$_fetch_timeout))
    echo "  Fetching (bounded, ${_fetch_timeout}s)…"
    # Every git that could outlive this script runs in the foreground and without
    # the lock fd, with auto-maintenance off (_GIT_NO_AUTO_MAINT, above).
    # Only the branch's configured upstream: a bare `git fetch` pulls every branch on the
    # remote (dozens of PR branches), all of it while the exclusive lock is held.
    _remote="$(git -C "$GENESIS_ROOT" config --get "branch.$branch.remote" || true)"
    _merge_ref="$(git -C "$GENESIS_ROOT" config --get "branch.$branch.merge" || true)"
    [ -n "$_remote" ] && [ -n "$_merge_ref" ] || die "$branch has no upstream to pull from."
    timeout -k 10 "$_fetch_timeout" git "${_GIT_NO_AUTO_MAINT[@]}" -C "$GENESIS_ROOT" fetch -q "$_remote" "$_merge_ref" {_UPDATE_LOCK_FD}>&- \
        || die "fetch failed or timed out — nothing changed."
    _upstream="$(git -C "$GENESIS_ROOT" rev-parse --verify -q "$branch@{u}" || true)"
    [ -n "$_upstream" ] || die "$branch has no upstream to pull from."
    _head="$(git -C "$GENESIS_ROOT" rev-parse HEAD)"
    _PULL_FROM="$_head"
    if [ "$_head" = "$_upstream" ]; then
        echo "  Already at the upstream tip."
        # Nothing to merge, so plain update.sh would stop at "Already up to date"
        # without reinstalling (unless update.sh-only paths changed since its
        # last recorded run); --post-merge always reinstalls, without merging.
        _deps_ok "the working tree" "scripts/update.sh --post-merge" < "$GENESIS_ROOT/pyproject.toml" || exit 1
        return 0
    fi
    git -C "$GENESIS_ROOT" merge-base --is-ancestor "$_head" "$_upstream" \
        || die "$branch has diverged from its upstream — nothing changed; reconcile by hand."
    # The dependency gate reads the INCOMING pyproject.toml, before the merge, so
    # a refusal leaves the tree untouched. update.sh merges it and reinstalls.
    git -C "$GENESIS_ROOT" show "$_upstream:pyproject.toml" | _deps_ok "$_upstream" "scripts/update.sh" \
        || exit 1
    _hidden_dirty="$(_genesis_hidden_dirty_lines "$GENESIS_ROOT")" \
        || die "cannot inspect files hidden by assume-unchanged or skip-worktree — nothing changed."
    while IFS= read -r _hidden_line; do
        _hidden_path="${_hidden_line:3}"
        case "$_hidden_path" in
            AGENTS.md|config/procedure_triggers.yaml)
                _hidden_range="$(_range_changed "$_hidden_path")" \
                    || die "cannot inspect whether the range changes $_hidden_path — nothing changed."
                if [ -n "$_hidden_range" ]; then
                    die "$_hidden_path has local changes hidden by assume-unchanged or skip-worktree, and this range changes it — clear the flag first (git update-index --no-assume-unchanged -- $_hidden_path, or --no-skip-worktree), then rerun; nothing changed."
                fi
                ;;
        esac
    done <<< "$_hidden_dirty"
    # Excused dirty files that the incoming range ALSO changes. The regenerable
    # ones are cleared, exactly as update.sh does before its merge (they rewrite
    # themselves); otherwise the merge would abort on them every time. The
    # transitional ones hold live install-local data that update.sh backs up
    # first, so a range touching them is update.sh's job.
    for _f in .claude/settings.local.json .serena/project.yml src/genesis/identity/USER.md; do
        if ! git -C "$GENESIS_ROOT" diff --quiet HEAD -- "$_f" 2>/dev/null && [ -n "$(_range_changed "$_f")" ]; then
            die "$_f is edited locally and changed upstream — run scripts/update.sh, which carries it across."
        fi
    done
    # Paths the range brings in that already exist here, untracked (on a fast-forward
    # these can only be additions: every path it changes is tracked here) (or with a file
    # where a parent directory goes): git would overwrite an IGNORED one without
    # asking. The scan is the shared lib's genesis_range_collisions; only what git
    # does NOT track counts.
    _coll_rc=0
    _collisions="$(genesis_range_collisions "$GENESIS_ROOT" "$_head" "$_upstream")" || _coll_rc=$?
    [ "$_coll_rc" -ne 2 ] || die "cannot list the files this range adds — nothing changed."
    if [ -n "$_collisions" ]; then
        _collisions+=$'\n'
        echo "ERROR: this range adds files that already exist here, untracked; the fast-forward would overwrite them:" >&2
        printf '%s' "$_collisions" | sed 's/^/         /' >&2
        die "move them aside first (scripts/update.sh carries .claude/settings.local.json, .serena/project.yml and src/genesis/identity/USER.md across) — nothing changed."
    fi
    _activation_notes
    _backup_resets _needs_reset
    # deploy stops the server BEFORE the fast-forward, as update.sh does: the
    # editable install imports src/ from disk, so a live server would serve
    # requests against a mix of old and new modules until its restart. pull keeps
    # the server running by design, and reports the pending changes instead.
    # A range that leaves the server's files as it booted them (docs, hooks)
    # needs neither the stop nor the restart, but only if HEAD has held no other
    # runtime files since the boot: a module the server imported from a pulled
    # tree stays loaded after a later commit restores the files.
    if ! genesis_checkout_lock "$GENESIS_ROOT"; then
        die "checkout busy (a Claude launch holds genesis-checkout.lock); nothing changed"
    fi
    _retire_stale_index_lock
    if [ "$MODE" = deploy ]; then
        _read_baseline
        if [ -n "$SERVING" ] && _runtime_held "$_upstream"; then
            echo "  Nothing the server loads changes in $_head..$_upstream, nor since its boot: no stop, no restart."
        else
            _stop_for_deploy
        fi
    fi
    _backup_late_resets _needs_reset
    # The tree's state before this run touches it, leaving out the files reset
    # below: a merge git refuses counts as "nothing merged" only when HEAD and
    # this status come back unchanged.
    _status_outside_resets() {
        local p excl=()
        for p in "${_reset[@]}"; do excl+=(":(exclude,literal)$p"); done
        git -C "$GENESIS_ROOT" status --porcelain -- . "${excl[@]}" 2>/dev/null
    }
    _status_before="$(_status_outside_resets)" || _status_before="unreadable before"
    _PHASE="merging"
    _apply_resets merge
    # Safe for this script to merge the tree it runs from: git REPLACES a changed
    # file rather than rewriting it in place, so bash keeps reading the old copy
    # (measured, git 2.43). update.sh copies itself to temp instead.
    # A merge git refuses (an untracked file in the way, say) leaves the tree
    # where it was: that is a refusal like the others, not a failure to alert on.
    # "Where it was" means HEAD AND the working tree's status outside the resets,
    # so a merge that failed partway still alerts.
    # --no-overwrite-ignore: git overwrites an IGNORED file in the way by default.
    # The collision scan above refuses early, while the server is untouched, but
    # a file written between that scan and this merge (the server, another
    # session) would be lost; with the flag git refuses it too, at the merge
    # itself, leaving HEAD and the tree as they were (measured, git 2.43).
    if ! genesis_without_checkout_lock git "${_GIT_NO_AUTO_MAINT[@]}" -C "$GENESIS_ROOT" merge --ff-only --no-overwrite-ignore -q "$_upstream" {_UPDATE_LOCK_FD}>&-; then
        _status_after="$(_status_outside_resets)" || _status_after="unreadable after"
        if [ "$(git -C "$GENESIS_ROOT" rev-parse HEAD 2>/dev/null)" = "$_head" ] \
            && [ "$_status_after" = "$_status_before" ]; then
            # Nothing merged, and a server this run stopped goes back up on the
            # same tree; only if that fails does the exit still alert.
            if [ -n "$_STOPPED" ]; then
                echo "  Starting genesis-server again on the unchanged tree…"
                genesis_checkout_unlock
                systemctl --user start genesis-server {_UPDATE_LOCK_FD}>&- && _STOPPED=""
            fi
            [ -n "$_STOPPED" ] || _PHASE="checks"
            die "git refused the fast-forward to $_upstream (see above) — nothing merged.${_RESET_NOTE:+ Local edits saved under $EPHEMERAL_BACKUP_ROOT for the reset files:$_RESET_NOTE.}"
        fi
        exit 1
    fi
    _PHASE="merged"
    genesis_checkout_unlock
    _CHECKED="$_upstream"
    echo "  Merged $_head..$_upstream"
}

# The installed git hook copies follow the tree (Claude Code hooks run from the
# tree and need nothing). sync-hooks.sh is idempotent and never overwrites a hook
# someone modified; its non-zero exits are reported, never fatal.
_sync_git_hooks() {
    local s="$GENESIS_ROOT/scripts/hooks/sync-hooks.sh" rc=0
    # On `live` the engine restores and syncs them after its own move.
    [ -z "$_ON_LIVE" ] || return 0
    if [ ! -f "$s" ]; then
        echo "  NOTE: $s is missing; the git hook copies were not synced."
        return 0
    fi
    bash "$s" --quiet {_UPDATE_LOCK_FD}>&- || rc=$?
    case "$rc" in
        0) echo "  Git hook copies in sync." ;;
        2) echo "  NOTE: sync-hooks.sh left a user-modified git hook alone (exit 2)." ;;
        *) echo "  NOTE: sync-hooks.sh could not sync the git hooks (exit $rc); they are as they were." ;;
    esac
}

# A pull that moved HEAD queues a code-intel reindex. The post-commit hook queues
# one only for commits made in this checkout, so without this the indexes stay at
# the last such commit across every code-only deploy. The idle-gated runner
# consumes the request; nothing indexes here. Called beside each hook sync, so a
# deploy never lengthens the outage for it. Foreground, without the lock, never fatal.
_queue_code_intel_index() {
    [ -n "${_PULL_FROM:-}" ] && [ "$_PULL_FROM" != "$SHA" ] || return 0
    [ -f "$GENESIS_ROOT/scripts/lib/index_marker.py" ] || return 0
    if python3 -I -S "$GENESIS_ROOT/scripts/lib/index_marker.py" write --repo "$GENESIS_ROOT" \
            --tools both --mode fast >/dev/null 2>&1 {_UPDATE_LOCK_FD}>&-; then
        echo "  Code-intel reindex queued for the idle-gated runner."
    else
        echo "  NOTE: the code-intel reindex request was not queued; the indexes keep their last state."
    fi
}

# ── Rebuild (on `live`) ───────────────────────────────────────────────
# pull and deploy on `live`: the engine's rebuild (deploy_candidates.py rebuild:
# fetch origin/main, readiness, retire merged candidates, re-merge the rest at
# their pinned commits, one move, the git hook sync; it never restarts). Run
# directly, as update.sh runs it, not through scripts/deploy_candidates, whose
# own update.lock would wait on this run's: the lock goes over by fd, and the
# deploy marker the entry would take is already this run's. No
# DEPLOY_CANDIDATES_OWN_STATE_PID: this run keeps no update_state row, so the
# engine writes its move's own row (what the boot repair reads after a crash)
# and removes it when done, as for a rebuild run by hand. --expect-branch and
# --expect-head name what this run checked: elsewhere, the engine moves nothing.
# The branch goes over as `live`, not as _branch: the engine builds refs/heads/<it>,
# and _branch keeps the --short spelling (heads/live beside a tag named live)
# that _checkout_unmoved compares; the live predicate already proved the full ref.
#
# deploy stops the server first, exactly as on main (_stop_for_deploy: the
# Guardian pause, the session scan last, the stop), so no request runs against
# a mix of old and new modules; readiness then judges the checkout the next start
# runs (the engine's server-down case, as under update.sh). There is no
# no-restart shortcut on `live`: what the rebuild changes is known only after
# it, and no read-only engine command names the tip it would build. pull keeps
# the server running; readiness judges the commit it booted from.
#
# The excused edits (AGENTS.md, config/procedure_triggers.yaml) are backed up
# and reset whenever they are edited, since the rebuild's range is not known
# before it runs. The install-local ones are never reset: a rebuild that would
# overwrite one is refused by the engine (git cannot switch over it), and the
# refusal names update.sh. Sets _PULL_FROM, _CHECKED, _head and _upstream.
_INSTALL_LOCAL=(.claude/settings.local.json .serena/project.yml src/genesis/identity/USER.md)
_rebuild_live() {
    local out rc=0 tip br left f hidden line
    _PULL_FROM="$_CHECKED"
    # An edit hidden by assume-unchanged or skip-worktree is invisible to the
    # reset below (git diff shows nothing) and to the engine's own dirty check:
    # refused by name, as main's pull refuses one in its range, before any stop.
    hidden="$(_genesis_hidden_dirty_lines "$GENESIS_ROOT")" \
        || die "cannot inspect files hidden by assume-unchanged or skip-worktree — nothing changed."
    while IFS= read -r line; do
        case "${line:3}" in
            AGENTS.md|config/procedure_triggers.yaml)
                die "${line:3} has local changes hidden by assume-unchanged or skip-worktree, and a rebuild of live may change it — clear the flag first (git update-index --no-assume-unchanged -- ${line:3}, or --no-skip-worktree), then rerun; nothing changed."
                ;;
        esac
    done <<<"$hidden"
    # The boot repair kit from HEAD before readiness reads it (update.sh's order).
    python3 -I -S "$_SELF_DIR/lib/live_repair_kit.py" install "$GENESIS_ROOT" "$HOME" {_UPDATE_LOCK_FD}>&- \
        || echo "  NOTE: the live-move repair kit was not installed from HEAD; the installed one is kept."
    _backup_resets _needs_reset_live
    if ! genesis_checkout_lock "$GENESIS_ROOT"; then
        die "checkout busy (a Claude launch holds genesis-checkout.lock); nothing changed"
    fi
    _retire_stale_index_lock
    if [ "$MODE" = deploy ]; then
        _stop_for_deploy
    fi
    _backup_late_resets _needs_reset_live
    # Past the backups the tree is being changed: a failure from here alerts.
    _PHASE="resetting"
    _apply_resets rebuild
    [ -z "$_RESET_NOTE" ] \
        || echo "  Once live is rebuilt, the reset files' local edits are NOT put back: restore them from $EPHEMERAL_BACKUP_ROOT by hand if they are still wanted (a refused rebuild puts them back)."
    # The engine takes genesis-checkout.lock itself for its move.
    genesis_checkout_unlock
    echo "  On live: rebuilding it from origin/main and the deploy manifest (never a fast-forward)…"
    _PHASE="rebuilding"
    # stdout is kept to name what the rebuild left out; stderr (its refusals) passes through.
    out="$(DEPLOY_CANDIDATES_LOCK_FD="$_UPDATE_LOCK_FD" DEPLOY_CANDIDATES_EPHEMERAL_RE="$EPHEMERAL_DIRTY_RE" \
        python3 -I -S "$_ENGINE" rebuild --expect-branch live --expect-head "$_CHECKED")" || rc=$?
    [ -z "$out" ] || printf '%s\n' "$out"
    tip="$(git -C "$GENESIS_ROOT" rev-parse HEAD 2>/dev/null || echo unreadable)"
    br="$(git -C "$GENESIS_ROOT" symbolic-ref --short -q HEAD || true)"
    if [ "$rc" -ne 0 ]; then
        # A refusal: the checkout where this run left it, and no move row of the
        # engine's standing (it writes one before its move's first write and
        # removes it once git refused cleanly or the move finished). HEAD alone
        # cannot say a killed switch wrote nothing.
        if [ "$tip" = "$_CHECKED" ] && [ "$br" = "$_branch" ] \
            && [ ! -e "$UPDATE_STATE_FILE" ] && [ ! -L "$UPDATE_STATE_FILE" ]; then
            for f in "${_INSTALL_LOCAL[@]}"; do
                _excused_edit "$f" \
                    && echo "NOTE: $f is edited locally; if the engine named it above, run scripts/update.sh, which carries it across." >&2
            done
            _restore_resets
            # A server this run stopped goes back up on the same tree; only if
            # that fails does the exit still alert.
            if [ -n "$_STOPPED" ]; then
                echo "  Starting genesis-server again on the unchanged tree…"
                systemctl --user start genesis-server {_UPDATE_LOCK_FD}>&- && _STOPPED=""
            fi
            [ -n "$_STOPPED" ] || _PHASE="checks"
            die "the rebuild of live refused (exit $rc; the engine's reason is above) — nothing else was done.${_reset[0]:+ The local edits to the files reset for it were put back where they could be.}${_RESET_NOTE:+ NOT put back (copies under $EPHEMERAL_BACKUP_ROOT):$_RESET_NOTE.}"
        fi
        # The engine's move row names its own pid, already gone. The server's
        # boot repair heals or refuses that row under update.lock; still held by
        # this shell, it would wait out its boot budget and refuse, failing the
        # exit trap's start. So the lock goes first.
        exec {_UPDATE_LOCK_FD}>&-
        _ALERT_DETAIL="The rebuild of live (scripts/deploy_candidates.py rebuild) exited $rc after it began moving the checkout (now ${br:-a detached HEAD} at $tip); update.lock was released before any server start so its boot repair can heal or refuse the move, and scripts/deploy_candidates repair-move puts a half-written tree back."
        die "the rebuild of live failed after it began moving the checkout (exit $rc; now ${br:-a detached HEAD} at $tip). scripts/deploy_candidates repair-move puts a half-written tree back."
    fi
    [ "$br" = "$_branch" ] \
        || { _ALERT_DETAIL="The rebuild of live finished, but the checkout is on ${br:-a detached HEAD} at $tip."; \
             die "the rebuild of live finished, but the checkout is on ${br:-a detached HEAD} at $tip, not $_branch."; }
    # What update.sh requires of a rebuild's tip: origin/main's history with only
    # rebuild merges of candidates on top.
    if ! python3 -I -S "$_ENGINE" live-shaped "$tip" >/dev/null {_UPDATE_LOCK_FD}>&-; then
        _ALERT_DETAIL="The rebuild of live left $tip, which is not a rebuild's tip (deploy_candidates.py live-shaped refused it)."
        die "the rebuild of live left $tip, which is not a rebuild's tip (see above)."
    fi
    _PHASE="rebuilt"
    _CHECKED="$tip"
    _head="$_PULL_FROM"
    _upstream="$tip"
    # The engine's own plan lines, restated: each candidate this tip does not hold.
    left="$(printf '%s\n' "$out" | sed -n \
        -e 's/^  retiring: \(.*\)$/    retiring: \1 (its PR is in origin\/main)/p' \
        -e 's/^  EXCLUDED: /    excluded: /p')"
    if [ -n "$left" ]; then
        echo "  Left out of live by this rebuild:"
        printf '%s\n' "$left"
    else
        echo "  No candidate was retired or left out of live."
    fi
    if [ "$tip" = "$_PULL_FROM" ]; then
        echo "  live is unchanged at $tip."
    else
        echo "  Rebuilt live: $_PULL_FROM..$tip"
        _activation_notes
    fi
    # The venv must match the rebuilt pyproject.toml, which only the rebuild
    # could name. The restart mode would refuse it, so the next step is a reinstall
    # (update.sh --post-merge), or, when the rebuilt requires-python excludes this
    # venv's Python (exit 3), a venv no reinstall gives: said in its own alert,
    # since the generic one would name a restart.
    if ! _deps_ok "the rebuilt live" "scripts/update.sh --post-merge" < "$GENESIS_ROOT/pyproject.toml"; then
        local why
        if [ "$_DEPS_RC" -eq 3 ]; then
            _PENDING_NEXT="a venv on a Python that satisfies the rebuilt pyproject.toml's requires-python (a reinstall into this venv cannot change its Python)"
            why="live was rebuilt to $tip, whose pyproject.toml requires-python excludes this venv's Python; a reinstall cannot fix that: it needs $_PENDING_NEXT."
        else
            _PENDING_NEXT="scripts/update.sh --post-merge (the venv does not match the rebuilt pyproject.toml)"
            why="live was rebuilt to $tip but the venv does not match its pyproject.toml; run scripts/update.sh --post-merge, which reinstalls."
        fi
        if [ "$MODE" = pull ]; then
            echo "  The engine's next step above does not apply: the venv must match the rebuilt pyproject.toml first (the step below)."
            _PULL_VENV_MISMATCH=1
            _ALERTED=1
            queue_alert critical deploy-code-only "code-only pull: live rebuilt, venv does not match ($tip)" \
                "$why genesis-server still runs what it booted from; a restart refuses until then."
            return 0
        fi
        # The server is stopped: it goes through the normal restart and health
        # window (never left down), and the run ends in this alert of its own.
        _VENV_MISMATCH="$why"
        _ALERT_DETAIL="$why"
        echo "  WARNING: $why The stopped server is restarted on the rebuilt tree and health-checked anyway." >&2
        return 0
    fi
    [ "$MODE" = pull ] || echo "  (The engine's next step above is this run's own: this deploy restarts genesis-server now.)"
}

case "$MODE" in
    deploy|pull)
        if [ -n "$_ON_LIVE" ]; then
            _rebuild_live
        else
            _pull "$_branch"
            # deploy syncs after its restart: the server may be stopped now, and the
            # sync runs a script from the merged tree that has no reason to lengthen
            # the outage.
            [ "$MODE" = deploy ] || _sync_git_hooks
        fi
        ;;
    restart)
        # No fetch, so nothing to merge: update.sh --post-merge is what reinstalls.
        _deps_ok "the working tree" "scripts/update.sh --post-merge" < "$GENESIS_ROOT/pyproject.toml" || exit 1
        ;;
esac
# The lock serializes deploys, not a bare git command: if the checkout moved
# after this run checked it (during the merge or a pull's hook sync), what it
# holds is not what was checked. The same check runs again just before a restart.
SHA="$_CHECKED"
_checkout_unmoved || _restart_or_refuse
# The boot repair kit follows HEAD (#3492 D2): installed from HEAD's blobs, under
# update.lock, never fatal. Past the update-state refusal above, so it never
# installs over a state: the installed kit is the version of the code that wrote
# the state (the update's rollback reinstalls the restored code's for that reason).
python3 -I -S "$_SELF_DIR/lib/live_repair_kit.py" install "$GENESIS_ROOT" "$HOME" {_UPDATE_LOCK_FD}>&- \
    || echo "  NOTE: the live-move repair kit was not installed from HEAD; the installed one is kept."

if [ "$MODE" = pull ]; then
    _queue_code_intel_index
    _report_pending "$_PULL_FROM"
    if [ -n "$_ON_LIVE" ]; then
        echo "  Rebuilt — live at $SHA (no restart)."
    else
        echo "  Pulled — tree at $SHA (no restart)."
    fi
    # The tree now holds code this venv cannot run (alerted above): not a success.
    [ -z "$_PULL_VENV_MISMATCH" ] || exit 1
    exit 0
fi

# ── Restart ───────────────────────────────────────────────────────────
# (deploy with something to merge read the baseline before the fast-forward;
# every other path reads it here, server still alive.)
_read_baseline
# A deploy with nothing to deploy: the server is running, its boot commit is
# known, and the files it loads are the same at HEAD and at every commit HEAD
# held since the boot (a merge of docs, or of hooks and scripts the server does
# not keep imported, or no merge at all). A
# restart would only cost an outage and end in-flight dispatched sessions. The
# restart mode is there to force one.
if [ "$MODE" = deploy ] && [ -z "$_STOPPED" ] && [ -n "$SERVING" ] && _runtime_held "$SHA"; then
    echo "  Nothing to deploy: the files the server loads are the ones it booted from ($SERVING), and have been since."
    _sync_git_hooks
    _queue_code_intel_index
    echo "  Tree at $SHA; no restart."
    exit 0
fi
# The reflog and the unit's start time both count whole seconds, and the boot
# commit is only readable when no move of HEAD shares the boot's second. A second
# of wait puts this boot clear of the merge above.
# A server this run has not stopped still runs its sessions; deploy's stop above
# already asked.
sleep 1
[ -n "$_PAUSED_THIS_RUN" ] || _guardian_pause
_ready_to_restart || _restart_or_refuse
# Last before the restart (see _stop_for_deploy). A server this run already
# stopped ended its sessions then; there is nothing left to scan.
[ -n "$_STOPPED" ] || _refuse_if_sessions
_PHASE="restarting"
echo "  Restarting genesis-server at $SHA…"
# A restart stops the old process before it starts the new one, and the start
# can fail after the stop: armed, the exit trap starts the server again, so a
# failed restart never leaves it down unannounced.
_STOPPED=1
systemctl --user restart genesis-server {_UPDATE_LOCK_FD}>&-
_STOPPED=""
_PHASE="restarted"
[ "$MODE" = deploy ] && _sync_git_hooks
[ "$MODE" = deploy ] && _queue_code_intel_index

# Is the RESTARTED unit the one serving? A 200 from the port alone cannot say: a
# server started outside systemd (update.sh's nohup fallback) can keep answering
# while the new unit exits on the process lock it holds. And the bootstrap
# manifest cannot say either: it is written BEFORE the web server binds, and Flask
# runs in a daemon thread, so a failed bind leaves the process up with its
# manifest while something else answers. So the proof is the socket itself: the
# unit is active in a NEW activation with a nonzero MainPID, and every socket
# listening on the health port is one of that pid's own descriptors
# (scripts/lib/port_owned_by.py, which reads /proc and answers no whenever it
# cannot tell; its code was read at startup). The activation, not the pid, is
# what shows the restart happened: the kernel can give the new process the old
# pid, but systemd never reuses an invocation id. Only when the old invocation
# was unreadable does a changed pid stand in for it. Prints the pid.
_HEALTH_PORT=5000
_restarted_unit_serving() {
    local state pid inv
    state="$(systemctl --user is-active genesis-server 2>/dev/null || true)"
    [ "$state" = active ] || return 1
    pid="$(systemctl --user show genesis-server -p MainPID --value 2>/dev/null || true)"
    [ -n "$pid" ] && [ "$pid" != 0 ] || return 1
    if [ -n "${_SERVER_INV_BEFORE:-}" ]; then
        inv="$(systemctl --user show genesis-server -p InvocationID --value 2>/dev/null || true)"
        [ -n "$inv" ] && [ "$inv" != "$_SERVER_INV_BEFORE" ] || return 1
    else
        [ "$pid" != "$_SERVER_PID_BEFORE" ] || return 1
    fi
    python3 -I -S -c "$_PORT_PROBE_PY" "$_HEALTH_PORT" "$pid" 2>/dev/null || return 1
    printf '%s\n' "$pid"
}

# Health window: the SAME value update.sh computes from the same inputs (pinned by
# a parity test). It is bounded by the Guardian's cover, derived from the lib's
# constants so the two cannot drift apart.
HEALTH_GUARDIAN_COVER=$(( GUARDIAN_PAUSE_RENEW_MAX * (GUARDIAN_PAUSE_TTL / 2) + GUARDIAN_PAUSE_TTL ))
HEALTH_WINDOW_MAX=$(( HEALTH_GUARDIAN_COVER / 2 ))
HEALTH_WINDOW_SECS="${GENESIS_DEPLOY_HEALTH_WINDOW_SECS:-900}"
case "$HEALTH_WINDOW_SECS" in
    ''|*[!0-9]*) HEALTH_WINDOW_SECS=900 ;;
esac
HEALTH_WINDOW_SECS="${HEALTH_WINDOW_SECS#"${HEALTH_WINDOW_SECS%%[!0]*}"}"
[ -z "$HEALTH_WINDOW_SECS" ] && HEALTH_WINDOW_SECS=0
[ "${#HEALTH_WINDOW_SECS}" -gt 6 ] && HEALTH_WINDOW_SECS="$HEALTH_WINDOW_MAX"
HEALTH_WINDOW_SECS=$((10#$HEALTH_WINDOW_SECS))
[ "$HEALTH_WINDOW_SECS" -lt 180 ] && HEALTH_WINDOW_SECS=180
[ "$HEALTH_WINDOW_SECS" -gt "$HEALTH_WINDOW_MAX" ] && HEALTH_WINDOW_SECS="$HEALTH_WINDOW_MAX"

# Monotonic clock (a stepped wall clock would stretch or cut the wait), with the
# clock DOMAIN chosen once: re-deciding per read would compare an epoch against
# an uptime deadline after one failed read and end the wait at once. A failed
# read in the chosen domain returns 0, which holds the wait; the attempt cap is
# the clock-independent backstop. The poll interval is a test seam; 15s is policy.
_poll="${GENESIS_DEPLOY_HEALTH_POLL:-15}"
if _positive_int "$_poll"; then _poll=$((10#$_poll)); else _poll=15; fi
if read -r _ < /proc/uptime 2>/dev/null; then _clock=uptime; else _clock=wall; fi
_now() {
    local up
    if [ "$_clock" = wall ]; then date +%s
    elif read -r up _ < /proc/uptime 2>/dev/null && [ -n "${up%%.*}" ]; then printf '%s' "${up%%.*}"
    else printf '0'
    fi
}
_start="$(_now)"
if [ "$_start" -eq 0 ]; then _clock=wall; _start="$(_now)"; fi

# A server still advancing its startup (the integrity check reads the whole
# database, minutes on a cold disk) is slow, not failed (#5988). The record is
# trusted only when the unit's current invocation and main process wrote it,
# while systemd has not restarted the unit, and while it was refreshed within the
# module's freshness bound. Prints "<phase> <steps>".
_startup_progress() {
    local props restarts inv pid
    [ -n "$_STARTUP_PROGRESS_PY" ] || return 1
    # One read, so the three describe one moment of the unit.
    props="$(systemctl --user show genesis-server -p NRestarts -p InvocationID -p MainPID 2>/dev/null || true)"
    restarts="$(printf '%s\n' "$props" | sed -n 's/^NRestarts=//p')"
    inv="$(printf '%s\n' "$props" | sed -n 's/^InvocationID=//p')"
    pid="$(printf '%s\n' "$props" | sed -n 's/^MainPID=//p')"
    [ "$restarts" = 0 ] || return 1
    [ -n "$inv" ] && [ -n "$pid" ] || return 1
    python3 -I -S -c "$_STARTUP_PROGRESS_PY" read "$inv" "$pid" 2>/dev/null
}
# On live progress the attempt is not counted, and the deadline moves to a full
# window from now, never past _start + HEALTH_WINDOW_MAX (the Guardian's cover).
# Progressing ticks have their own bound, which does not trust the clock: a
# clock that stopped advancing would otherwise hold the wait as long as the
# record stays fresh. Counted attempts plus these ticks stay inside
# HEALTH_WINDOW_MAX, since on a stopped clock every poll is one or the other.
_last_progress=""
_progress_ticks=0
_progress_max_ticks=$(( (HEALTH_WINDOW_MAX - HEALTH_WINDOW_SECS) / _poll + 2 ))
_progress_extends_deadline() {
    local progress now waited
    [ "$_progress_ticks" -lt "$_progress_max_ticks" ] || return 1
    progress="$(_startup_progress)" || return 1
    _progress_ticks=$(( _progress_ticks + 1 ))
    now="$(_now)"
    [ $(( now + HEALTH_WINDOW_SECS )) -gt "$_deadline" ] && _deadline=$(( now + HEALTH_WINDOW_SECS ))
    [ "$_deadline" -gt $(( _start + HEALTH_WINDOW_MAX )) ] && _deadline=$(( _start + HEALTH_WINDOW_MAX ))
    _last_progress="${progress% *}"
    waited=$(( now - _start )); [ "$waited" -ge 0 ] || waited=0
    echo "  still starting (${progress% *}, ${progress##* } steps), waited ${waited}s…"
    _attempt=$(( _attempt - 1 ))
    return 0
}
# What the failure says about an extended wait, so it never reads as a plain
# window: how long, how many extensions, the cap, and the last phase seen.
_progress_note() {
    local waited
    [ -n "$_last_progress" ] || return 0
    waited=$(( $(_now) - _start )); [ "$waited" -ge 0 ] || waited=0
    printf " (waited %ss, extended %s times on startup progress up to the %ss cap; last reported startup phase: '%s')" \
        "$waited" "$_progress_ticks" "$HEALTH_WINDOW_MAX" "$_last_progress"
}
_deadline=$(( _start + HEALTH_WINDOW_SECS ))
_max_attempts=$(( HEALTH_WINDOW_SECS / _poll + 2 ))
_healthy=false
_answered_by_other=false
_SERVER_PID=""
_attempt=0
while [ "$_attempt" -lt "$_max_attempts" ] && [ "$(_now)" -lt "$_deadline" ]; do
    _attempt=$((_attempt + 1))
    sleep "$_poll"
    _seen="not answering yet"
    # The answer and the identity must be about ONE process: read the unit's pid
    # before the request and require the same pid after it (a restart in between
    # would otherwise let one process's answer vouch for its replacement). -q
    # (first, as curl requires) skips any .curlrc, and --noproxy '*' any proxy
    # the environment sets, so the request goes straight to the local port.
    _pid_asked="$(systemctl --user show genesis-server -p MainPID --value 2>/dev/null || true)"
    if curl -q --noproxy '*' -sf --max-time 20 "$HEALTH_URL" >/dev/null 2>&1; then
        if _SERVER_PID="$(_restarted_unit_serving)" && [ "$_SERVER_PID" = "$_pid_asked" ]; then
            _healthy=true
            break
        fi
        # Something answers, but it is not (yet) the restarted unit: still
        # bootstrapping, or an old server outside systemd holding the port.
        _answered_by_other=true
        _seen="the port answers, but not from the restarted unit"
    fi
    # An empty state (systemd/D-Bus busy) is unreadable, not dead: keep waiting.
    _state="$(systemctl --user is-active genesis-server 2>/dev/null || true)"
    case "$_state" in
        active|activating|reloading|'')
            _progress_extends_deadline \
                || echo "  Attempt $_attempt: $_seen (unit: ${_state:-unreadable})…" ;;
        *) echo "  Attempt $_attempt: unit is '$_state' — it will not come up on its own."; break ;;
    esac
done

if [ "$_healthy" = true ]; then
    # Which subsystems regressed across the restart? The same check update.sh
    # runs, against the baseline read before the restart. ADVISORY, as there:
    # an otherwise-good deploy is not failed over one non-critical subsystem, but
    # the regression is surfaced rather than swallowed.
    _degraded="$(SERVER_PID="$_SERVER_PID" SERVER_PID_BEFORE="$_SERVER_PID_BEFORE" \
        MANIFEST_BEFORE="$_MANIFEST_BEFORE" python3 -I -S -c "$_MANIFEST_DELTA_PY" 2>/dev/null)" \
        || _degraded="check:manifest-interpreter-failed"
    if [ -n "$_degraded" ]; then
        echo "  NOTE: subsystems not ok after the restart: $_degraded"
    fi
    # Page only for something actionable. A lone `check:no-baseline` means only
    # that there was no pre-restart manifest to compare with (a first deploy, or
    # a restart of a stopped unit) — reported above, not alerted.
    if [ -n "$_degraded" ] && [ "$_degraded" != "check:no-baseline" ]; then
        queue_alert warning deploy-code-only \
            "code-only deploy at $SHA: subsystems not ok" \
            "genesis-server is serving $SHA, but these subsystems regressed or could not be checked across the restart: $_degraded. Check: journalctl --user -u genesis-server -n 100"
    fi
    _read_serving
    if [ "$SERVING" != "$SHA" ]; then
        echo "  NOTE: the reflog does not confirm the restarted server booted from $SHA (${SERVING:-unknown: $SERVING_WHY})."
    fi
    echo "  Healthy — deployed $SHA (genesis-server pid $_SERVER_PID)"
    # The shared MCP services load the same src/: restart each one installed and
    # enabled (none by default), still under the lock. One that does not come back
    # leaves every attached session without those tools, so it pages, like a
    # server that fails its health check, and the tree is not reverted.
    _PHASE="shared-mcp"
    if ! _mcp_out="$(genesis_restart_shared_mcp_units "$GENESIS_ROOT")"; then
        printf '%s\n' "$_mcp_out"
        _ALERTED=1
        queue_alert critical deploy-code-only \
            "code-only deploy at $SHA: a shared MCP service did not come back" \
            "genesis-server is healthy at $SHA, but restarting the shared MCP services failed: $(printf '%s' "$_mcp_out" | paste -sd ' ' -) Sessions attached to them have no tools from those servers, or old code, until it is fixed.${_VENV_MISMATCH:+ $_VENV_MISMATCH}${_UNVERIFIED:+ The server was also restarted on a tree this run did not check ($_CHECKED was checked): $_UNVERIFIED. Converge: find what changed the checkout, then scripts/deploy_code_only.sh restart.}"
        die "a shared MCP service did not come back after the restart — alert queued."
    fi
    [ -z "$_mcp_out" ] || printf '%s\n' "$_mcp_out"
    if [ -n "$_VENV_MISMATCH" ]; then
        _ALERTED=1
        queue_alert critical deploy-code-only \
            "code-only deploy: live rebuilt, venv does not match ($SHA)" \
            "$_VENV_MISMATCH genesis-server, stopped for this deploy, was restarted on the rebuilt tree and answered its health check, but its venv does not match that tree's pyproject.toml, so code that needs the new dependencies will fail.${_UNVERIFIED:+ It was also not the tree this run checked: $_UNVERIFIED.}"
        die "$_VENV_MISMATCH — restarted and healthy, alert queued."
    fi
    if [ -n "$_UNVERIFIED" ]; then
        _ALERTED=1
        queue_alert critical deploy-code-only \
            "code-only deploy restarted on a tree it did not check ($SHA)" \
            "The code-only deploy had stopped genesis-server when a late check found: $_UNVERIFIED. Refusing would have left the server down, so it was restarted on the tree as it stands ($SHA) and is healthy, but that tree is not the commit this run checked ($_CHECKED). Converge: find what changed the checkout, then scripts/deploy_code_only.sh restart."
        die "restarted on a tree this run did not check ($SHA): $_UNVERIFIED — alert queued."
    fi
    exit 0
fi
_ALERTED=1
[ -z "$_UNVERIFIED" ] || _UNVERIFIED=" It was also not the tree this run checked: $_UNVERIFIED."
if [ "$_answered_by_other" = true ]; then
    _why="the health endpoint answered, but not from the restarted genesis-server unit (a server running outside systemd may hold the port)"
else
    _why="genesis-server did not pass its health check"
fi
_why="$_why$(_progress_note)"
queue_alert critical deploy-code-only \
    "code-only deploy unhealthy at $SHA" \
    "After a code-only deploy to $SHA, $_why.$_UNVERIFIED${_VENV_MISMATCH:+ $_VENV_MISMATCH} The tree was NOT reverted (by design). Check: journalctl --user -u genesis-server -n 50"
die "after the restart, $_why — tree left at $SHA, alert queued."
