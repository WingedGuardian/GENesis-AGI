#!/usr/bin/env bash
# cc-slot.sh — Persistent tmux slot for Claude Code sessions.
#
# THE one interactive launcher: every door (SSH slot hostnames, manual SSH,
# the dashboard web terminal via the bashrc claude() wrapper) converges here,
# on the same attach-or-create tmux sessions. Idempotent by construction — a
# door walked twice attaches the SAME claude instead of spawning a second one.
#
# Usage: cc-slot.sh <hostname>               SSH RemoteCommand; parses a
#                                            hostname like "genesis-3-4" to
#                                            slot 4 -> session "cc-4"
#        cc-slot.sh manual [claude-args...]  manual/dashboard door: prints the
#                                            slot map, takes the LOWEST free
#                                            slot, forwards extra args to
#                                            claude inside the session
#        cc-slot.sh launch --issue N --key K --session-id UUID [--resume]
#                          [--slot N] --prompt-file F
#                                            builder launch (spec E, E3): takes
#                                            slot N (or the LOWEST free one),
#                                            starts it DETACHED, never prompts,
#                                            never attaches. Prints `launched
#                                            cc-N N` on stdout once claude is
#                                            still running a few seconds after
#                                            the create. Exit 0 launched, 64 bad
#                                            arguments, 75 refused for now (slot
#                                            taken or over capacity: retry later);
#                                            any other non-zero exit is a failure.
#                                            The builder runs in the same
#                                            permission mode as the interactive
#                                            slots (GENESIS_CC_PERMISSION_MODE)
#                                            and on the `opus` alias (the latest
#                                            Opus, never a pinned version).

set -euo pipefail

_session_exists() {
    # Silent existence test. `has-session` answers "absent" by ERRORING, and a
    # tmux error is recorded in the SERVER's message log -- MEASURED on tmux
    # 3.4: +1 `can't find session` entry per absent probe, readable with
    # `show-messages`. All three probes asked on paths where absent is the
    # ANSWER rather than a fault (the free-slot search exits by failing; the two
    # pre-create checks are absent on every first connection to a slot), so
    # three entries accumulated on every ordinary login.
    #
    # CORRECTING WHAT THIS COMMENT USED TO SAY, because it is load-bearing and
    # it was wrong: it claimed the error is "painted on every attached client's
    # status line", and that the `2>/dev/null` on the old call sites therefore
    # did nothing. MEASURED and REFUTED 2026-09-25 -- with a client attached
    # through a pty, three absent probes added three log entries and ZERO bytes
    # to that client's stream, while a `display-message` control on the same
    # client painted at row 24 in black-on-yellow, 1/1. For an ssh
    # RemoteCommand door the issuing client has no session, so tmux routes the
    # error to that client's own stderr -- where `2>/dev/null` did suppress it.
    # The same claim is in the lobby door's fix (#2298) and is equally wrong
    # there; it is corrected in this change's changelog too.
    #
    # So the win here is smaller than first written, and still worth having: no
    # per-login server-log noise, and no erroring probe on a path where absent
    # is the expected answer -- an error whose destination depends on the
    # invocation shape (from inside a pane the same command writes to the pane).
    #
    # `-f` filters server-side and MEASURED never errors: a missing name exits 0
    # with no output, a present one exits 0 with the name, and neither adds a
    # message. So the answer is the OUTPUT, not the status -- do not "simplify"
    # this to `if tmux list-sessions -f ...`, which is true either way.
    #
    # The `#{==:...}` comparison is exact, which is load-bearing and is what the
    # old `-t "="` guards were for: a bare `-t` is prefix-matched by tmux, so
    # cc-1 would falsely read as existing whenever only cc-10 did.
    #
    # Deliberately NOT lobby-door.sh's `list-sessions | grep -xF` spelling,
    # though the two are equivalent in verdict. This one stays NAME-ADDRESSED:
    # the name is in argv, where the door's own test harness can see which
    # session is being asked about. A bare listing piped into grep moves that
    # question inside this script, and the harness's TOCTOU simulation -- a slot
    # that must read absent to the selection loop and present to the rebuild
    # guard, reproducing a concurrent launch -- cannot express itself against a
    # name-blind probe. It also has no pipe, so `pipefail` and the SIGPIPE
    # hazard that shaped the lobby door's version do not arise here at all.
    # Unifying the two spellings is worth doing, but not inside a bugfix that
    # touches a login path: tracked in #2305.
    #
    # `$1` is interpolated into a tmux FORMAT string, so a name carrying `}` or
    # `,` would change the filter's meaning rather than be compared. Safe here
    # because every caller passes `cc-<digits>`: SESSION_PREFIX is the literal
    # `cc`, and SLOT is either a counter or is rejected unless it matches
    # ^[1-9][0-9]*$. That is a property of the CALLERS, not of this helper --
    # a future caller passing a user-supplied name needs to re-check it.
    # An EMPTY successful query means absent. A FAILED query does not, and
    # collapsing the two is how a correctness bug hides behind a cosmetic one.
    # `list-sessions -f` and `#{==:a,b}` are both documented on tmux 3.4 (this
    # box), but `has-session` predates them, so on an older tmux the filtered
    # query errors while the server is perfectly healthy. Swallowing that would
    # answer "absent" for EVERY name: manual mode would hand out an occupied
    # slot, and a reattach would be pushed through the capacity gate it exists
    # to bypass -- which can DENY the login, or reclaim another session, instead
    # of attaching to the slot that is sitting right there.
    #
    # So fall back to the exact legacy probe, which every tmux has. It is the
    # thing this helper replaced, and that is fine here: it runs only when the
    # filtered query has already failed, where answering CORRECTLY matters more
    # than the log entry it costs. When there is no server at all, has-session
    # fails too and "absent" is then the right answer, not a swallowed error.
    local _found
    if _found=$(tmux list-sessions -F '#{session_name}' \
                    -f "#{==:#{session_name},$1}" 2>/dev/null); then
        [[ -n "$_found" ]]
    else
        tmux has-session -t "=$1" 2>/dev/null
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

# SSH RemoteCommand doesn't source .bashrc (interactive guard) — set PATH explicitly
export PATH="$HOME/.n/bin:$HOME/.bun/bin:$HOME/.npm-global/bin:$HOME/.local/bin:$PATH"

# SSH from Windows sends no locale, so tmux marks the client non-UTF-8 and
# renders every non-ASCII glyph as "_". Force a UTF-8 locale for the client.
export LANG="${LANG:-C.UTF-8}"

# Resolve the checkout from this script's real location. SSH, a shell alias,
# and the bootstrap-generated wrapper may each enter through a different path;
# following links before taking the parent keeps all of them on the same repo.
_CC_SLOT_SCRIPT="${BASH_SOURCE[0]}"
while [ -L "$_CC_SLOT_SCRIPT" ]; do
    _CC_SLOT_DIR="$(unset CDPATH; cd -P "$(dirname "$_CC_SLOT_SCRIPT")" && pwd)"
    _CC_SLOT_TARGET="$(readlink "$_CC_SLOT_SCRIPT")"
    case "$_CC_SLOT_TARGET" in
        /*) _CC_SLOT_SCRIPT="$_CC_SLOT_TARGET" ;;
        *)  _CC_SLOT_SCRIPT="$_CC_SLOT_DIR/$_CC_SLOT_TARGET" ;;
    esac
done
_CC_SLOT_DIR="$(unset CDPATH; cd -P "$(dirname "$_CC_SLOT_SCRIPT")" && pwd)"
GENESIS_ROOT="$(cd "$_CC_SLOT_DIR/.." 2>/dev/null && pwd)"
# Optional: without it the door still opens, with the system's weaker kill.
if [ -r "$_CC_SLOT_DIR/lib/gnu_timeout.sh" ]; then
    # shellcheck source=scripts/lib/gnu_timeout.sh
    . "$_CC_SLOT_DIR/lib/gnu_timeout.sh"
fi
unset _CC_SLOT_SCRIPT _CC_SLOT_DIR _CC_SLOT_TARGET
SESSION_PREFIX="cc"

# --- Parse slot number from hostname (or allocate one in manual mode) ---
if [[ $# -lt 1 ]]; then
    echo "Usage: cc-slot.sh <hostname>            (e.g., genesis-3-4)" >&2
    echo "       cc-slot.sh manual [claude-args]  (lowest free slot)" >&2
    echo "       cc-slot.sh launch --issue N --key K --session-id UUID [--resume] [--slot N] --prompt-file F" >&2
    exit 1
fi

MODE_ARG="$1"
shift

# Extra claude args exist only in manual mode (SSH RemoteCommand passes %n only).
CLAUDE_EXTRA_ARGS=("$@")

# Non-zero exit for "refused by capacity" — 1 on the interactive doors, 75
# (EX_TEMPFAIL) in launch mode so the launcher re-queues without a strike.
_CC_REFUSE_RC=1

# --- LAUNCH mode: a builder started by code, with nobody at the terminal ------
# Parsed here, before anything else reads CLAUDE_EXTRA_ARGS, so no caller can
# smuggle claude arguments through it: launch mode builds claude's argv itself.
# Every value is validated against a closed grammar because each one ends up in
# the pane's command string.
if [[ "$MODE_ARG" == "launch" ]]; then
    _CC_REFUSE_RC=75
    _L_ISSUE="" _L_KEY="" _L_SID="" _L_RESUME=0 _L_PROMPT_FILE="" _L_SLOT=""
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --issue)       _L_ISSUE="${2-}"; shift 2 || { echo "cc-slot launch: --issue needs a value" >&2; exit 64; } ;;
            --key)         _L_KEY="${2-}"; shift 2 || { echo "cc-slot launch: --key needs a value" >&2; exit 64; } ;;
            --session-id)  _L_SID="${2-}"; shift 2 || { echo "cc-slot launch: --session-id needs a value" >&2; exit 64; } ;;
            --prompt-file) _L_PROMPT_FILE="${2-}"; shift 2 || { echo "cc-slot launch: --prompt-file needs a value" >&2; exit 64; } ;;
            --slot)        _L_SLOT="${2-}"; shift 2 || { echo "cc-slot launch: --slot needs a value" >&2; exit 64; } ;;
            --resume)      _L_RESUME=1; shift ;;
            *) echo "cc-slot launch: unknown argument '$1'" >&2; exit 64 ;;
        esac
    done
    [[ "$_L_ISSUE" =~ ^[1-9][0-9]{0,6}$ ]] || { echo "cc-slot launch: --issue must be a positive integer" >&2; exit 64; }
    [[ "$_L_KEY" =~ ^[A-Za-z0-9_.:@-]{1,200}$ ]] || { echo "cc-slot launch: --key must match [A-Za-z0-9_.:@-]{1,200}" >&2; exit 64; }
    [[ "$_L_SID" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] \
        || { echo "cc-slot launch: --session-id must be a lowercase UUID" >&2; exit 64; }
    if [[ -n "$_L_SLOT" && ! "$_L_SLOT" =~ ^[1-9][0-9]{0,3}$ ]]; then
        echo "cc-slot launch: --slot must be a positive integer" >&2; exit 64
    fi
    if [[ -z "$_L_PROMPT_FILE" || ! -f "$_L_PROMPT_FILE" || ! -r "$_L_PROMPT_FILE" ]]; then
        echo "cc-slot launch: --prompt-file must name a readable file" >&2; exit 64
    fi
    # An early, coarse bound. The real limit is on tmux's whole client command
    # (MEASURED on tmux 3.4: 16300 bytes accepted, 16340 refused), checked once
    # the command is built, below.
    _L_PROMPT_BYTES=$(wc -c < "$_L_PROMPT_FILE")
    if [[ "$_L_PROMPT_BYTES" -gt 16384 ]]; then
        echo "cc-slot launch: the prompt file holds ${_L_PROMPT_BYTES} bytes; at most 16384" >&2; exit 64
    fi
    _L_PROMPT="$(cat "$_L_PROMPT_FILE")"
    if [[ ! "$_L_PROMPT" =~ [^[:space:]] ]]; then
        echo "cc-slot launch: the prompt file is empty" >&2; exit 64
    fi
    # claude would read a leading `-` as a flag. The template starts with prose,
    # so refuse rather than guess.
    if [[ "$_L_PROMPT" == -* ]]; then
        echo "cc-slot launch: the prompt must not start with '-'" >&2; exit 64
    fi
    CLAUDE_EXTRA_ARGS=()
    # Nobody is at this terminal, whoever invoked the script: an SSH variable
    # would make the capacity gate treat the launch as an operator login and
    # offer an INTERACTIVE reclaim. Without them it answers ALLOW or DENY only
    # (genesis.cc.session_cap.decide), and DENY exits 75 below.
    unset SSH_CONNECTION SSH_CLIENT SSH_TTY
    unset _L_PROMPT_BYTES
fi

# --- EPHEMERAL subcommands never get a slot ----------------------------------
# An ephemeral `claude <subcommand>` prints something and exits. A slot is wrong
# for it on three counts — it consumes a capacity slot the operator wanted for a
# session, it leaves a tmux session behind after the command exited, and the
# pane's scrollback is captured to disk when it does. `setup-token` prints a
# long-lived CREDENTIAL, so that last one is why this exists rather than being
# filed as tidiness.
#
# DEFENCE IN DEPTH, not the control. cc_exit_capture.sh already scrubs the pane
# tail through secret_scrub and WITHHOLDS it when the scrubber cannot run
# (MEASURED against four synthetic token shapes: all redacted, ordinary text
# unchanged). This keeps the credential out of the captured region entirely
# rather than relying on redaction to take it out afterwards.
#
# THE SPLIT IS BY LIFETIME, NOT BY "is it a subcommand". Being listed under
# `Commands:` in --help does not make something short-lived, and four of them
# are exactly what the slot exists for — losing them to a dropped SSH is the
# failure this launcher prevents:
#   gateway      "Run the enterprise auth/telemetry gateway"  — a daemon
#   agents       the interactive agent view; its own --help says --json is the
#                variant that "does not require a TTY", so the default does
#   attach       opens a background session in this terminal
#   ultrareview  a cloud multi-agent review over the current branch — minutes
# Those KEEP the slot. _CC_KEEPS_A_SLOT records that as a decision rather than
# an omission, so the drift test can demand every new subcommand be classified
# into one list or the other instead of defaulting into the bypass.
#
# Matched against $1 ONLY. Deciding it from anywhere else means modelling which
# global options consume a value, and this repo has paid for hand-rolled argv
# parsing before. Stated honestly, because the miss is wider than one example:
# MEASURED on 2.1.246, a global option BEFORE the subcommand still routes to it
# in 3 of 5 spellings tried (`--ax-screen-reader`, `--model opus`, `--settings {}`
# route; `--debug` and `--add-dir /tmp` swallow it). So `claude --model opus
# setup-token` is NOT recognised here and still takes a slot. That is an accepted
# limit rather than a hole: the capture is scrubbed either way, and the failure
# direction is the safe one — a missed bypass costs a slot, while a FALSE bypass
# would drop an interactive session on SSH disconnect.
_CC_EPHEMERAL=(auth auto-mode doctor import install kill logs mcp plugin plugins project purge respawn rm setup-token stop update upgrade)
_CC_KEEPS_A_SLOT=(agents attach gateway ultrareview)

# Resolve a USABLE temp directory into an exported TMPDIR, or leave both names
# genuinely unset. Returns 0 when a candidate was accepted, 1 when none was.
#
# ONE temp-dir policy, called from both the subcommand bypass below and the slot
# launch further down. It used to be two: the bypass tested `-d "$HOME/tmp"` and
# exported it, which accepts a root-owned directory left by an earlier sudo run
# and puts CC temp state somewhere this script never established is private.
#
# CREATING a directory does not make it USABLE: `mkdir -p` returns SUCCESS for
# one that already exists, including one owned by someone else. So each
# candidate must be created AND writable AND privatisable before it is
# accepted. `-w` alone passes on a group/world-writable directory owned by
# another user, where `chmod` then fails — swallowing that would leave session
# temp state readable by others, so a failed chmod REJECTS the candidate.
#
# ACCEPTED RESIDUAL: the tests come before the repair, so a directory we DO own
# whose mode already lacks u+w (reachable only under a pathological umask at
# creation time) is rejected rather than repaired. Deliberate — ordering the
# repair first would make the rejection path unreachable for any directory this
# user owns, which is exactly the path the security case needs to keep.
#
# ~/tmp is a DEGRADED fallback (disk_hygiene.sh prunes it at 7 days), never an
# equal one. Callers decide what to say about that; this function stays silent.
_cc_resolve_tmpdir() {
    local _cand
    for _cand in "$HOME/.genesis/cc-tmp" "$HOME/tmp"; do
        mkdir -p "$_cand" 2>/dev/null || continue
        [ -w "$_cand" ] || continue
        chmod 700 "$_cand" 2>/dev/null || continue
        TMPDIR="$_cand"
        export TMPDIR
        return 0
    done
    # UNSET, never TMPDIR="". Blanking an ALREADY-EXPORTED variable keeps the
    # export attribute, so a child would receive a literal `TMPDIR=`.
    unset TMPDIR CLAUDE_CODE_TMPDIR
    return 1
}
if [ "$MODE_ARG" = "manual" ] && [ "${#CLAUDE_EXTRA_ARGS[@]}" -gt 0 ]; then
    for _sub in "${_CC_EPHEMERAL[@]}"; do
        [ "${CLAUDE_EXTRA_ARGS[0]}" = "$_sub" ] || continue
        command -v claude >/dev/null 2>&1 || {
            echo "cc-slot: claude is not on PATH — cannot run '$_sub'." >&2
            exit 127
        }
        # Match the slot path's cwd (`cd ${GENESIS_ROOT} && claude`, below).
        # mcp scope, project state and doctor's settings read are all keyed on
        # the working directory, so bypassing in the caller's cwd would silently
        # retarget them — an SSH login shell starts in $HOME, not the repo.
        # `|| true` because a missing repo must not turn a working `claude
        # update` into a hard failure; the slot path needs the repo for its exit
        # capture and so has the opposite polarity.
        cd "$GENESIS_ROOT" 2>/dev/null || true
        # The door resolves a persistent TMPDIR further down, which the bypass
        # skips. Without one, `install`/`update` unpack into the ambient temp —
        # typically /tmp, which this install keeps deliberately small. An
        # explicit TMPDIR from the caller is theirs and is left alone; when we
        # resolve one OURSELVES it goes through the same validation the slot
        # path uses. NOT full parity, deliberately, and worth stating rather
        # than blurring: the slot path unsets an inherited TMPDIR and re-resolves
        # unconditionally, so a caller's value never survives it. Here it does,
        # unvalidated — an operator who exported TMPDIR chose it, and this is a
        # one-shot command rather than a long-lived session whose value gets
        # pinned into a tmux server.
        #
        # `|| true` is load-bearing: without it `set -e` aborts before
        # `exec claude` when no candidate is usable.
        if [ -z "${TMPDIR:-}" ] && ! _cc_resolve_tmpdir; then
            # The slot path says this out loud; the bypass used to exec in
            # silence, which made the very case this block exists for —
            # `install`/`update` unpacking into a small ambient temp —
            # the one that fails undiagnosably.
            echo "cc-slot: no usable temp dir (${HOME}/.genesis/cc-tmp or ${HOME}/tmp) —" >&2
            echo "cc-slot: running '$_sub' on the system default temp." >&2
        fi
        exec claude "${CLAUDE_EXTRA_ARGS[@]}"
    done
    unset _sub
fi

# Liveness verdict for the cosmetic slot map: ALIVE | POISONED | UNKNOWN |
# TIMEOUT (empty on any failure). The map is purely informational and runs once
# per listed slot on the interactive login path, so it must never be what makes
# a login feel slow. Two budgets bound it: a short per-probe leash and a
# WHOLE-MAP wall-clock ceiling. Defined here — above the manual-mode map that is
# its only caller — because bash resolves a function only once its definition has
# RUN; GENESIS_ROOT is set above. An unavailable probe prints nothing, and the
# caller treats that as "no verdict".
_MAP_PROBE_BUDGET=3
_MAP_PROBE_GAVE_UP=0
# A WHOLE-MAP wall-clock ceiling, not a per-probe one: N slots that each finish
# just under the per-probe budget would otherwise delay a login by N x budget.
# `SECONDS` is inherited by the `$(...)` subshell the probe runs in, so an
# ABSOLUTE deadline is readable there even though a variable set inside it can
# never travel back out.
_MAP_TOTAL_BUDGET=6
_MAP_DEADLINE=0
_map_verdict() {
    local out="" rc=0
    [ -x "${GENESIS_ROOT}/.venv/bin/python" ] || { printf '%s' ""; return 0; }
    [ "$_MAP_PROBE_GAVE_UP" = "1" ] && { printf '%s' ""; return 0; }
    local _budget="$_MAP_PROBE_BUDGET" _rem
    if [ "$_MAP_DEADLINE" -gt 0 ]; then
        _rem=$(( _MAP_DEADLINE - SECONDS ))
        # The map is COSMETIC; it must never be what makes a login feel slow.
        [ "$_rem" -le 0 ] && { printf '%s' "TIMEOUT"; return 0; }
        [ "$_rem" -lt "$_budget" ] && _budget="$_rem"
    fi
    # `-k`: plain `timeout` sends only TERM, so an interpreter that ignores or
    # delays it blocks past the budget this line exists to enforce. The map is
    # COSMETIC and must never be what makes a login feel slow, so follow with
    # KILL 2s later. Same omission was in the login-path probe below.
    out=$(timeout -k 2 "$_budget" "${GENESIS_ROOT}/.venv/bin/python" \
        -m genesis.cc.slot_liveness "$@" 2>/dev/null | sed -n '1p') || rc=$?
    # 124 is timeout(1)'s "deadline expired".
    [ "$rc" = "124" ] && { printf '%s' "TIMEOUT"; return 0; }
    printf '%s' "$out"
}

if [[ "$MODE_ARG" == "manual" ]]; then
    # Manual/dashboard door. Show what already exists so reattach is the
    # visible easy path, then take the lowest slot with no live session.
    # New-by-default is deliberate: auto-reattach would trap "I want a fresh
    # session" in a loop; reattach stays one printed command away.
    slot_map=$(tmux list-sessions \
        -F '#{session_name}|#{session_attached}|#{t:session_activity}' \
        2>/dev/null | grep "^${SESSION_PREFIX}-" || true)
    if [[ -n "$slot_map" ]]; then
        echo "Existing slots (reattach: tmux attach -t <name>):" >&2
        # Arm the whole-map deadline HERE, immediately before the only loop that
        # probes: every probe below shares it, so the map costs at most
        # _MAP_TOTAL_BUDGET no matter how many slots exist.
        _MAP_DEADLINE=$(( SECONDS + _MAP_TOTAL_BUDGET ))
        while IFS='|' read -r name attached activity; do
            state="detached"
            [[ "$attached" -ge 1 ]] && state="attached"
            # Say when a slot is alive but running NO claude, AND name an action
            # that actually rebuilds it. Since the hostname door gained the
            # consented kill-and-recreate below, re-entering THROUGH THE DOOR is
            # that action: it detects the bare slot, discloses what it found,
            # and rebuilds the pane with the slot's full environment on a yes.
            # (This advice was deliberately DIFFERENT while the door could not
            # heal — pointing at a door that silently re-attaches to the bare
            # shell would loop the operator to the same prompt, which is the
            # defect the whole slot-door effort exists to close.) One probe per
            # listed slot; anything other than an explicit POISONED prints
            # nothing, so an unavailable probe never renders as a verdict.
            note=""
            # `|| true` is load-bearing: under `set -euo pipefail` a
            # `var=$(tmux ... | tr ...)` whose FIRST component fails takes the
            # whole door down with no message (pipefail promotes it past `tr`,
            # `set -e` exits). A listed session going away before it is inspected
            # is ordinary — the tmux server shuts down the moment the last slot's
            # claude exits, and `list-panes` on a missing session exits 1 — and on
            # the manual door that would drop the operator at a bare prompt.
            # BOUNDED, and charged to the SAME whole-map deadline as the probe
            # below. A budget that covers only the probe is not a budget: this
            # `list-panes` is a blocking round-trip to the tmux server, runs once
            # per listed slot on the interactive login path, and a wedged server
            # would hang the login here — before the launch — in a feature this
            # code calls COSMETIC.
            # Once the budget is SPENT, stop calling tmux altogether — do not
            # substitute a shorter timeout. Every remaining slot would otherwise
            # still pay a fresh round-trip (plus the -k grace), so the "whole-map
            # ceiling" would not be a ceiling at all; it would just be a slower
            # per-slot one. Skipping is also less code than the arithmetic it
            # replaces, and it is bounded BY CONSTRUCTION: after exhaustion the
            # loop makes zero further calls, so the map costs at most the budget
            # plus the one call that overran it.
            _map_v=""
            if [ "$_MAP_PROBE_GAVE_UP" = "0" ]; then
                _map_t="$_MAP_PROBE_BUDGET"
                if [ "$_MAP_DEADLINE" -gt 0 ]; then
                    _map_rem=$(( _MAP_DEADLINE - SECONDS ))
                    if [ "$_map_rem" -le 0 ]; then
                        _MAP_PROBE_GAVE_UP=1
                    elif [ "$_map_rem" -lt "$_map_t" ]; then
                        _map_t="$_map_rem"
                    fi
                fi
            fi
            if [ "$_MAP_PROBE_GAVE_UP" = "0" ]; then
                # `-k` because timeout sends SIGTERM and then WAITS, which a
                # process stuck in uninterruptible I/O outlives.
                _map_pids=$(timeout -k 2 "$_map_t" tmux list-panes -s -t "=${name}" \
                    -F '#{pane_pid}' 2>/dev/null | tr '\n' ' ' || true)
                [ -n "$_map_pids" ] && _map_v=$(_map_verdict $_map_pids)
            fi
            # Set in the LOOP's shell, not inside the substitution above.
            [ "$_map_v" = "TIMEOUT" ] && _MAP_PROBE_GAVE_UP=1
            if [[ "$_map_v" == "POISONED" ]]; then
                note="  (no claude running — re-enter through this slot's door to rebuild it)"
            fi
            echo "  ${name}  ${state}  (last activity: ${activity})${note}" >&2
        done <<<"$slot_map"
    fi
    SLOT=1
    # Exact-name match matters here: a bare `-t` is prefix-matched by tmux, so
    # cc-1 would falsely read as existing whenever only cc-10 does. The helper's
    # `#{==:...}` filter gives the same exactness the old `-t "="` did, silently.
    #
    # This loop exits by the probe FAILING, i.e. "this slot is free" -- the
    # success path. With has-session that made allocating ANY slot add an entry
    # to the server's message log, every time.
    while _session_exists "${SESSION_PREFIX}-${SLOT}"; do
        SLOT=$((SLOT + 1))
    done
elif [[ "$MODE_ARG" == "launch" ]]; then
    # The launcher passes --slot so it can record the slot BEFORE the launch and
    # find the pane again after its own restart. Without it, the same lowest-free
    # search as manual mode, minus the slot map. A slot that is taken now, or
    # between here and the create, is refused below (exit 75), never attached
    # and never swapped for another number.
    if [[ -n "$_L_SLOT" ]]; then
        SLOT="$_L_SLOT"
    else
        SLOT=1
        while _session_exists "${SESSION_PREFIX}-${SLOT}"; do
            SLOT=$((SLOT + 1))
        done
    fi
else
    SLOT="${MODE_ARG##*-}"

    if ! [[ "$SLOT" =~ ^[1-9][0-9]*$ ]]; then
        echo "Error: Invalid slot '$SLOT' (parsed from '$MODE_ARG')." >&2
        echo "Slot must be a positive integer (1, 2, 3, ...)." >&2
        exit 1
    fi
fi

SESSION_NAME="${SESSION_PREFIX}-${SLOT}"

# Handle nested tmux
unset TMUX

# Load operator config levers (~/.genesis/cc-slot.env) BEFORE the capacity gate,
# so its GENESIS_CC_* tunables actually take effect there (an SSH RemoteCommand
# does NOT source .bashrc). This file is also home to the permission-mode lever
# (GENESIS_CC_PERMISSION_MODE) and the OAuth-durability lever
# (GENESIS_CC_SLOT_OAUTH), both consumed later. `|| echo` keeps a malformed file
# from aborting the login under `set -e`.
# Every lever this file may set. Named in ONE place because the consent-rebuild
# path re-reads the file later and must be able to reproduce "the file's view"
# exactly — including a lever the operator DELETED, which a bare `.` can never
# express (sourcing only ever overlays).
_CC_LEVERS="GENESIS_CC_SYSTEM_RESERVE_MB GENESIS_CC_PER_SESSION_MB \
GENESIS_CC_OOM_FLOOR_MB GENESIS_CC_EMERGENCY_SLOTS \
GENESIS_CC_PERMISSION_MODE GENESIS_CC_SLOT_OAUTH \
GENESIS_CC_WEB_OVERRIDE"

# The pre-source environment, so a re-read can restore this exact baseline
# instead of whatever the previous read left behind. Normally EMPTY: an SSH
# RemoteCommand carries no arbitrary env (sshd's AcceptEnv is LANG/LC_* by
# default), so in practice the file is the only source. Captured anyway, so the
# re-read cannot silently drop a value that did arrive this way.
_CC_ENV_BASELINE=""
for _lever in $_CC_LEVERS; do
    [ -n "${!_lever+set}" ] && _CC_ENV_BASELINE="${_CC_ENV_BASELINE}${_lever}=${!_lever}
"
done
unset _lever

# Load (or RE-load) the levers from the file, discarding anything a previous
# read left in the shell. `unset` first is what makes a DELETED assignment take
# effect: without it a removed `GENESIS_CC_PERMISSION_MODE=bypass` survives in
# the shell and the rebuilt pane still launches --dangerously-skip-permissions,
# moments after the operator removed exactly that line.
_cc_load_levers() {
    local _l _k _v
    for _l in $_CC_LEVERS; do unset "$_l"; done
    while IFS='=' read -r _k _v; do
        [ -n "$_k" ] && export "$_k=$_v"
    done <<< "$_CC_ENV_BASELINE"
    if [ -f "${HOME}/.genesis/cc-slot.env" ]; then
        . "${HOME}/.genesis/cc-slot.env" \
            || echo "cc-slot: warning: ~/.genesis/cc-slot.env sourced with errors (continuing)" >&2
    fi
    # A sourced var is a shell var, NOT exported — EXPORT the levers so the
    # Python gate subprocess inherits them. Only those actually set (an empty
    # export still reads as unset → default, but keep the env clean).
    for _l in $_CC_LEVERS; do
        [ -n "${!_l:-}" ] && export "$_l"
    done
    return 0
}
_cc_load_levers

# --- Session cap (capacity model; decision delegated to genesis.cc.session_cap) ---
# The launcher only GATHERS inputs and EXECUTES the returned action; the pure,
# unit-tested Python gate decides (SAFE_CAP from MemTotal — stable, does NOT
# collapse as sessions run, unlike the old MemAvailable/900 formula that locked
# the operator out at "3/2"). Reattach to an existing slot bypasses this entirely.
# The gate never turns an operator away by the CAP: ALLOW → proceed; DENY →
# message+exit (dashboard/"normal method" — no SSH_CONNECTION — over cap); RECLAIM →
# interactive pick-a-session-to-end (any SSH login). RECLAIM can still decline in two
# honest corners (no controlling TTY, or an OOM-floor breach with nothing to trade) —
# both guide to reattach, never risk an OOM. It fails OPEN — a Python error falls back
# to a MemTotal-based STATIC cap (never the collapsing free-RAM formula), so a broken
# venv can never strand the operator. Config levers (~/.genesis/cc-slot.env):
# GENESIS_CC_SYSTEM_RESERVE_MB / _PER_SESSION_MB / _OOM_FLOOR_MB / _EMERGENCY_SLOTS.

# List live numeric cc-N slots to stderr (shared by DENY + fail-open paths).
_cap_list_slots() {
    echo "Active sessions (reattach: tmux attach -t <name>):" >&2
    tmux list-sessions \
        -F '  #{session_name}  (#{?session_attached,ATTACHED,detached}, idle since #{t:session_activity})' \
        2>/dev/null | grep -E "^  ${SESSION_PREFIX}-[0-9]+ " >&2 || true
}

# Interactive reclaim (operator origin, or the fail-open path with a TTY): offer
# to END a session to make room, or cancel and reattach. Returns 0 to proceed
# with the launch; exits on cancel / invalid / no-TTY.
_cap_reclaim() {
    local msg="$1" reason="${2:-}" choice victim victim_att _confirm row nm att act state meta i=1
    local -a names rows
    # Build the reclaim list from FULLY-anchored bare cc-N names (`grep -xE`, the
    # same full-line match the `existing` count uses), then query each session's
    # attach/activity BY EXACT NAME. Never split a single combined
    # `name|attached|activity` line: a session whose NAME embeds `|` (e.g. one an
    # attacker crafts as `cc-9|0|x`) would desync the field split and forge the
    # attach flag, defeating the attached-victim confirm and redirecting the kill.
    # A crafted `|`-name can't equal a real cc-N and is excluded by the anchor here;
    # the per-name `=`-exact query then can't shift field boundaries.
    mapfile -t names < <(tmux list-sessions -F '#{session_name}' 2>/dev/null \
        | grep -xE "${SESSION_PREFIX}-[0-9]+" || true)
    rows=()
    for nm in "${names[@]}"; do
        meta=$(tmux display-message -p -t "=${nm}" '#{session_attached}|#{t:session_activity}' 2>/dev/null || true)
        rows+=("${nm}|${meta}")
    done
    echo "" >&2
    echo "!  ${msg}" >&2
    if [ "${#rows[@]}" -eq 0 ]; then
        # No cc-N session to trade. Under a genuine OOM-floor breach, REFUSE the
        # new session — the swapless box is already below the safety floor from
        # NON-cc memory pressure, and spawning a ~3GB session risks an OOM that
        # takes down every session. This is the OOM circuit-breaker doing its
        # job, NOT the old collapse bug (which denied while sessions ran fine).
        # For a soft cap with nothing to reclaim, proceeding is harmless.
        if [ "$reason" = "oom_floor" ]; then
            echo "RAM is below the safety floor and no cc session exists to reclaim —" >&2
            echo "free non-cc memory and retry, or reattach an existing session." >&2
            exit 1
        fi
        echo "(no cc-N session to reclaim; proceeding.)" >&2
        return 0
    fi
    echo "" >&2
    for row in "${rows[@]}"; do
        IFS='|' read -r nm att act <<<"$row"
        state="detached"; [ "${att:-0}" -ge 1 ] && state="ATTACHED"
        echo "  [$i] ${nm}  ${state}  (idle since ${act})" >&2
        i=$((i + 1))
    done
    echo "" >&2
    if [ ! -t 0 ]; then
        echo "No interactive terminal here — reattach a session" >&2
        echo "(tmux attach -t ${SESSION_PREFIX}-<N>), or re-run 'ssh <host>-<N>' with a TTY to end one." >&2
        exit 1
    fi
    echo "Enter a number to END that session (frees memory + its slot; the transcript" >&2
    echo "persists — resume later with 'claude --resume'). Press Enter to cancel:" >&2
    IFS= read -r -p "> " choice </dev/tty || choice=""
    if [ -z "$choice" ]; then
        echo "Cancelled — reattach an existing session (tmux attach -t ${SESSION_PREFIX}-<N>)." >&2
        exit 1
    fi
    # Validate the choice fully BEFORE any arithmetic. Reject: leading zeros
    # (^[1-9][0-9]*$ — bash reads a leading-zero numeral as OCTAL → "08" errors),
    # AND an over-long digit string (the `-le 3` bound short-circuits before the
    # `-gt` comparison, so an oversized value like 2^64 can't raise an arithmetic
    # error that unwinds past the check and then WRAP the index to a valid slot,
    # killing the wrong session). The row list is always << 1000, so ≤3 digits
    # covers every real selection. 10# forces base-10 in the index defensively.
    if ! [[ "$choice" =~ ^[1-9][0-9]*$ ]] || [ "${#choice}" -gt 3 ] \
       || [ "$choice" -gt "${#rows[@]}" ]; then
        echo "Invalid selection — cancelled." >&2
        exit 1
    fi
    IFS='|' read -r victim victim_att _ <<<"${rows[$((10#$choice - 1))]}"
    # An ATTACHED session may have someone actively working in it — require an
    # explicit y/N before killing it (a detached slot needs no second prompt).
    if [ "${victim_att:-0}" -ge 1 ]; then
        echo "!  ${victim} is ATTACHED — someone may be using it. End it anyway? [y/N]" >&2
        IFS= read -r -p "> " _confirm </dev/tty || _confirm=""
        case "$_confirm" in
            y | Y | yes | YES) ;;
            *)
                echo "Cancelled — no session ended (reattach: tmux attach -t ${victim})." >&2
                exit 1
                ;;
        esac
    fi
    echo "Ending ${victim} to free room for ${SESSION_NAME}…" >&2
    # If the kill fails, NO memory was freed — do not spawn a new session on top
    # (that would over-commit the box, the very thing reclaim exists to prevent).
    if ! tmux kill-session -t "=${victim}" 2>/dev/null; then
        echo "Failed to end ${victim} — not starting a new session (no memory freed)." >&2
        echo "Reattach an existing session instead (tmux attach -t ${SESSION_PREFIX}-<N>)." >&2
        exit 1
    fi
    return 0
}

# Pure-bash fallback when the Python gate cannot run (broken venv / timeout).
# STATIC MemTotal cap — NEVER the collapsing free-RAM formula — + a hard OOM
# floor. Leans permissive so a Python outage never locks the operator out.
_cap_fail_open() {
    local mt ma total_mb avail_mb avail_known reserve per floor emerg cpus safe need
    local cg_max cg_cur cg_if cg_af cg_file head_mb is_op limit reason

    # Validate the operator levers BEFORE any arithmetic, with the SAME grammar as
    # the Python gate's CapConfig.from_env (so one ~/.genesis/cc-slot.env yields the
    # same cap on both paths). Positive levers: no leading zero (bash reads that as
    # OCTAL), 1-7 digits — an oversized value like 2^64 would otherwise WRAP to 0 in
    # $(( )) and divide-by-zero, aborting the login. Emergency: 0-99 (0 disables).
    # Anything malformed/oversized → the default.
    # `read -r <<<` strips surrounding whitespace exactly like Python's str.strip()
    # in CapConfig.from_env — so a padded value (e.g. "8192 ") is honored IDENTICALLY
    # on both paths, not accepted by the gate and silently defaulted here.
    read -r reserve <<<"${GENESIS_CC_SYSTEM_RESERVE_MB:-4096}"; [[ "$reserve" =~ ^[1-9][0-9]{0,6}$ ]] || reserve=4096
    read -r per     <<<"${GENESIS_CC_PER_SESSION_MB:-3072}";    [[ "$per"     =~ ^[1-9][0-9]{0,6}$ ]] || per=3072
    read -r floor   <<<"${GENESIS_CC_OOM_FLOOR_MB:-1536}";      [[ "$floor"   =~ ^[1-9][0-9]{0,6}$ ]] || floor=1536
    read -r emerg   <<<"${GENESIS_CC_EMERGENCY_SLOTS:-1}";      [[ "$emerg"   =~ ^(0|[1-9][0-9]?)$ ]] || emerg=1
    cpus=$(nproc 2>/dev/null || echo 1);                        [[ "$cpus"    =~ ^[1-9][0-9]{0,3}$ ]] || cpus=1

    # MemTotal / MemAvailable — validate each INDEPENDENTLY (an empty awk result
    # would break $(( )) under set -e, and an unreadable field must degrade only its
    # OWN gate, never both). MemTotal is required to size the cap; MemAvailable only
    # feeds the OOM floor, so a missing MemAvailable → skip the RAM gate, keep count.
    mt=$(awk '/^MemTotal:/{print $2; exit}' /proc/meminfo 2>/dev/null)
    if ! [[ "$mt" =~ ^[0-9]+$ ]]; then
        echo "cc-slot: cannot read MemTotal — capacity gate unavailable, allowing this slot." >&2
        return 0
    fi
    total_mb=$(( mt / 1024 ))
    ma=$(awk '/^MemAvailable:/{print $2; exit}' /proc/meminfo 2>/dev/null)
    if [[ "$ma" =~ ^[0-9]+$ ]]; then avail_mb=$(( ma / 1024 )); avail_known=1; else avail_mb=0; avail_known=0; fi

    # Cap by the container's cgroup v2 memory limit — procfs can expose HOST values
    # inside a container, which would size the cap for the host and trigger a cgroup
    # OOM (mirrors effective_memory()). v2 only here (Python handles v1); a v1 host
    # with the gate down uses procfs — the rare degraded case.
    if [ -r /sys/fs/cgroup/memory.max ]; then
        cg_max=$(cat /sys/fs/cgroup/memory.max 2>/dev/null)
        if [[ "$cg_max" =~ ^[0-9]+$ ]]; then
            [ $(( cg_max / 1048576 )) -lt "$total_mb" ] && total_mb=$(( cg_max / 1048576 ))
            cg_cur=$(cat /sys/fs/cgroup/memory.current 2>/dev/null)
            if [[ "$cg_cur" =~ ^[0-9]+$ ]]; then
                # Reclaimable = file LRU (inactive_file + active_file), NOT the `file`
                # counter — `file` also counts tmpfs/shmem, which live on the ANON LRU
                # and are NOT reclaimable for a new session (would over-state available
                # → wrongly ALLOW). Mirrors read_container_memory_reclaimable().
                cg_if=$(awk '/^inactive_file /{print $2; exit}' /sys/fs/cgroup/memory.stat 2>/dev/null); [[ "$cg_if" =~ ^[0-9]+$ ]] || cg_if=0
                cg_af=$(awk '/^active_file /{print $2; exit}' /sys/fs/cgroup/memory.stat 2>/dev/null);   [[ "$cg_af" =~ ^[0-9]+$ ]] || cg_af=0
                cg_file=$(( cg_if + cg_af ))
                head_mb=$(( (cg_max - cg_cur + cg_file) / 1048576 )); [ "$head_mb" -lt 0 ] && head_mb=0
                if [ "$avail_known" = 1 ]; then
                    [ "$head_mb" -lt "$avail_mb" ] && avail_mb=$head_mb
                else
                    avail_mb=$head_mb; avail_known=1
                fi
            else
                # cgroup limit known but usage unreadable → procfs MemAvailable may be
                # HOST headroom (over-allow on a swapless container). Estimate free from
                # the capacity model instead (mirror the Python degrade): total − reserve
                # − existing×per. Never trust host free RAM here. (User decision 2026-08-27.)
                avail_mb=$(( total_mb - reserve - existing * per )); [ "$avail_mb" -lt 0 ] && avail_mb=0
                avail_known=1
            fi
        fi
    fi

    safe=$(( (total_mb - reserve) / per )); [ "$safe" -lt 1 ] && safe=1
    [ "$safe" -gt "$cpus" ] && safe=$cpus   # nproc clamp (process-aware; thrash guard)
    # Room to START one more session must cover a FULL per-session footprint (a
    # session grows toward `per`), plus the absolute floor — whichever is larger.
    need=$per; [ "$floor" -gt "$need" ] && need=$floor

    # Origin: ANY SSH login ($SSH_CONNECTION set) is the OPERATOR — emergency slot +
    # interactive reclaim, never a hard deny (user policy 2026-08-27: SSH = operator).
    # No SSH_CONNECTION is the "normal method" (dashboard web terminal / local
    # console) — held to `safe`, plain deny. This static path can't classify the
    # client IP without a hand-rolled parser (the Codex tar-pit), so it keys on SSH
    # PRESENCE; documented fail-open-only divergence: a public-IP SSH gets the
    # operator affordance here, whereas the Python gate would DENY it.
    if [ -n "${SSH_CONNECTION:-}" ]; then is_op=1; limit=$(( safe + emerg )); else is_op=0; limit=$safe; fi

    # ALLOW iff under the origin's limit AND (RAM unknown OR enough headroom).
    if [ "$existing" -lt "$limit" ] && { [ "$avail_known" = 0 ] || [ "$avail_mb" -ge "$need" ]; }; then
        if [ "$avail_known" = 0 ]; then
            echo "cc-slot: capacity gate unavailable, MemAvailable unreadable — count-cap only ($(( existing + 1 ))/${safe})." >&2
        else
            echo "cc-slot: capacity gate unavailable — static fallback allows this slot ($(( existing + 1 ))/${safe})." >&2
        fi
        return 0
    fi

    # Not allowed → classify reason (RAM tight vs at-limit).
    if [ "$avail_known" = 1 ] && [ "$avail_mb" -lt "$need" ]; then reason="oom_floor"; else reason="cap_full"; fi

    if [ "$is_op" = 1 ]; then
        # Operator (SSH): never a hard no — interactive reclaim (pick a session to end).
        if [ "$reason" = "oom_floor" ]; then
            _cap_reclaim "Capacity gate unavailable; RAM low (${avail_mb}MB free, need >= ${need}MB)." "$reason"
        else
            _cap_reclaim "Capacity gate unavailable; at the limit (${existing}/${safe}+${emerg})." "$reason"
        fi
        return 0
    fi
    # Normal method (dashboard/local console): plain deny, message matches the reason.
    if [ "$reason" = "oom_floor" ]; then
        echo "ERROR: RAM low (${avail_mb}MB free, need >= ${need}MB) [capacity gate unavailable]." >&2
    else
        echo "ERROR: Session cap reached (${existing}/${safe}) [capacity gate unavailable]." >&2
    fi
    _cap_list_slots
    exit "$_CC_REFUSE_RC"
}


# ═══ Consent kill-and-recreate ═══════════════════════════════════════════════
# A slot can exist as a BARE SHELL (its claude exited, or it was born bare) and
# `new-session -A` below would silently attach to it, discarding the launch
# command — the operator lands at a prompt instead of claude, every time, which
# is the founding defect of the slot-door work. This block detects that state,
# DISCLOSES it, and — only on an explicit yes at a real terminal — kills the
# session BY ID so the untouched create path below rebuilds it properly.
#
# Placed ABOVE every latch and gate ON PURPOSE: `existing`, `_SESSION_EXISTS`,
# the capacity gate, the OAuth gate and the exec all take their first and only
# read AFTER this block — the staleness class that killed the predecessor design
# (7 review rounds) is retired by construction, not by re-checking.
#
# ONE deliberate exception, and it is bounded rather than hidden: the rebuild
# path asks the capacity engine about the post-kill RAM floor before it kills,
# because that gate can otherwise refuse AFTER the pane is gone. It sits ahead
# of the final state snapshot, never between it and the kill, so it cannot
# lengthen the interval the design is built to keep short. See "ADMIT BEFORE
# DESTROYING" below for why the RAM floor is the only check that qualifies.
#
# Manual/dashboard mode reaches here too, and the explicit MODE_ARG gate below
# — not the existence probe — is what keeps it out. It is NOT a structural
# no-op: relying on the earlier availability probe still being true is the
# TOCTOU described at that gate, and TestRebuildIsHostnameModeOnly exists
# because of it.
#
# Safety rests on three MEASURED properties (tmux 3.4, scratch -L server):
#   1. Within one server, session ids are never reused ($1 killed, recreate ->
#      $2), and killing a stale id is a refused no-op that cannot touch a
#      same-named successor — kill-by-id is a compare-and-swap.
#   2. Across server GENERATIONS the id counter restarts at $0 — measured by
#      falsifying the naive design: a stale $0 on a fresh server killed an
#      innocent same-named session. The server-PID compare below is what makes
#      that impossible here, and it is load-bearing, not belt-and-braces.
#   3. One `list-panes -s` call is one round-trip to the single-threaded
#      server = one consistent state. The human wait sits BETWEEN two such
#      snapshots, never between a read and the kill.
# Set only when the consent rebuild actually destroyed a slot, and read by the
# capacity gate far below. A rebuild is NET-ZERO by construction — this slot was
# counted before and is counted again after — so the count gate has nothing to
# decide, and the RAM floor was already answered by the preflight.
_CC_REBUILT=0
_S2_SNAP_FMT='#{pid}|#{session_id}|#{session_attached}|#{pane_pid}|#{pane_current_command}'
_s2_snapshot() {
    # Bounded like the slot-map probe and for the same reason: a blocking
    # round-trip to a possibly-wedged server on the LOGIN path. `-k` because
    # timeout SIGTERMs and then waits, which uninterruptible I/O outlives.
    #
    # A PARTIAL read must never pass as a snapshot. `|| true` alone kept
    # whatever tmux had already written before it timed out or the socket went
    # away AND reported success, so a multi-pane session could be projected
    # without the pane running claude: both reads see the same visible subset,
    # both probe POISONED, the projections compare EQUAL, and a live session is
    # destroyed. Take the status separately and emit nothing unless tmux exited
    # clean. Empty is already this block's "no verdict", which attaches — the
    # fail direction the whole block is built around.
    local _out _rc=0
    _out=$(timeout -k 2 3 tmux list-panes -s -t "=${SESSION_NAME}" -F "$_S2_SNAP_FMT" 2>/dev/null) || _rc=$?
    [ "$_rc" -eq 0 ] || return 0
    [ -n "$_out" ] && printf '%s\n' "$_out"
    return 0
}
_s2_liveness() {
    # slot_liveness verdict over a snapshot's pane pids; EMPTY on any failure —
    # and empty is treated as "no verdict", which attaches. Fail toward attach.
    #
    # The 5s bound (vs the cosmetic map's 3s) names a specific failure mode: the
    # probe walks /proc reading comm/cmdline, and a process wedged in
    # uninterruptible I/O can stall that read — on the LOGIN path, before the
    # launch. It is deliberately LONGER than the map's because a premature empty
    # here costs a real capability (the operator loses the rebuild offer and
    # lands back at the bare prompt), where the map only loses an annotation.
    # It is bounded at all because the fail direction is safe: timing out yields
    # "" -> no verdict -> attach, never a kill. NOT a reflexive default — a
    # /proc walk over a handful of pids returns in milliseconds, so reaching 5s
    # at all means something is genuinely stuck.
    local _pids
    _pids=$(printf '%s\n' "$1" | cut -d'|' -f4 | tr '\n' ' ') || true
    [ -n "${_pids// /}" ] || { return 0; }
    [ -x "${GENESIS_ROOT}/.venv/bin/python" ] || { return 0; }
    # `-k`: without it this is a TERM-only deadline, so the claimed 5s ceiling
    # on the LOGIN path is not enforced against a probe wedged in uninterruptible
    # I/O — which is the exact condition the bound was added for.
    timeout -k 2 5 "${GENESIS_ROOT}/.venv/bin/python" \
        -m genesis.cc.slot_liveness $_pids 2>/dev/null | sed -n '1p' || true
    return 0
}
# HOSTNAME MODE ONLY. In manual mode SESSION_NAME was chosen above as a slot with
# no live session, so reaching this branch at all means something created it in
# between — a concurrent manual launch. Relying on that earlier availability probe
# still being true is a TOCTOU, and the window is not small: sourcing cc-slot.env
# sits between the two points. The consequence is the bad one — a concurrent
# session that is still starting has no claude child yet, so it probes POISONED,
# and an affirmative answer KILLS a session someone just created. Gate on the mode
# explicitly rather than on a stale probe; manual mode falls through to `-A`, which
# simply attaches to whatever is there.
if [[ "$MODE_ARG" != "manual" && "$MODE_ARG" != "launch" ]] && _session_exists "${SESSION_NAME}"; then
    _s2_snap1=$(_s2_snapshot)
    _s2_verdict=$(_s2_liveness "$_s2_snap1")
    _s2_srv1=$(printf '%s\n' "$_s2_snap1" | sed -n '1p' | cut -d'|' -f1)
    _s2_sid1=$(printf '%s\n' "$_s2_snap1" | sed -n '1p' | cut -d'|' -f2)
    # Only the literal verdict POISONED plus a sane `$N` session id may enter;
    # ALIVE, UNKNOWN, empty, garbage, or a malformed id all mean plain attach.
    # ANCHORED: a tmux session id is `$` followed by digits and NOTHING else.
    # The obvious `case "$sid" in '$'[0-9]*)` is too loose — its trailing `*`
    # also accepts a value with a semicolon and a command after the digit. Not
    # exploitable (the value is quoted into `kill-session -t`, so there is no
    # shell injection, and tmux would simply not match such a target), but a
    # value we cannot fully account for must never reach the kill: this block's
    # whole contract is that anything unrecognised falls through to attach.
    _s2_sid_ok=0
    [[ "$_s2_sid1" =~ ^\$[0-9]+$ ]] && _s2_sid_ok=1
    if [ "$_s2_verdict" = "POISONED" ] && [ "$_s2_sid_ok" = "1" ]; then
        # Detect-and-tell FIRST, so a decliner (or a no-tty entry) keeps the
        # facts and the manual repair even though nothing is touched.
        _s2_cmds=$(printf '%s\n' "$_s2_snap1" | cut -d'|' -f5 | sort -u | tr '\n' ' ') || true
        echo "cc-slot: ${SESSION_NAME} exists but runs NO claude (pane: ${_s2_cmds:-unknown})." >&2
        echo "cc-slot: rebuilding it ends whatever is in that pane; manual route: tmux attach -t ${SESSION_NAME}, then run claude yourself." >&2
        if printf '%s\n' "$_s2_snap1" | cut -d'|' -f3 | grep -q '[1-9]'; then
            echo "cc-slot: WARNING: another client is ATTACHED to it right now." >&2
        fi
        # No controlling terminal -> report-only (a dispatched/piped entry has
        # nobody to consent). The subshell probe is the measured no-ctty shape.
        if ( : >/dev/tty ) 2>/dev/null; then
            printf 'cc-slot: rebuild %s now? This ENDS whatever is in that pane [y/N] ' "${SESSION_NAME}" >&2
            _s2_ans=""
            # Bounded read — a DELIBERATE divergence from _cap_reclaim's
            # unbounded confirms: an automated caller that reaches this door
            # WITH a tty but no operator would otherwise hang the login here
            # forever; 120s converts that hang into a plain attach. A missed
            # prompt costs one more login, never a kill (default is No).
            IFS= read -r -t 120 _s2_ans < /dev/tty || true
            if [ "$_s2_ans" = "y" ] || [ "$_s2_ans" = "Y" ]; then
                # Consent was given for the DISCLOSED state, not for the slot:
                # re-snapshot and require the server generation (#1), the id,
                # and the consent projection — attachment + every pane's
                # command, fields 3 on — to be STRING-IDENTICAL, and the slot
                # to still probe POISONED. Anything moved -> stand down; the
                # `-A` attach below absorbs every interleaving.
                # RE-READ the launch levers before acting on consent. They
                # were sourced at the top of this script, and the prompt above
                # can sit for up to 120s — during which the operator may well be
                # in another terminal editing exactly this file, because the
                # message they just read is what sent them there. The levers
                # decide the capacity model, the OAuth behaviour and the
                # PERMISSION MODE, so a stale read can rebuild the slot
                # --dangerously-skip-permissions moments after the operator
                # switched it to auto. Consent was given for the disclosed
                # state; the configuration is part of that state.
                # Same loader as the initial read, so a lever the operator
                # DELETED during the prompt actually reverts to its default
                # rather than lingering from the first source.
                _cc_load_levers

                # ADMIT BEFORE DESTROYING — the one precondition read that
                # belongs before the kill, and deliberately the ONLY one.
                #
                # Everything else in this script reads AFTER the destructive
                # action on purpose (see the header above) so no precondition
                # can go stale. But the capacity gate below can REFUSE after
                # the slot is already gone: `_cap_reclaim` has six `exit 1`
                # paths (no cc-N to trade under an OOM floor; no tty; an empty
                # answer at the prompt; an invalid selection; declining the
                # attached-victim confirm; a failed victim kill) and every one
                # of them runs post-kill. The likeliest is not exotic: consent,
                # kill, gate says RECLAIM, operator presses Enter to cancel —
                # pane and scrollback gone, no replacement.
                #
                # Only the RAM floor can legitimately refuse a REBUILD. The
                # COUNT check cannot: this slot is counted now and is counted
                # again after, so a rebuild is net-zero (reattach already
                # bypasses the cap for the same reason, below). So model the
                # POST-KILL world — existing minus this slot — and let the
                # shipped decision engine answer; `ram_ok` there does not
                # depend on `existing` at all, so that framing isolates the
                # floor rather than reimplementing it here.
                #
                # It runs HERE, ahead of the final snapshot, and the ordering is
                # the point: this probe can spend seconds (a cold import behind
                # a 15s+2s bound), and anything between the last state read and
                # the kill is a window in which the operator's disclosed state
                # can change underneath them. Sequenced after the compare it
                # re-opened, inside this very block, the staleness class the
                # design exists to retire. RAM staleness costs the opposite and
                # far less: a rebuild admitted against a reading a few seconds
                # old simply meets the post-kill gate, which is what happened
                # before this probe existed.
                #
                # FAIL-OPEN, stated rather than hidden: if the probe cannot
                # run we proceed to the kill, which is exactly today's
                # behaviour. This NARROWS the window; it does not close it,
                # and the post-kill gate keeps its own fail-open fallback.
                _s2_rebuild_ok=1
                if [ -x "${GENESIS_ROOT}/.venv/bin/python" ]; then
                    _s2_live=$(tmux list-sessions -F '#{session_name}' 2>/dev/null \
                               | grep -cE "^${SESSION_PREFIX}-[0-9]+$" || true)
                    [ -n "$_s2_live" ] || _s2_live=0
                    [ "$_s2_live" -gt 0 ] && _s2_live=$((_s2_live - 1))
                    _s2_cap=$(timeout -k 2 15 "${GENESIS_ROOT}/.venv/bin/python" \
                        -m genesis.cc.session_cap --existing "$_s2_live" 2>/dev/null || true)
                    _s2_cap_action=$(printf '%s\n' "$_s2_cap" | sed -n '1p')
                    _s2_cap_reason=$(printf '%s\n' "$_s2_cap" | sed -n '3p')
                    # Refuse on ANY verdict that is not ALLOW, not merely the RAM
                    # floor. The earlier "a rebuild is net-zero so the COUNT gate
                    # cannot refuse it" was right about the DELTA and wrong about
                    # the ABSOLUTE: if the population ALREADY exceeds the cap —
                    # the operator lowered it, or an older build seeded more slots
                    # — then post-kill `existing` is still over, and the gate
                    # answers DENY or RECLAIM. RECLAIM is not a safe "yes" either;
                    # declining its prompt exits 1 with the pane already gone.
                    #
                    # An EMPTY action is the probe failing to run, which stays
                    # FAIL-OPEN (see below). Only a verdict we actually read may
                    # refuse, or an unreadable probe would become a hard block on
                    # every rebuild.
                    if [ -n "$_s2_cap_action" ] && [ "$_s2_cap_action" != "ALLOW" ]; then
                        _s2_rebuild_ok=0
                        if [ "$_s2_cap_reason" = "oom_floor" ]; then
                            echo "cc-slot: NOT rebuilding ${SESSION_NAME} — RAM is below the floor, so the" >&2
                            echo "cc-slot: replacement could not start and you would lose the pane for nothing." >&2
                        else
                            echo "cc-slot: NOT rebuilding ${SESSION_NAME} — the replacement would not be" >&2
                            echo "cc-slot: admitted (${_s2_cap_reason:-capacity}), so you would lose the pane for nothing." >&2
                        fi
                        echo "cc-slot: $(printf '%s\n' "$_s2_cap" | sed -n '2p')" >&2
                        echo "cc-slot: free memory (or end another slot) and reconnect; attaching as-is." >&2
                    fi
                fi

                if [ "$_s2_rebuild_ok" = "0" ]; then
                    # Refused above, with the reason already printed. Fall
                    # through to the `-A` attach — nothing was touched.
                    :
                else
                    # Consent was given for the DISCLOSED state, not for the
                    # slot: re-snapshot and require the server generation (#1),
                    # the id, and the consent projection — attachment + every
                    # pane's command, fields 3 on — to be STRING-IDENTICAL, and
                    # the slot to still probe POISONED. Anything moved -> stand
                    # down; the `-A` attach below absorbs every interleaving.
                    #
                    # This is the LAST read before the kill, and nothing may be
                    # inserted between the two.
                    _s2_snap2=$(_s2_snapshot)
                    _s2_srv2=$(printf '%s\n' "$_s2_snap2" | sed -n '1p' | cut -d'|' -f1)
                    _s2_sid2=$(printf '%s\n' "$_s2_snap2" | sed -n '1p' | cut -d'|' -f2)
                    _s2_proj1=$(printf '%s\n' "$_s2_snap1" | cut -d'|' -f3-)
                    _s2_proj2=$(printf '%s\n' "$_s2_snap2" | cut -d'|' -f3-)
                    _s2_verdict2=$(_s2_liveness "$_s2_snap2")
                    if [ -n "$_s2_snap2" ] \
                        && [ "$_s2_srv2" = "$_s2_srv1" ] \
                        && [ "$_s2_sid2" = "$_s2_sid1" ] \
                        && [ "$_s2_proj2" = "$_s2_proj1" ] \
                        && [ "$_s2_verdict2" = "POISONED" ]; then
                        if tmux kill-session -t "$_s2_sid1" 2>/dev/null; then
                            # CARRY the admission past the destructive act. The
                            # preflight above said this rebuild is admissible;
                            # re-asking afterwards reintroduces exactly the
                            # failure the preflight exists to prevent, because
                            # the second answer can be DENY or RECLAIM and the
                            # pane is already gone by then. A sampled precondition
                            # that does not survive the action it guards is not a
                            # guard. See the bypass at the capacity gate below.
                            _CC_REBUILT=1
                            echo "cc-slot: ${SESSION_NAME} ended — rebuilding it fresh." >&2
                        else
                            echo "cc-slot: could not end ${SESSION_NAME} (it may have just changed) — attaching instead." >&2
                        fi
                    else
                        echo "cc-slot: ${SESSION_NAME} changed while you decided — leaving it alone and attaching." >&2
                    fi
                fi
            else
                echo "cc-slot: leaving ${SESSION_NAME} as it is." >&2
            fi
        fi
    fi
    unset _s2_snap1 _s2_snap2 _s2_verdict _s2_verdict2 _s2_srv1 _s2_srv2 \
          _s2_sid1 _s2_sid2 _s2_sid_ok _s2_proj1 _s2_proj2 _s2_cmds _s2_ans \
          _s2_rebuild_ok _s2_live _s2_cap _s2_cap_action _s2_cap_reason 2>/dev/null || true
fi

# Numeric slots only: retired cc-manual-<ts>-<pid> sessions from the old wrapper
# (and any other cc-* stray) must not consume cap headroom — manual allocation
# can only ever probe/create cc-<N>. This count is a point-in-time snapshot: two
# logins racing at the same instant can both read the same `existing` and both
# spawn (a benign, pre-existing over-count of at most the concurrency — the cap is
# a resource governor, not a lock; the OOM floor still guards actual exhaustion).
existing=$(tmux list-sessions -F '#{session_name}' 2>/dev/null \
           | grep -cE "^${SESSION_PREFIX}-[0-9]+$" || true)

# Launch mode never attaches: a session that appeared since the free-slot search
# belongs to someone else (a concurrent door). Refuse for now; the launcher retries.
if [[ "$MODE_ARG" == "launch" ]] && _session_exists "$SESSION_NAME"; then
    echo "cc-slot launch: ${SESSION_NAME} was taken before it could be created — retry" >&2
    exit 75
fi

# Reattaching to existing session — always allow ('=' = exact-name match)
_SESSION_EXISTS=0
if _session_exists "$SESSION_NAME"; then
    _SESSION_EXISTS=1  # bypass cap check; also skips the OAuth gate below —
                       # attach does NOT re-run the pane command, so any token
                       # injection would be moot (and would waste a probe).
elif [ "$_CC_REBUILT" = "1" ]; then
    # A CONSENTED REBUILD BYPASSES THE CAP, for the same reason a reattach does
    # and stated in the same terms: the slot was counted a moment ago and will
    # be counted again in a moment, so the count gate has nothing to decide.
    # What it CAN do is refuse — `_cap_reclaim` alone has six `exit 1` paths —
    # and every one of them now runs with the operator's pane already destroyed.
    # The preflight answered the one question that is genuinely open (the RAM
    # floor) BEFORE anything was touched; asking a second, differently-timed,
    # fallible question afterwards can only take the answer away.
    #
    # Note this is NOT a narrowed window: re-asking is removed, not shortened.
    # Deliberately unlike `_SESSION_EXISTS`, the OAuth gate below still runs —
    # this path DOES re-run the pane command, so its token work is not moot.
    echo "cc-slot: rebuilding ${SESSION_NAME} (admitted before the rebuild; cap not re-checked)." >&2
else
    # New session → consult the capacity gate (SSH_CONNECTION classifies origin
    # inside the Python helper). `timeout` bounds a hung import; trailing
    # `|| true` keeps a non-zero exit from aborting under `set -e`.
    _cap_py="${GENESIS_ROOT}/.venv/bin/python"
    _cap_out=""
    if [ -x "$_cap_py" ]; then
        # `-k`: plain `timeout` sends TERM and then WAITS. This gate can run
        # AFTER the consent rebuild already killed the slot, so a probe that
        # ignores TERM leaves the operator with neither the old pane nor the
        # replacement. Every bounded call on this path carries a kill deadline.
        _cap_out=$(timeout -k 2 15 "$_cap_py" -m genesis.cc.session_cap --existing "$existing" 2>/dev/null || true)
    fi
    # Protocol: line 1 = action, line 2 = human message, line 3 = machine reason.
    _cap_action=$(printf '%s\n' "$_cap_out" | sed -n '1p')
    _cap_msg=$(printf '%s\n' "$_cap_out" | sed -n '2p')
    _cap_reason=$(printf '%s\n' "$_cap_out" | sed -n '3p')
    case "$_cap_action" in
        ALLOW)   [ -n "$_cap_msg" ] && echo "cc-slot: ${_cap_msg}" >&2 || true ;;
        DENY)    echo "ERROR: ${_cap_msg}" >&2; _cap_list_slots; exit "$_CC_REFUSE_RC" ;;
        RECLAIM)
            # Unreachable in launch mode (no SSH origin), and refused if it ever
            # is: reclaim is an interactive prompt, and nobody is there.
            if [[ "$MODE_ARG" == "launch" ]]; then
                echo "ERROR: ${_cap_msg}" >&2; exit "$_CC_REFUSE_RC"
            fi
            _cap_reclaim "$_cap_msg" "$_cap_reason" ;;
        *)       _cap_fail_open ;;   # empty/unexpected → Python gate unavailable
    esac
fi

# `live: N` = current numeric cc-N count (excludes retired cc-manual-* strays);
# the gate/fallback message above carries the cap itself.
echo "→ Slot ${SLOT} (session: ${SESSION_NAME}, live: ${existing})" >&2

# Redirect CC temp to a dedicated directory (keeps /tmp clean).
#
# CREATING a directory does not make it USABLE: `mkdir -p` returns SUCCESS for
# one that already exists, including a root-owned one left by an earlier sudo
# run. The old form also ran `mkdir`/`chmod` UNGUARDED under `set -euo pipefail`,
# so a failing chmod killed the whole door — and since this value is now pinned
# into the session with `-e TMPDIR=` below, an unusable path would be propagated
# to every slot rather than staying local to this script. So each candidate must
# be created AND writable before it is accepted, in a loop no future candidate
# can be added without. ~/tmp is a DEGRADED fallback (disk_hygiene.sh prunes it
# at 7 days), never an equal one.
# UNSET, never TMPDIR="". Blanking an ALREADY-EXPORTED variable keeps the
# export attribute, so the child would receive a literal `TMPDIR=` — and this
# script ends in `exec tmux`, which STARTS the server when none is running, so
# an empty value would be inherited by that server and (per the MEASURED note
# at the exec below) by every slot created on it afterwards. That would defeat
# the conditional `-e` pin further down via the ambient environment, on this
# very path, and make the "system default" message a lie.
unset TMPDIR CLAUDE_CODE_TMPDIR
# The candidate loop itself lives in _cc_resolve_tmpdir near the top, because
# the subcommand bypass needs the identical validation and a second, weaker
# copy of it was exactly the defect that moved it here.
#
# There used to be a TWIN note here claiming the in-tmux wrapper in
# scripts/bootstrap.sh carries the same loop and must be hand-synced. It does
# not, and has not since the note was written: that wrap block dispatches to
# this script and contains no TMPDIR handling at all. Repo-wide this loop
# exists only here. Removed rather than corrected — a comment inviting a third
# hand-synced copy, four lines under the text explaining that a second copy was
# the defect, is exactly how the next drift starts.
if _cc_resolve_tmpdir; then
    [ "$TMPDIR" = "$HOME/.genesis/cc-tmp" ] \
        || echo "cc-slot: ${HOME}/.genesis/cc-tmp is unusable — using ${TMPDIR} instead." >&2
else
    # Make the message TRUE: leave BOTH names genuinely unset so CC resolves the
    # system default, rather than an exported empty string.
    unset TMPDIR CLAUDE_CODE_TMPDIR
    echo "cc-slot: no usable temp dir (${HOME}/.genesis/cc-tmp or ${HOME}/tmp) —" >&2
    echo "cc-slot: leaving CC on the system default (check disk space/permissions)." >&2
fi

# Move CC's Bash sandbox off volatile /tmp onto persistent disk.
# CC uses CLAUDE_CODE_TMPDIR for its sandbox root (/claude-<uid>/<cwd>/).
# Without this, intermittent ENOENT failures on /tmp break the Bash tool.
# Same resolved directory as TMPDIR above — never a second, unchecked path, and
# left UNSET (not empty) when there is none, for the same export-attribute
# reason documented at the loop.
if [ -n "${TMPDIR:-}" ]; then
    export CLAUDE_CODE_TMPDIR="$TMPDIR"
fi

# SQLite temp files go to ~/tmp, not cc-tmp (#3099). SQLite reads SQLITE_TMPDIR
# before TMPDIR, so a large sort or temp table in anything this slot runs (its
# MCP servers, a test or a script a session starts) spills onto the big disk while
# Claude Code's own temp stays on cc-tmp. Those spill files are deleted as soon as
# they are created, so `du` cannot see them while they fill the small volume.
# The server, bridge and watchdog units already set the same value (#3098).
# Pinned only when ~/tmp is a writable directory: otherwise nothing is pinned and
# SQLite falls back to TMPDIR, which is the behaviour before this change.
_SQLITE_TMPDIR_PIN=()
if mkdir -p "$HOME/tmp" 2>/dev/null && [ -d "$HOME/tmp" ] && [ -w "$HOME/tmp" ] && [ -x "$HOME/tmp" ]; then
    export SQLITE_TMPDIR="$HOME/tmp"
    _SQLITE_TMPDIR_PIN=(-e "SQLITE_TMPDIR=$SQLITE_TMPDIR")
fi

# Permission mode for this interactive dev console. Default: auto — auto-approves
# common ops but still prompts on deny/ask rules, which the operator answers in
# the tmux session (keeps deny-rule safety). To launch friction-free with
# --dangerously-skip-permissions, set GENESIS_CC_PERMISSION_MODE=bypass. SSH
# RemoteCommand does not source .bashrc, so this script also reads an optional
# ~/.genesis/cc-slot.env (e.g. a single line: GENESIS_CC_PERMISSION_MODE=bypass).
# That file is also where the OAuth-durability lever lives:
# GENESIS_CC_SLOT_OAUTH=conditional (default) | always | off — set `off` for a
# slot that must keep Remote Control / claude.ai connectors even after the login
# dies (see the OAuth block below).
# Headless/autonomous CC sessions (CCInvoker -p) keep bypass separately — no
# human is present to answer a prompt.
# (~/.genesis/cc-slot.env is already sourced near the top, before the capacity
# gate, so these levers are populated here.)
case "${GENESIS_CC_PERMISSION_MODE:-auto}" in
    bypass|dangerous|skip) CC_PERM_FLAG="--dangerously-skip-permissions" ;;
    *)                     CC_PERM_FLAG="--permission-mode auto" ;;
esac

# Forwarded manual-mode args: shell-quote each one (%q) — the command below is
# a single string tmux hands to the default shell (bash on Genesis installs).
# A caller-supplied permission flag suppresses CC_PERM_FLAG so claude never
# receives two conflicting permission arguments.
CLAUDE_ARGS_Q=""
_HAS_BARE=0
if [[ ${#CLAUDE_EXTRA_ARGS[@]} -gt 0 ]]; then
    for arg in "${CLAUDE_EXTRA_ARGS[@]}"; do
        case "$arg" in
            --dangerously-skip-permissions|--permission-mode|--permission-mode=*)
                CC_PERM_FLAG="" ;;
        esac
        # --bare ignores CLAUDE_CODE_OAUTH_TOKEN (CC auth precedence), so
        # injecting the setup-token would be inert — skip the OAuth gate below.
        [ "$arg" = "--bare" ] && _HAS_BARE=1
    done
    CLAUDE_ARGS_Q=$(printf ' %q' "${CLAUDE_EXTRA_ARGS[@]}")
fi

# --- OAuth login durability (login-dead-conditional; WS-1) -------------------
# On slot CREATE only: if the interactive /login is dead, continue this pane on
# the stored 1-year setup-token so the session survives without a re-login
# prompt. genesis.cc.login_gate makes the decision (reusing login_health's
# shared login-dead gate — one authority, same as CCInvoker); the token itself
# is read INSIDE the pane shell (never in any argv/ps) via a conditional prefix
# on the command string. Lever GENESIS_CC_SLOT_OAUTH=conditional(default)|always|off.
# cc-slot.sh is a registered reader of cc_oauth_token.env — see
# docs/architecture/shared-artifacts.md.
_OAUTH_SRC=""
_slot_oauth_mode="${GENESIS_CC_SLOT_OAUTH:-conditional}"
_slot_oauth_mode="${_slot_oauth_mode,,}"   # normalize; the gate is the value authority
# A builder answers its owner through Remote Control, which a setup-token cannot
# carry ("can only make model requests", Claude Code authentication docs). The
# launcher holds a launch while /login is dead instead, so never inject one here.
[[ "$MODE_ARG" == "launch" ]] && _slot_oauth_mode="off"
if [ "$_SESSION_EXISTS" = "0" ] && [ "$_slot_oauth_mode" != "off" ] && [ "$_HAS_BARE" = "0" ]; then
    # The gate both DECIDES and AUTHORS the notice: on inject it exits 0 and
    # prints the mode-appropriate human notice to stdout — captured here so the
    # notice text lives in ONE place (no bash/gate divergence), and so lever
    # semantics (unknown value → fail-closed, peer-route/override exclusion,
    # stale-token exclusion) are enforced solely in genesis.cc.login_gate, a
    # faithful mirror of CCInvoker's fallback contract. `if …; then` keeps a
    # non-zero exit from aborting the launch under `set -e`; `timeout 30` bounds
    # a hung probe. `env` hands the resolved mode across (a plain
    # `GENESIS_CC_SLOT_OAUTH=always` in ~/.genesis/cc-slot.env is a non-exported
    # shell var the subprocess would otherwise never see).
    # `-k` for the same reason as the capacity gate above: TERM-only is not a
    # deadline against a probe wedged in uninterruptible I/O, and this one also
    # runs after a consent rebuild has already destroyed the slot.
    if _oauth_notice=$(timeout -k 2 30 env GENESIS_CC_SLOT_OAUTH="$_slot_oauth_mode" \
            "${GENESIS_ROOT}/.venv/bin/python" -m genesis.cc.login_gate); then
        # %q so the notice cannot break out of the pane command string (any
        # future notice edit is injection-proof by construction, not by luck).
        _notice_q=$(printf '%q' "$_oauth_notice")
        # Runs in the PANE shell: read the token with the SAME parser the gate
        # used (login_health.read_fallback_token — no sed/parser divergence),
        # export it ONLY when non-empty (a failed/empty read never exports a
        # blank credential), then echo the notice to stderr. The token flows
        # python-stdout → $(...) → a shell var → the process ENV, never any argv
        # (no ps/scrollback leak). `$(...)`, `\$`, and the literal single-quoted
        # python defer to the pane shell; the %q-quoted interpreter path and
        # ${_notice_q} expand here. The path is quoted at BUILD time rather than
        # embedded raw: the pane string is re-parsed, and a raw path inside its
        # double quotes still permits `$(...)`, backticks, and a closing `"`.
        _OAUTH_SRC="_gt=\"\$($(printf '%q' "${GENESIS_ROOT}/.venv/bin/python") -c 'import sys; from genesis.cc.login_health import read_fallback_token as r; sys.stdout.write(r() or str())' 2>/dev/null)\"; if [ -n \"\$_gt\" ]; then export CLAUDE_CODE_OAUTH_TOKEN=\"\$_gt\"; printf '%s\\n' ${_notice_q} >&2; fi; unset _gt; "
    fi
fi

# -u: force UTF-8 output even if a future client's locale detection fails.
#
# The inner command drops the old `exec claude` so that when claude EXITS we can
# record why before the pane vanishes: cc_exit_capture.sh logs the exit status
# (signal-decoded) + a pane-scrollback tail to ~/.genesis/logs/cc_exit_<slot>.log.
# Without this a dying session (V8 abort, OOM kill, clean exit) leaves no trace —
# the 2026-08-19 death was undiagnosable for exactly that reason. `exit $__ec`
# reproduces claude's exit code as the pane's, so tmux sees the same dead-status
# and the `-A` attach-or-create behaviour (this runs only on CREATE) is unchanged.
# Captures when claude EXITS on its own (crash/OOM-of-claude/clean quit — the
# cases we care about); a SIGHUP to the pane itself (tmux kill-session / unit
# stop) may reap the wrapper before the trailer runs — the watchgod OOM sampler
# covers that subset. Capture is best-effort and never alters the exit code.
# `\$` defers expansion to the pane's shell; the `${...}` expand here in cc-slot.sh.
# The token-prep prefix `${_OAUTH_SRC}` goes BEFORE `cd` so the original
# `cd $ROOT && claude` guard stays intact: `_OAUTH_SRC` ends in `;`, so placing it
# after the `&&` (`cd $ROOT && <prefix>; claude`) would bind the `&&` to the prefix
# only and launch claude even when cd fails. The prefix is cwd-independent (absolute
# python path, home-anchored token file), and if the repo is gone that python is too
# → the read silently no-ops before cd fails. Do NOT move it after the `&&`
# (test_cd_guard_skips_claude_on_bad_cd).
#
# The two extra `-e` pins below are each a MEASURED gap, not a guess. `tmux
# new-session` builds a new session's env from the tmux SERVER's environment,
# updated by the client only for `update-environment` vars (SSH_*, DISPLAY, …).
# MEASURED on tmux 3.4, a new session on a server someone else started:
#   TMPDIR                 -> SERVER's value  (gap: pin it, or CC temp lands on
#                             the ambient/foreign dir, often /tmp this repo avoids)
#   GENESIS_CC_SLOT_OAUTH  -> SERVER's value  (gap: pin the RESOLVED lever so a
#                             hand-relaunch via the in-tmux bashrc wrapper honours
#                             the operator's always/off, not the default conditional)
#   PATH                   -> CLIENT's value  (NO gap: the door's PATH already
#                             propagates, so it is deliberately NOT pinned here.
#                             Do not "helpfully" add it — measured unnecessary.)
# CLAUDE_CODE_TMPDIR was already pinned for the same server-env reason.
# LANG stays LAST — a doors test parses the create line from its final -e.
#
# The temp pins are built as an ARRAY because they are conditional: when no
# usable temp dir was found above, pinning `TMPDIR=` would push an EMPTY value
# into the session, which is worse than not pinning it (CC would resolve an
# empty TMPDIR rather than fall back to the system default).
_TMPDIR_PIN=()
_TMPDIR_UNSET=""
if [ -n "${TMPDIR:-}" ]; then
    _TMPDIR_PIN=(-e "CLAUDE_CODE_TMPDIR=$CLAUDE_CODE_TMPDIR" -e "TMPDIR=$TMPDIR")
else
    # OMITTING the pins is not the same as having no value. A new session takes
    # its environment from the tmux SERVER (the inheritance measured above), so
    # with no pin the pane silently gets whatever that server holds — including a
    # stale `~/.genesis/cc-tmp` that we just rejected as unusable. The only way
    # to actually leave CC on the system default is to unset both names INSIDE
    # the pane. Joined with `&&`, not `;`, so a failed `cd` still skips claude
    # (test_cd_guard_skips_claude_on_bad_cd); `unset` cannot fail, so it never
    # blocks the launch. With these two branches the pane's temp environment is
    # explicitly determined in BOTH directions — there is no third case.
    # (Referenced as ${_TMPDIR_UNSET:-} below: the launch line is extracted
    # and evaluated under `set -u` by the oauth tests, where a bare
    # ${_TMPDIR_UNSET} would be unbound.)
    _TMPDIR_UNSET="unset TMPDIR CLAUDE_CODE_TMPDIR && "
fi
# The WebSearch override (plugins/genesis-web-override) for interactive slots
# only: GENESIS_CC_WEB_OVERRIDE=1 in cc-slot.env turns on Claude Code's function
# hooks for this pane and loads the plugin from this checkout with --plugin-dir,
# so it runs the code the checkout holds and nothing outside a slot loads it.
# Decided in BOTH directions, like the temp pins: with the lever off the pane
# unsets the flag itself, because a new session inherits the tmux SERVER's env
# and omitting a pin is not the same as having no value. Dispatched sessions do
# not come through this door; genesis.cc.child_env pins the flag to 0 for them.
# Reaches NEW slots only: `-A` attaches an existing session as it was created.
_FUNCTION_HOOKS_PIN=()
_FUNCTION_HOOKS_UNSET="unset CLAUDE_CODE_ENABLE_FUNCTION_HOOKS && "
_WEB_OVERRIDE_ARGS=""
if [ "${GENESIS_CC_WEB_OVERRIDE:-}" = "1" ]; then
    if [ -d "$GENESIS_ROOT/plugins/genesis-web-override" ]; then
        _FUNCTION_HOOKS_PIN=(-e "CLAUDE_CODE_ENABLE_FUNCTION_HOOKS=1")
        _FUNCTION_HOOKS_UNSET=""
        _WEB_OVERRIDE_ARGS="--plugin-dir $(printf '%q' "$GENESIS_ROOT/plugins/genesis-web-override") "
    else
        echo "cc-slot: warning: GENESIS_CC_WEB_OVERRIDE=1 but $GENESIS_ROOT/plugins/genesis-web-override" \
             "is missing; this slot starts without it" >&2
    fi
fi
# The pane command is re-parsed by a fresh shell, so quote both paths before
# interpolating them into its command string. `%q` preserves checkout paths
# containing spaces, shell metacharacters, or newlines.
_GENESIS_ROOT_Q=$(printf '%q' "$GENESIS_ROOT")
_CC_EXIT_CAPTURE_Q=$(printf '%q' "$GENESIS_ROOT/scripts/cc_exit_capture.sh")
# Each slot's claude starts in a systemd scope of its own
# (genesis-slot-<slot>-<hex>.scope), so systemd-oomd (and any later per-slot
# limit) acts on ONE slot. Without it every slot's claude stays in the tmux
# server's cgroup: tmux 3.4 moves a pane into its own scope but does not wait
# for the move, so the pane shell forks claude first (scripts/slot_exec.sh
# header). slot_exec.sh execs in place and falls back to an unscoped exec, so
# the pane, its exit code and the exit capture below are unchanged either way.
_SLOT_EXEC_PREFIX=""
if [ -x "$GENESIS_ROOT/scripts/slot_exec.sh" ]; then
    _SLOT_EXEC_PREFIX="$(printf '%q' "$GENESIS_ROOT/scripts/slot_exec.sh") ${SLOT} -- "
fi
# The tmux SERVER owns every slot's terminal, so whatever ends it ends every
# slot. It runs in the cgroup of the client that started it: a login scope from
# SSH, or genesis-server.service when the dashboard terminal started it, where a
# server restart kills it. When no server is running yet, start it in a scope of
# its own, marked omit (honoured once oomd monitors the user manager, see
# slot_exec.sh). A running server is joined as before, with nothing wrapped.
_TMUX_SERVER_SCOPE=()
if [ -x "$GENESIS_ROOT/scripts/slot_exec.sh" ] && ! tmux -u list-sessions >/dev/null 2>&1; then
    _TMUX_SERVER_SCOPE=("$GENESIS_ROOT/scripts/slot_exec.sh" --unit-prefix genesis-tmux --slice app.slice --omit server --)
fi
if [[ "$MODE_ARG" == "launch" ]]; then
    # The builder's caps on subagents (#3618 gates 1-2). It is a FILE, not inline
    # JSON, because the file form is what was measured: a --settings value
    # overrides the install-wide env block, fresh and after a resume (E3-0 (e)).
    # Missing caps are a missing safety gate, so refuse rather than launch.
    _L_SETTINGS="$GENESIS_ROOT/config/builder_settings.json"
    if [[ ! -r "$_L_SETTINGS" ]]; then
        echo "cc-slot launch: $_L_SETTINGS is missing — not launching a builder without its caps" >&2
        exit 1
    fi
    # A malformed file would make claude exit at once, after the create reported
    # success, so check it parses before anything starts.
    # Standard library only, so the system python3 (not the venv) is enough.
    if ! python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$_L_SETTINGS" 2>/dev/null; then
        echo "cc-slot launch: $_L_SETTINGS is not valid JSON — not launching" >&2
        exit 1
    fi
    # POSIX single quotes, not printf %q: %q writes a multi-line value as $'...',
    # which only bash and zsh read, and the pane runs tmux's default-shell.
    _sq() { local s=$1; printf " '%s'" "${s//\'/\'\\\'\'}"; }
    if [[ "$_L_RESUME" == "1" ]]; then
        _L_CLAUDE_ARGS=(-r "$_L_SID")
    else
        _L_CLAUDE_ARGS=(-n "build-#${_L_ISSUE}" --session-id "$_L_SID")
    fi
    # `opus` is Claude Code's alias for the latest Opus model (it moves with new
    # releases; a full id would pin a version). Passed explicitly so a session
    # that saves a different /model default cannot change what builders run.
    _L_CLAUDE_ARGS+=(--model opus --remote-control "build #${_L_ISSUE}" --settings "$_L_SETTINGS" "$_L_PROMPT")
    _L_CLAUDE_Q=""
    for _a in "${_L_CLAUDE_ARGS[@]}"; do _L_CLAUDE_Q+=$(_sq "$_a"); done

    # The ENVIRONMENT is rebuilt inside the pane. A new session inherits the tmux
    # SERVER's environment (measured above), and a server that genesis-server's
    # dashboard terminal started carries every secret that unit loads. So claude
    # starts from `env -i` plus the variables a manual slot's claude carries
    # (MEASURED name set, E3-0 (b)) and the builder key, nothing else: no
    # CLAUDE_PID or other pane's identity, no GENESIS_CC_SESSION, no API key, no
    # OAuth token. Static values are fixed here and single-quoted; the five tmux sets
    # per pane are read by the pane shell, and dropped when unset rather than
    # passed empty (`${X+X="$X"}`).
    _L_UID=$(id -u)
    _L_SHELL=$(getent passwd "$_L_UID" 2>/dev/null | cut -d: -f7) || _L_SHELL=""
    [[ -n "$_L_SHELL" ]] || _L_SHELL=/bin/bash
    _L_ENV=(
        "HOME=$HOME" "USER=$(id -un)" "SHELL=$_L_SHELL" "LANG=$LANG" "PATH=$PATH"
        "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/${_L_UID}/bus"
        "XDG_RUNTIME_DIR=/run/user/${_L_UID}"
        "GENESIS_SLOT=${SLOT}" "GENESIS_BUILDER_KEY=${_L_KEY}"
        "GENESIS_CC_PERMISSION_MODE=${GENESIS_CC_PERMISSION_MODE:-auto}"
        "GENESIS_CC_SLOT_OAUTH=off"
    )
    [[ -n "${TMPDIR:-}" ]] && _L_ENV+=("TMPDIR=$TMPDIR" "CLAUDE_CODE_TMPDIR=$CLAUDE_CODE_TMPDIR")
    [[ -n "${SQLITE_TMPDIR:-}" ]] && _L_ENV+=("SQLITE_TMPDIR=$SQLITE_TMPDIR")
    [[ "${#_FUNCTION_HOOKS_PIN[@]}" -gt 0 ]] && _L_ENV+=("CLAUDE_CODE_ENABLE_FUNCTION_HOOKS=1")
    _L_ENV_Q=""
    for _a in "${_L_ENV[@]}"; do _L_ENV_Q+=$(_sq "$_a"); done
    unset _a
    _L_PANE_ENV='${TERM+TERM="$TERM"} ${TMUX+TMUX="$TMUX"} ${TMUX_PANE+TMUX_PANE="$TMUX_PANE"} ${TERM_PROGRAM+TERM_PROGRAM="$TERM_PROGRAM"} ${TERM_PROGRAM_VERSION+TERM_PROGRAM_VERSION="$TERM_PROGRAM_VERSION"}'

    _NS_FLAG=-d
    # Also on the SESSION (not only claude's env), so the launcher can map a
    # builder key to its slot with `tmux show-environment -t cc-N`.
    # The issue too: the launcher maps a builder to its issue from here, live.
    _L_KEY_PIN=(-e "GENESIS_BUILDER_KEY=${_L_KEY}" -e "GENESIS_BUILDER_ISSUE=${_L_ISSUE}")
    _NS_CMD="cd ${_GENESIS_ROOT_Q} && env -i${_L_ENV_Q} ${_L_PANE_ENV} ${_SLOT_EXEC_PREFIX:-}claude ${_WEB_OVERRIDE_ARGS:-}${CC_PERM_FLAG}${_L_CLAUDE_Q}; __ec=\$?; ${_CC_EXIT_CAPTURE_Q} ${SLOT} \$__ec >/dev/null 2>&1; exit \$__ec"
else
    _NS_FLAG=-A
    _L_KEY_PIN=()
    # The pane command stays on a line of its own: the oauth tests extract and
    # run exactly this string (tests/test_scripts/test_cc_slot_oauth.py).
    _NS_CMD=\
"${_OAUTH_SRC}cd ${_GENESIS_ROOT_Q} && ${_TMPDIR_UNSET:-}${_FUNCTION_HOOKS_UNSET:-}${_SLOT_EXEC_PREFIX:-}claude ${_WEB_OVERRIDE_ARGS:-}${CC_PERM_FLAG}${CLAUDE_ARGS_Q}; __ec=\$?; ${_CC_EXIT_CAPTURE_Q} ${SLOT} \$__ec >/dev/null 2>&1; exit \$__ec"
fi

# ONE create invocation for every door (the create path is the heal path). Launch
# mode differs only in -d (detached: a launch creates or fails, never attaches)
# and in its pane command; the pins are the same.
_NS=("${_TMUX_SERVER_SCOPE[@]}" tmux -u new-session "$_NS_FLAG" -s "$SESSION_NAME"
    -e "GENESIS_SLOT=${SLOT}"
    -e "GENESIS_CC_PERMISSION_MODE=${GENESIS_CC_PERMISSION_MODE:-auto}"
    "${_TMPDIR_PIN[@]}"
    "${_SQLITE_TMPDIR_PIN[@]}"
    -e "GENESIS_CC_SLOT_OAUTH=${_slot_oauth_mode}"
    "${_FUNCTION_HOOKS_PIN[@]}"
    "${_L_KEY_PIN[@]}"
    -e "LANG=$LANG"
    "$_NS_CMD")
if [[ "$MODE_ARG" == "launch" ]]; then
    # tmux refuses a client command past ~16.3 KB (MEASURED on tmux 3.4: 16300
    # bytes accepted, 16340 refused). Refuse it here as bad input (64), not later
    # as a tmux failure the launcher would count as a strike.
    # In BYTES: under this script's UTF-8 locale ${#} counts characters, and a
    # multibyte prompt would pass a character count (MEASURED: 3 CJK chars read
    # as 3 under UTF-8 and 9 under LC_ALL=C). The subshell keeps the locale local.
    _L_ARGV_BYTES=$(LC_ALL=C; n=0; for _a in "${_NS[@]}"; do n=$(( n + ${#_a} + 1 )); done; echo "$n")
    if [[ "$_L_ARGV_BYTES" -gt 16000 ]]; then
        echo "cc-slot launch: the pane command is ${_L_ARGV_BYTES} bytes; tmux refuses past about 16300 — shorten the prompt" >&2
        exit 64
    fi
    # The tmux SERVER gets its own scope when none is running (above), which is
    # what keeps the pane alive after the launcher's own unit ends (E3-0 (a)).
    if ! "${_NS[@]}"; then
        # The create itself failed. If the name now exists, a concurrent door
        # won the race (retry); otherwise it is a real failure.
        if _session_exists "$SESSION_NAME"; then
            echo "cc-slot launch: ${SESSION_NAME} was taken while it was being created — retry" >&2
            exit 75
        fi
        echo "cc-slot launch: tmux could not create ${SESSION_NAME}" >&2
        exit 1
    fi
    # A create that succeeds can still start a claude that exits at once (a
    # resume with no transcript, a refused flag). The session closes with it, so
    # "created" is only reported once the session is still there a moment later.
    sleep "${GENESIS_CC_LAUNCH_SETTLE_S:-3}"
    if ! _session_exists "$SESSION_NAME"; then
        echo "cc-slot launch: ${SESSION_NAME} exited right after starting — see ~/.genesis/logs/cc_exit_${SLOT}.log" >&2
        exit 1
    fi
    echo "launched ${SESSION_NAME} ${SLOT}"
    exit 0
fi
exec "${_NS[@]}"
