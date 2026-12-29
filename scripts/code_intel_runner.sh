#!/usr/bin/env bash
# code_intel_runner.sh — idle-gated consumer of code-intel index requests.
#
# A plain tick reconciles existing work. Use --refresh-cbm /absolute/main
# to request a single supervised refresh. This runner is the only thing
# that consumes a marker and invokes the locked+capped entrypoint — and only
# when the box is idle, so a reindex can never storm the container the way the
# per-commit fire-and-forget spawns did (host load 136, 70 D-state procs).
#
# The supervised schema cutover must publish readiness before consumption.
# Old GitNexus requests stay pending for supervised rollback.

set -u

refresh_repo=""
if (( $# )); then
    if (( $# != 2 )) || [[ $1 != --refresh-cbm || $2 != /* ]] ||
        ! /usr/bin/python3 -I -S -c 'import os, sys
p = sys.argv[1]
sys.exit(not (os.path.isdir(p) and os.path.realpath(p, strict=True) == p))' "$2"; then
        echo "usage: $0 [--refresh-cbm ABSOLUTE_CONFIGURED_MAIN]" >&2
        exit 64
    fi
    refresh_repo="$2"
fi

# A rollback tick and a one-shot refresh never authorize one another.
_selected() {
    if [[ -n "$refresh_repo" ]]; then
        [[ "$1" == cbm && "$2" == "$refresh_repo" ]]
    else
        [[ "$1" == gitnexus && "${GENESIS_GITNEXUS_INDEXING:-}" == 1 ]]
    fi
}

# Resolve HOME when unset: stripped-env/systemd/sandbox invocations can leave
# HOME unset, which under `set -u` aborts at the first ${HOME} use. Fall back
# to the passwd entry for the current uid (same source Path.home() uses); fail
# closed if unresolvable. See CC memory sandbox_shell_no_home.
if [ -z "${HOME:-}" ]; then
    HOME="$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6)" || HOME=""
    [ -n "$HOME" ] || { echo "ERROR: HOME is unset and could not be resolved from passwd." >&2; exit 1; }
    export HOME
fi

if declare -F _ci_source >/dev/null; then
    SCRIPT_DIR="${_CI_ORIGIN%/*}"
else
    SCRIPT_DIR="$(unset CDPATH; cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
fi
# Captured provenance check; native dispatch uses the original owner below.
ENTRYPOINT="${CODE_INTEL_ENTRYPOINT:-$SCRIPT_DIR/lib/code_intel_index.sh}"
MARKER_PY="$SCRIPT_DIR/lib/index_marker.py"
# shellcheck source=lib/proc_pressure.sh
if declare -F _ci_source >/dev/null; then _ci_source proc_pressure.sh || exit 76
else . "$SCRIPT_DIR/lib/proc_pressure.sh"; fi

GENESIS_HOME="${GENESIS_HOME:-$HOME/.genesis}"
LOCK_DIR="$GENESIS_HOME/locks"
LOG_FILE="$GENESIS_HOME/code-intelligence-runner.log"
# Health alerts go to this install's durable alert queue (drained to the owner).
export GENESIS_ALERT_QUEUE_ROOT="${GENESIS_ALERT_QUEUE_ROOT:-$GENESIS_HOME/alerts/queue}"
# shellcheck source=lib/alert_queue.sh
if declare -F _ci_source >/dev/null; then _ci_source alert_queue.sh || exit 76
else . "$SCRIPT_DIR/lib/alert_queue.sh"; fi
# A request whose attempts have kept ending pending for this long alerts, counted
# from its first still-unresolved attempt (owner ruling 2026-12-11; the alert
# queue's 24 h dedup repeats it daily while it lasts).
DEFERRAL_ALERT_S=7200

# Idle-gate thresholds (env-overridable for tests / tuning).
IDLE_LOAD="${CODE_INTEL_RUNNER_IDLE_LOAD:-2}"
IDLE_IOWAIT="${CODE_INTEL_RUNNER_IDLE_IOWAIT:-10}"
IDLE_CLAUDE_CPU="${CODE_INTEL_RUNNER_IDLE_CLAUDE_CPU:-50}"
# After this long a marker is "starved"; relax the gate to a least-bad window.
RELAX_AFTER_S="${CODE_INTEL_RUNNER_RELAX_AFTER_S:-86400}"
RELAX_LOAD="${CODE_INTEL_RUNNER_RELAX_LOAD:-6}"
RELAX_IOWAIT="${CODE_INTEL_RUNNER_RELAX_IOWAIT:-20}"

_log() {
    mkdir -p "$GENESIS_HOME" 2>/dev/null || true
    printf '%s [code-intel-runner] %s\n' \
        "$(date -Iseconds 2>/dev/null || date)" "$*" >> "$LOG_FILE" 2>&1
}

_marker() {
    if declare -F _ci_queue >/dev/null; then _ci_queue "$@"
    else python3 "$MARKER_PY" "$@"; fi
}

# Checked machine transport. _WIRE is replaced only after the child has exited;
# the list snapshot is separately retained before claim/escalation reuse it.
_WIRE=()

_queue_capture() {
    : > "$QUEUE_OUTPUT" || return 76
    _marker "$@" > "$QUEUE_OUTPUT" 2>> "$LOG_FILE"
}

_read_wire() {
    _WIRE=()
    local field=""
    while IFS= read -r -d '' field; do
        _WIRE+=("$field")
        field=""
    done < "$QUEUE_OUTPUT" || return 1
    [[ -z "$field" ]]
}

_wire_hash() { [[ "$1" =~ ^[0123456789abcdef]{16}$ ]]; }
_wire_provider() { [[ "$1" == cbm || "$1" == gitnexus ]]; }
_wire_mode() { [[ "$1" == fast || "$1" == moderate || "$1" == full ]]; }

_wire_number() {
    local raw="$1" parsed=""
    [[ "$raw" =~ ^(0|[123456789][0123456789]*)$ && ${#raw} -le 19 ]] || return 1
    printf -v parsed '%d' "$raw" 2>/dev/null || return 1
    [[ "$parsed" == "$raw" ]]
}

_pending_wire() {
    local i="$1"
    [[ "${_WIRE[i]}" == 1 && "${_WIRE[i+1]}" == pending ]] || return 1
    _wire_hash "${_WIRE[i+2]}" && [[ -n "${_WIRE[i+3]}" ]] &&
        _wire_provider "${_WIRE[i+4]}" && _wire_number "${_WIRE[i+5]}"
}

# Check at each queue boundary; the sentinel can change while a tick runs.
# Unresolvable configuration defers CBM, as the entrypoint does.
_cbm_disabled() {
    if declare -F _ci_available >/dev/null; then
        ! _ci_available "$HOME/.genesis/config/codebase-managed.json" "$1" \
            "${CODE_INTEL_INDEX_PERSISTENCE:-true}" >/dev/null 2>> "$LOG_FILE"
        return $?
    fi
    ! /usr/bin/python3 -I "$SCRIPT_DIR/codebase_managed.py" \
        --config "$HOME/.genesis/config/codebase-managed.json" available --repo "$1" \
        --persistence "${CODE_INTEL_INDEX_PERSISTENCE:-true}" \
        >/dev/null 2>> "$LOG_FILE"
}

# Returns 0 (idle enough to run) or 1. Relaxed gate once a marker is starved.
_idle_ok() {
    local age_s="$1" sample claude_cpu phase=idle
    local load_max="$IDLE_LOAD" iowait_max="$IDLE_IOWAIT"
    if [ -z "$refresh_repo" ] && [ "$age_s" -ge "$RELAX_AFTER_S" ]; then
        phase=starved
        load_max="$RELAX_LOAD"
        iowait_max="$RELAX_IOWAIT"
    fi
    if ! sample="$(pressure_sample "$(pressure_source)" "$phase" "$load_max" "$iowait_max")"; then
        _log "not idle ($sample, gate=$phase) — deferring"
        return 1
    fi
    [ "$phase" != starved ] || return 0
    claude_cpu="$(pressure_max_claude_cpu)"
    if pressure_gt "$claude_cpu" "$IDLE_CLAUDE_CPU"; then
        _log "CC session busy (max claude cpu=${claude_cpu}%) — deferring"
        return 1
    fi
    return 0
}

# Runner self-lock: one tick at a time (own lock, NOT the entrypoint's).
# Never switch lock paths or proceed unlocked: orphan recovery and single-flight
# execution are only safe when every runner holds this SAME lock.
if ! mkdir -p "$LOCK_DIR" 2>/dev/null; then
    _log "cannot create runner lock directory — deferring"
    exit 75
fi
RUNNER_LOCK="$LOCK_DIR/code-intel-runner.lock"
if ! command -v flock >/dev/null 2>&1 || ! { exec 8>"$RUNNER_LOCK"; } 2>/dev/null; then
    _log "runner lock unavailable — deferring"
    exit 75
fi
lock_rc=0
flock -n -E 75 8 || lock_rc=$?
if [ "$lock_rc" -eq 75 ]; then
    _log "another runner tick is in progress — exiting"
    [ -z "$refresh_repo" ] || exit 75
    exit 0
elif [ "$lock_rc" -ne 0 ]; then
    _log "runner lock acquisition failed — deferring"
    exit 75
fi

refresh_complete=0
TICK_OUTCOME=unobserved
TICK_PHASE=startup
QUEUE_OUTPUT=""
_finish_tick() {
    local original_rc="$1" observer_rc=0
    trap - EXIT
    if [ -n "$QUEUE_OUTPUT" ]; then rm -f -- "$QUEUE_OUTPUT"; fi
    if [ "$TICK_OUTCOME" != unobserved ]; then
        if declare -F _ci_tick >/dev/null; then
            _ci_tick "$TICK_OUTCOME" "$TICK_PHASE" >> "$LOG_FILE" 2>&1 || observer_rc=$?
        else
            /usr/bin/python3 -I -S "$SCRIPT_DIR/lib/code_intel_source.py" \
                tick-observation runner "$TICK_OUTCOME" "$TICK_PHASE" \
                >> "$LOG_FILE" 2>&1 || observer_rc=$?
        fi
        if [ "$observer_rc" -ne 0 ]; then
            _log "tick health observation incomplete (rc=$observer_rc) — original status retained"
        fi
    fi
    if [[ -n "$refresh_repo" && "$original_rc" == 0 && "$refresh_complete" == 0 ]]; then
        echo "CBM refresh deferred or unverified. Inspect $LOG_FILE and status-recovery." >&2
        exit 75
    fi
    exit "$original_rc"
}
trap '_finish_tick "$?"' EXIT

if declare -F _ci_entry >/dev/null; then
    if [ "$ENTRYPOINT" != "$_CI_EXPECTED_ENTRY" ]; then
        _log "captured runner requires its captured entrypoint — deferring"
        exit 75
    fi
elif [ ! -f "$ENTRYPOINT" ] || [ ! -f "$MARKER_PY" ]; then
    _log "entrypoint or marker helper missing — deferring without reading the queue"
    exit 75
fi

# The strict cutover publishes the complete protocol used for typed dispatch.
# An incomplete or busy queue defers. Any other error (including a crashed
# helper or failed redirection) stops the tick before reconciliation or claims.
protocol_rc=0
TICK_OUTCOME=error
TICK_PHASE=readiness
_marker automatic-ready > /dev/null 2>> "$LOG_FILE" || protocol_rc=$?
case "$protocol_rc" in
    0) ;;
    10) TICK_OUTCOME=nonbusy; _log "automatic queue protocol incomplete — deferring"; exit 0 ;;
    75) TICK_OUTCOME=busy; _log "queue busy at readiness — deferring"; exit 0 ;;
    *) _log "automatic queue protocol observation failed — stopping tick"; exit 76 ;;
esac
if ! declare -F _ci_owner >/dev/null; then
    # Older rendered units enter this shell directly. Before any queue action,
    # restart through the same captured source role as the current unit. The
    # raw waiter must release its lock so the captured child can acquire it;
    # another tick may win that race and the child then defers normally.
    _log "entering captured runner before typed queue dispatch"
    TICK_OUTCOME=unobserved
    exec 8>&-
    # The captured invocation owns the refresh result and its exit trap.
    trap - EXIT
    capture_rc=0
    /usr/bin/python3 -I -S "$SCRIPT_DIR/lib/code_intel_source.py" shell runner runner "$@" || capture_rc=$?
    case "$capture_rc" in 0|75|76) exit "$capture_rc" ;;
        *) _log "captured runner startup failed — stopping tick"; exit 76 ;;
    esac
fi

# One owned, private, ephemeral transport path. It is never recovery evidence.
if ! QUEUE_OUTPUT="$(umask 077; mktemp -- "$GENESIS_HOME/.code-intel-output.XXXXXXXX.tmp")"; then
    _log "cannot create queue transport — stopping tick"
    exit 76
fi
TICK_OUTCOME=error
TICK_PHASE=inflight

# Preserve legacy settlement, then reconcile typed claims from durable facts.
reconcile_rc=0
_marker reconcile-inflight >> "$LOG_FILE" 2>&1 || reconcile_rc=$?
case "$reconcile_rc" in 0) ;;
    75) TICK_OUTCOME=busy; _log "queue busy at inflight reconciliation — deferring"; exit 0 ;;
    *) _log "inflight reconciliation failed — stopping tick without claiming new work"; exit 76 ;;
esac
reconcile_rc=0
TICK_PHASE=native
_marker reconcile-native >> "$LOG_FILE" 2>&1 || reconcile_rc=$?
case "$reconcile_rc" in 0) ;;
    75) TICK_OUTCOME=busy; _log "queue busy at native reconciliation — deferring"; exit 0 ;;
    *) _log "native reconciliation failed — stopping tick without claiming new work"; exit 76 ;;
esac

reconcile_rc=0
TICK_PHASE=owner-loss
_marker reconcile-orphans >> "$LOG_FILE" 2>&1 || reconcile_rc=$?
case "$reconcile_rc" in
    0) ;;
    75) TICK_OUTCOME=busy; _log "queue busy at owner-loss reconciliation — deferring"; exit 0 ;;
    *) _log "owner-loss reconciliation failed — stopping tick without claiming new work"; exit 76 ;;
esac

TICK_PHASE=pending-list
if [ -n "$refresh_repo" ]; then
    if _cbm_disabled "$refresh_repo" || ! _idle_ok 0; then
        TICK_OUTCOME=nonbusy
        exit 0
    fi
    _marker write --repo "$refresh_repo" --tools cbm --mode fast >> "$LOG_FILE" 2>&1 || exit 76
fi

list_rc=0
_queue_capture list-legs --nul || list_rc=$?
if [ "$list_rc" -eq 75 ]; then
    _log "queue busy at pending-list — deferring"
    TICK_OUTCOME=busy
    exit 0
fi
if [ "$list_rc" -ne 0 ] || ! _read_wire; then
    _log "pending-list observation failed (rc=$list_rc) — stopping tick"
    exit 76
fi
if (( ${#_WIRE[@]} % 6 != 0 )); then
    _log "invalid pending-list framing — stopping tick"
    exit 76
fi
# Validate EVERY row before the first claim; a valid prefix cannot authorize
# partial processing of a list whose later record is malformed.
for ((i=0; i<${#_WIRE[@]}; i+=6)); do
    if ! _pending_wire "$i"; then
        _log "invalid pending-list record — stopping tick"
        exit 76
    fi
done
_MARKERS=("${_WIRE[@]}")

for ((i=0; i<${#_MARKERS[@]}; i+=6)); do
    hash="${_MARKERS[i+2]}"
    listed_repo="${_MARKERS[i+3]}"
    provider="${_MARKERS[i+4]}"
    age="${_MARKERS[i+5]}"
    # Retain legacy legs without charging attempts or skipping recovery above.
    _selected "$provider" "$listed_repo" || continue
    if [ "$provider" = cbm ] && _cbm_disabled "$listed_repo"; then
        _log "CBM unavailable — leaving request pending (reason above): $listed_repo"
        continue
    fi
    _idle_ok "$age" || continue

    claim_rc=0
    TICK_PHASE=claim
    _queue_capture claim-native --hash "$hash" --provider "$provider" --nul || claim_rc=$?
    case "$claim_rc" in 0|1) ;;
        75) TICK_OUTCOME=busy; _log "queue busy at claim — deferring"; exit 0 ;;
        *) _log "claim failed (rc=$claim_rc) — stopping tick"; exit 76 ;;
    esac
    if ! _read_wire; then
        _log "invalid claim framing — stopping tick"
        exit 76
    fi
    if [ "$claim_rc" -eq 1 ]; then
        if [ "${#_WIRE[@]}" -eq 4 ] &&
            [[ "${_WIRE[0]}" == 1 && "${_WIRE[1]}" == unclaimed &&
               "${_WIRE[2]}" == "$hash" && "${_WIRE[3]}" == "$provider" ]]; then
            _log "native request not claimable (held, in flight, or no longer pending): $listed_repo (tools=$provider) - see status-recovery"
            held_rc=0
            _queue_capture provider-held --hash "$hash" --provider "$provider" --nul || held_rc=$?
            if [ "$held_rc" -ne 0 ] || ! _read_wire || [ "${#_WIRE[@]}" -ne 5 ] ||
                    ! [[ "${_WIRE[0]}" == 1 && "${_WIRE[1]}" == provider-held &&
                         "${_WIRE[2]}" == "$hash" && "${_WIRE[3]}" == "$provider" &&
                         ( "${_WIRE[4]}" == 0 || "${_WIRE[4]}" == 1 ) ]]; then
                _log "hold state unavailable: $listed_repo (tools=$provider)"
            elif [ "${_WIRE[4]}" = 1 ]; then
                printf -v held_repo_arg '%q' "$listed_repo"
                if ! queue_alert_try warning code_intel "Code-intel provider held" \
                        "$provider indexing of $listed_repo is stopped by a recorded safety hold and stays off until supervised recovery. Run status-recovery --repo $held_repo_arg --provider $provider (it also shows a retry grant already open), then request-retry, claim-selected and accept-retry. If request-retry refuses with \"unbound possible writer prevents retry\", supervised retry cannot clear this hold: an indexer event was retained without its registration and needs investigation first." \
                        "code-intel-held:$hash:$provider"; then
                    _log "hold alert could not be queued: $listed_repo (tools=$provider)"
                fi
            fi
            continue
        fi
        _log "claim predicate lacks a matching acknowledgement — stopping tick"
        exit 76
    fi
    if [ "${#_WIRE[@]}" -ne 7 ]; then
        _log "invalid claim arity — stopping tick"
        exit 76
    fi
    if ! [[ "${_WIRE[0]}" == 1 && "${_WIRE[1]}" == claim &&
            "${_WIRE[2]}" == "$hash" && "${_WIRE[4]}" == "$provider" &&
            "${_WIRE[3]}" == "$listed_repo" && -n "${_WIRE[6]}" ]] || ! _wire_mode "${_WIRE[5]}"; then
        _log "invalid claimed ownership snapshot — stopping tick"
        exit 76
    fi
    repo="${_WIRE[3]}"
    mode="${_WIRE[5]}"
    context="${_WIRE[6]}"
    if [ "$provider" = cbm ] && _cbm_disabled "$repo"; then
        reconcile_rc=0
        TICK_PHASE=disabled-claim
        _marker reconcile-native >> "$LOG_FILE" 2>&1 || reconcile_rc=$?
        case "$reconcile_rc" in 0) ;;
            75) TICK_OUTCOME=busy; _log "queue busy reconciling disabled claim — deferring"; exit 0 ;;
            *) _log "disabled claim reconciliation failed — stopping tick"; exit 76 ;;
        esac
        _log "CBM unavailable after claim — restored request (reason above): $repo"
        continue
    fi

    run_mode="$mode"
    if [ "$provider" = cbm ] && [ "$mode" != full ]; then
        escalation_rc=0
        TICK_PHASE=escalation
        _queue_capture should-escalate --hash "$hash" --nul || escalation_rc=$?
        escalation_ok=0
        if [ "$escalation_rc" -eq 0 ] && _read_wire && [ "${#_WIRE[@]}" -eq 4 ]; then
            if [[ "${_WIRE[0]}" == 1 && "${_WIRE[1]}" == escalation &&
                  "${_WIRE[2]}" == "$hash" && ( "${_WIRE[3]}" == 0 || "${_WIRE[3]}" == 1 ) ]]; then
                escalation_ok=1
                if [ "${_WIRE[3]}" = 1 ]; then run_mode=full; fi
            fi
        fi
        if [ "$escalation_rc" -eq 75 ]; then
            reconcile_rc=0
            _marker reconcile-native >> "$LOG_FILE" 2>&1 || reconcile_rc=$?
            case "$reconcile_rc" in 0|75) ;;
                *) _log "unstarted claim reconciliation failed — stopping tick"; exit 76 ;;
            esac
            _log "queue busy at full-escalation check — retained claim, deferring"
            TICK_OUTCOME=busy
            exit 0
        fi
        if [ "$escalation_ok" -ne 1 ]; then
            _log "full-escalation observation failed — restoring claim and stopping tick"
            _marker reconcile-native >> "$LOG_FILE" 2>&1 || true
            exit 76
        fi
    fi

    _log "indexing $repo (tools=$provider mode=$run_mode)"
    TICK_PHASE=owner
    : > "$QUEUE_OUTPUT" || exit 76
    owner_rc=0
    _ci_owner "$context" "$run_mode" "$HOME/.genesis/config/codebase-managed.json" \
            > "$QUEUE_OUTPUT" 2>> "$LOG_FILE" || owner_rc=$?
    if [ "$owner_rc" = 75 ] && [ ! -s "$QUEUE_OUTPUT" ]; then
        TICK_OUTCOME=busy
        _log "contention at owner or settlement — preserving durable state, deferring"
        exit 0
    fi
    if [ "$owner_rc" != 0 ]; then
        _log "owner result unavailable — preserving durable outcome and stopping tick"
        exit 76
    fi
    if ! _read_wire || [ "${#_WIRE[@]}" -ne 6 ]; then
        _log "invalid native-outcome framing — stopping tick"
        exit 76
    fi
    if ! [[ "${_WIRE[0]}" == 1 && "${_WIRE[1]}" == native-outcome &&
            "${_WIRE[2]}" == "$hash" && "${_WIRE[3]}" == "$provider" &&
            "${_WIRE[4]}" == "$context" &&
            ( "${_WIRE[5]}" == consumed || "${_WIRE[5]}" == pending || "${_WIRE[5]}" == failed ) ]]; then
        _log "native outcome differs from this claim — stopping tick"
        exit 76
    fi
    _log "native request ${_WIRE[5]}: $repo (tools=$provider mode=$run_mode)"
    if [[ -n "$refresh_repo" && "${_WIRE[5]}" == consumed ]]; then
        # Consumption alone can coexist with an independent provider or cleanup hold.
        _queue_capture status-recovery --repo "$repo" --provider cbm || exit 76
        /usr/bin/python3 -I -S -c 'import json, sys
s = json.load(sys.stdin)
sys.exit(not (s.get("state") == "observed" and all(s.get(k) is False for k in
    ("recorded_provider_hold", "recorded_physical_or_control_hold", "evidence_pending"))))' \
            < "$QUEUE_OUTPUT" || exit 76
        refresh_complete=1
        echo "CBM refresh completed ($run_mode requested). Verify graph freshness before use."
    fi
    if [ "${_WIRE[5]}" = pending ]; then
        deferred_rc=0
        _queue_capture deferral-age --hash "$hash" --provider "$provider" --nul || deferred_rc=$?
        if [ "$deferred_rc" -ne 0 ] || ! _read_wire || [ "${#_WIRE[@]}" -ne 5 ] ||
                ! [[ "${_WIRE[0]}" == 1 && "${_WIRE[1]}" == deferral-age &&
                     "${_WIRE[2]}" == "$hash" && "${_WIRE[3]}" == "$provider" ]] ||
                ! _wire_number "${_WIRE[4]}"; then
            _log "deferral age unavailable: $repo (tools=$provider)"
        elif [ "${_WIRE[4]}" -ge "$DEFERRAL_ALERT_S" ]; then
            deferred_h=$(( ${_WIRE[4]} / 3600 ))
            if ! queue_alert_try warning code_intel "Code-intel indexing deferred" \
                    "Indexing attempts for $repo ($provider) have kept ending pending for $deferred_h h. The reason is in $LOG_FILE (for example a capacity refusal)." \
                    "code-intel-deferred:$hash:$provider"; then
                _log "deferral alert could not be queued: $repo (tools=$provider)"
            fi
        fi
    fi
    [ -z "$refresh_repo" ] || break
done

TICK_OUTCOME=nonbusy
TICK_PHASE=complete
exit 0
