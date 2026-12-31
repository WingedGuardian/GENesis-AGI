#!/bin/bash
# deploy_detached.sh — launch a deploy as a transient systemd unit, detached
# from the calling session, and confirm it started.
#
# Usage: scripts/deploy_detached.sh update [--post-merge] [--take-template <unit|/etc path|etc:*>]... [--take-templates]
#        scripts/deploy_detached.sh code-only [deploy|restart] [--wait N] [--allow-killing <items|all>]
#
# update.sh outlives any Bash tool call (MEASURED 2026-09-16: 1022s against a
# 600s ceiling), and a session's background job dies with the session, so a
# deploy has to run as its own unit. This is the recipe the deploy advisory
# (scripts/hooks/deploy_timeout_advisory.py) and deploy_code_only.sh's header
# describe, in one place, so no caller has to retype it.
#
# The payload is a CLOSED list: these two scripts, their documented flags, and
# values checked against a pattern. Nothing reaches a shell: the unit runs the
# script itself, as its main process, with each value as its own argv element.
# (systemd expands `$` in a unit's arguments, MEASURED on systemd 255, so a
# `bash -c` wrapper would not run what it was given; and no pattern below
# admits `$` or `%`.)
#
# Before launching it refuses (exit 1) a linked worktree, a user manager
# without linger (the unit would die at logout), an update without
# noninteractive sudo in the unit's own context (bootstrap calls sudo), a
# supervised update session (GENESIS_UPDATE_TIER=1) taking a template
# (update.sh refuses that itself, but the variable does not reach the unit), a
# log path systemd would rewrite, and a caller that is itself a session
# genesis-server launched asking for an update or --allow-killing: the restart
# would end the caller, and a detached run cannot mark it as its own
# (deploy_code_only.sh's header). A running genesis-deploy-* unit is only
# reported: update.sh's own `flock -n` and deploy_code_only.sh's queueing lock
# are the real exclusion, and other launchers use other unit names.
#
# Only variables SET in the caller are forwarded: `--setenv=NAME` with NAME
# unset gives the unit NAME="" (MEASURED on systemd 255), not an unset NAME.
# GENESIS_DEPLOY_UNGREEN is among them: update.sh's and deploy_code_only.sh's
# one-run choice to install main's head without its CI check must reach the run
# it is meant for.
#
# The unit's output goes to ~/tmp/deploy-<mode>-<stamp>.log, and ExecStopPost
# appends one line when the unit finishes, fails or is stopped (not when the
# user manager or the host itself goes down):
#   [deploy-detached] unit=<unit> result=<SERVICE_RESULT> code=<EXIT_CODE> status=<EXIT_STATUS>
# (the unit name makes the line this launch's own: deploy output that happens to
# start with the tag is never read as it).
# After the launch the script reads that line first, then `is-active`: a
# trailer means the deploy already finished (its status becomes this script's
# exit code); no trailer and not active means the launch failed.
#
# Exit codes: 0 launched and running, or finished cleanly during the check ·
# 1 refused or the launch failed, so nothing ran · 2 usage · 3 the deploy ran
# and finished non-zero during the check (its own status is printed as
# `deploy-status=N`; the deploy's codes are not passed through because its 1
# and 2 would read as this script's).
#
# Not forwarded (as with the hand recipes): GENESIS_UPDATE_REMOTE,
# GENESIS_DEPLOY_HEALTH_WINDOW_SECS, GENESIS_UPDATE_SNAPSHOT_TIMEOUT_S, TMPDIR,
# and any other tuning variable; the unit gets the user manager's environment.
#
# Test seams: GENESIS_DEPLOY_DETACHED_SETTLE (seconds to watch for a fast
# finish), GENESIS_DEPLOY_PROC_ROOT (the /proc server_sessions.py reads, the
# same seam deploy_code_only.sh honours). The server-session refusal is a guard
# against mistakes, not a security boundary: a caller can point that seam at
# nothing and the check warns and continues, and running update.sh directly
# has no such refusal at all.

set -euo pipefail

# A stripped environment (HOME unset) would stop this script at its first $HOME.
if [ -z "${HOME:-}" ]; then
    HOME="$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6)" || HOME=""
    [ -n "$HOME" ] || { echo "deploy_detached: HOME is unset and could not be resolved from passwd." >&2; exit 1; }
    export HOME
fi

die() { echo "deploy_detached: $*" >&2; exit 1; }
usage() {
    echo "deploy_detached: $*" >&2
    sed -n '5,6p' "${BASH_SOURCE[0]}" | sed -E 's/^# (Usage: |       )?/  /' >&2
    exit 2
}

SCRIPT_DIR="$(unset CDPATH; cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname -- "$SCRIPT_DIR")"
# Read now: a merge may replace the file while this script runs.
_SERVER_SESSIONS_PY="$(cat "$SCRIPT_DIR/lib/server_sessions.py")"
# shellcheck source=lib/deploy_checkout.sh
. "$SCRIPT_DIR/lib/deploy_checkout.sh"
# A caller's git environment would make git answer about another repository.
unset GIT_DIR GIT_COMMON_DIR GIT_WORK_TREE GIT_INDEX_FILE

# --- the closed payload -----------------------------------------------------

[ $# -ge 1 ] || usage "name a mode: update or code-only"
MODE="$1"
shift
ARGS=()
case "$MODE" in
    update)
        SCRIPT="$ROOT/scripts/update.sh"
        post_merge=0
        takes=0
        while [ $# -gt 0 ]; do
            case "$1" in
                --post-merge)
                    [ "$post_merge" = 0 ] || usage "--post-merge given twice"
                    post_merge=1; ARGS+=("$1"); shift ;;
                --take-templates)
                    takes=1; ARGS+=("$1"); shift ;;
                --take-template)
                    [ $# -ge 2 ] || usage "--take-template needs a unit name, an /etc path or etc:*"
                    v="$2"
                    # A unit name, an /etc path with no `..` component, or etc:*.
                    if [[ ! "$v" =~ ^[A-Za-z0-9][A-Za-z0-9@._:-]*$ ]] \
                        && [[ ! "$v" =~ ^/etc(/[A-Za-z0-9@._-]+)+$ || "$v" =~ (^|/)\.\.(/|$) ]] \
                        && [ "$v" != "etc:*" ]; then
                        usage "--take-template value is not a unit name, an /etc path or etc:* (got: $v)"
                    fi
                    takes=1; ARGS+=("$1" "$v"); shift 2 ;;
                *) usage "update takes --post-merge, --take-template <x> and --take-templates (got: $1)" ;;
            esac
        done
        if [ "$takes" = 1 ] && [ "${GENESIS_UPDATE_TIER:-}" = "1" ]; then
            die "a supervised update session (GENESIS_UPDATE_TIER=1) may not take a template; the user decides whether a hand-edited unit is replaced. Nothing launched."
        fi
        ;;
    code-only)
        SCRIPT="$ROOT/scripts/deploy_code_only.sh"
        sub=""
        while [ $# -gt 0 ]; do
            case "$1" in
                deploy|restart)
                    [ -z "$sub" ] || usage "one of deploy or restart, not both"
                    sub="$1"; shift ;;
                pull|status)
                    usage "'$1' is short and restarts nothing: run scripts/deploy_code_only.sh $1 directly" ;;
                --wait)
                    if [ $# -lt 2 ] || [[ ! "$2" =~ ^[0-9]+$ ]]; then usage "--wait takes a number of seconds"; fi
                    ARGS+=("$1" "$2"); shift 2 ;;
                --allow-killing)
                    # The shape deploy_code_only.sh accepts (lib/server_session_refusal.sh).
                    item='([0-9]+@[0-9]+|[A-Za-z0-9][A-Za-z0-9_.:-]{0,63})'
                    if [ $# -lt 2 ] || [[ "$2" != all && ! "$2" =~ ^${item}(,${item})*$ ]]; then
                        usage "--allow-killing takes the items a refusal names (<pid>@<start> or an id), comma-separated, or all"
                    fi
                    ARGS+=("$1" "$2"); shift 2 ;;
                *) usage "code-only takes deploy|restart, --wait N and --allow-killing <items> (got: $1)" ;;
            esac
        done
        ARGS=("${sub:-deploy}" ${ARGS[@]+"${ARGS[@]}"})
        ;;
    *) usage "unknown mode '$MODE': update or code-only" ;;
esac

# --- preflight ---------------------------------------------------------------

# The unit runs in the checkout this script lives in; a linked worktree is a
# branch, not the install. The same predicate the deploy scripts use.
genesis_checkout_git_dirs "$ROOT"
genesis_is_primary_checkout "$ROOT" "$_git_dir" "$_common_dir" || die "$ROOT is a linked worktree; run the main checkout's copy of this script. Nothing launched."

# A session often has no XDG_RUNTIME_DIR, and without it systemctl --user and
# systemd-run --user cannot reach the user manager at all.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"

# A caller that genesis-server launched would be ended by the restart. Blocks
# only on a positive match: if the processes cannot be listed, it says so and
# goes on.
if [ "$MODE" = update ] || [[ " ${ARGS[*]} " == *" --allow-killing "* ]]; then
    main=""
    if ! main="$(systemctl --user show genesis-server -p MainPID --value 2>/dev/null)"; then
        echo "deploy_detached: WARNING: could not read genesis-server's MainPID, so whether it launched this session is unknown; continuing." >&2
        main=0
    fi
    if [[ "${main:-0}" =~ ^[1-9][0-9]*$ ]]; then
        rc=0
        found="$(python3 -I -S -c "$_SERVER_SESSIONS_PY" "$main" "${GENESIS_DEPLOY_PROC_ROOT:-/proc}" "$$")" || rc=$?
        if [ "$rc" -ne 0 ]; then
            echo "deploy_detached: WARNING: could not list processes, so whether genesis-server launched this session is unknown; continuing." >&2
        elif printf '%s\n' "$found" | awk -F'\t' '$4 == "self" { hit = 1 } END { exit !hit }'; then
            die "this session is one genesis-server launched, and this deploy would end it (update.sh always restarts the server; --allow-killing overrides the refusal that protects it). Hand the deploy off to a foreground session. Nothing launched."
        fi
    fi
fi

# The unit does not receive GENESIS_UPDATE_TIER, so update.sh's own refusal of
# the CI lever in a supervised session would not see one: refuse it here.
if [ "${GENESIS_DEPLOY_UNGREEN:-}" = 1 ] && [ "${GENESIS_UPDATE_TIER:-}" = "1" ]; then
    die "a supervised update session (GENESIS_UPDATE_TIER=1) may not set GENESIS_DEPLOY_UNGREEN; installing a commit whose CI has not passed is the user's decision. Nothing launched."
fi

# Only variables SET in the caller are forwarded (header).
setenv=()
for name in PATH SSH_AUTH_SOCK GENESIS_SYNC_PRIVATE_PATTERNS GENESIS_HOME GENESIS_DEPLOY_UNGREEN; do
    [ -z "${!name+x}" ] || setenv+=("--setenv=$name")
done

linger="$(loginctl show-user "$(id -u)" -p Linger 2>/dev/null || true)"
[ "$linger" = "Linger=yes" ] \
    || die "linger is not enabled (got '${linger:-nothing}'), so the unit would die when your last login session ends. Run 'loginctl enable-linger $(id -u)' (needs sudo) first. Nothing launched."

if [ "$MODE" = update ]; then
    # bootstrap.sh calls sudo; check it in the same no-TTY unit context the deploy gets.
    systemd-run --user --wait --pipe --quiet --collect ${setenv[@]+"${setenv[@]}"} -- sudo -n true >/dev/null 2>&1 \
        || die "sudo is not noninteractive in a user unit, and update.sh runs bootstrap, which calls sudo. Run the update in a terminal instead. Nothing launched."
fi

active="$(systemctl --user list-units 'genesis-deploy-*' --state=active --no-legend --plain 2>/dev/null || true)"
if [ -n "$active" ]; then
    echo "deploy_detached: note: a deploy unit is already running; the new one will wait on its lock or refuse:" >&2
    printf '  %s\n' "$active" >&2
fi

[ -x "$SCRIPT" ] || die "$SCRIPT is missing or not executable. Nothing launched."

# --- launch ---------------------------------------------------------------------

stamp="$(date +%Y%m%d-%H%M%S)-$$"
UNIT="genesis-deploy-$MODE-$(date +%s%N)"
mkdir -p "$HOME/tmp"
LOG="$HOME/tmp/deploy-$MODE-$stamp.log"
# systemd expands `$` in a unit's command lines, and the log path is also
# spliced into the ExecStopPost shell line, so both paths must be plain.
[[ "$LOG" =~ ^[A-Za-z0-9/._-]+$ ]] \
    || die "the log path '$LOG' has characters systemd or the shell would rewrite; nothing launched."
[[ "$SCRIPT" =~ ^[A-Za-z0-9/._-]+$ ]] \
    || die "the checkout path '$ROOT' has characters systemd would rewrite in the unit's command; nothing launched."

systemd-run --user --collect --quiet --unit "$UNIT" \
    --working-directory="$ROOT" \
    ${setenv[@]+"${setenv[@]}"} \
    -p "StandardOutput=append:$LOG" -p "StandardError=append:$LOG" \
    -p "ExecStopPost=/bin/sh -c 'echo \"[deploy-detached] unit=$UNIT result=\$SERVICE_RESULT code=\$EXIT_CODE status=\$EXIT_STATUS\" >> $LOG'" \
    -- "$SCRIPT" ${ARGS[@]+"${ARGS[@]}"} \
    || die "systemd-run could not start $UNIT. Nothing is running."

# --- verify ----------------------------------------------------------------------

# Watch briefly for a deploy that ends at once (a refusal, a held lock, a bad
# flag): those exit within a second or two, and naming them here saves the
# caller a poll. A deploy still running after this is the normal case.
settle="${GENESIS_DEPLOY_DETACHED_SETTLE:-3}"
trailer=""
deadline=$((SECONDS + settle))
while :; do
    trailer="$(grep -aF "[deploy-detached] unit=$UNIT " "$LOG" 2>/dev/null | tail -n 1 || true)"
    if [ -n "$trailer" ] || [ "$SECONDS" -ge "$deadline" ]; then break; fi
    sleep 0.5
done

state=""
if [ -z "$trailer" ]; then
    state="$(systemctl --user is-active "$UNIT" 2>/dev/null || true)"
    if [ "$state" != active ]; then
        # Ending right now (deactivating while ExecStopPost runs, or ended just
        # after the last read): wait briefly for the exit line before calling
        # it a failed launch, so a deploy that ran is never reported as not started.
        for _ in 1 2 3 4 5 6; do
            trailer="$(grep -aF "[deploy-detached] unit=$UNIT " "$LOG" 2>/dev/null | tail -n 1 || true)"
            [ -z "$trailer" ] || break
            sleep 0.5
        done
    fi
fi

if [ -n "$trailer" ]; then
    echo "$UNIT finished already: $trailer"
    echo "log: $LOG"
    tail -n 20 "$LOG" | grep -avF "[deploy-detached] unit=$UNIT " || true
    status="${trailer##*status=}"
    echo "deploy-status=$status"
    [ "$status" = 0 ] && exit 0
    exit 3
fi

# Starting, reloading or ending is a unit that ran: never "did not start",
# which tells the caller nothing ran and a retry is safe.
case "$state" in active|activating|deactivating|reloading) ;; *) false ;; esac || die "$UNIT did not start (is-active: ${state:-nothing}) and left no exit line; see $LOG and 'journalctl --user -u $UNIT'."

cat <<EOF
$UNIT is running (is-active: $state).
log:  $LOG
poll: systemctl --user is-active $UNIT
      tail -n 40 $LOG
When it ends, the log's last line reads '[deploy-detached] unit=$UNIT result=... status=N'.
If that line is missing (the user manager or the host went down): journalctl --user -u $UNIT -o cat | tail
EOF
