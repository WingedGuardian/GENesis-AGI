#!/usr/bin/env bash
# Guardian gateway — SSH command dispatcher.
#
# Restricts container->host SSH to exactly these operations:
#   restart-timer  — restart the guardian timer
#   pause          — pause guardian checks
#   resume         — resume guardian checks
#   status         — get current guardian state
#   canary-status  — read-only: the CC auth canary's last result plus the times
#                    of the guardian deploy, CC binary and token (never runs it)
#   reset-state    — reset stuck state machine to healthy
#   version        — report CC, code, and Node versions
#   update         — pull latest code + self-update gateway script
#   sync-gateway    — redeploy gateway script from install dir (no pull; recovery)
#   redeploy <hash> [sha256] — receive tar archive on stdin, deploy to install
#                     dir; when the optional sha256 of the tar stream is given
#                     it is verified before the running guardian is disturbed
#   update-cc <ver> — install a pinned Claude Code version (validated semver)
#   update-node <N> — install a pinned Node.js major via NodeSource (validated)
#   test-approval   — E2E test the keyword-reply approval gate (no recovery)
#   test-alert      — send one test alert through the guardian's channels and
#                     report one JSON line (no recovery, never queued)
#   disk-status     — read-only storage-pool + snapshot JSON (Genesis's window
#                     into host capacity: lvs data%/metadata%, VG free, snapshots)
#   sent-log --since <epoch> — read-only JSON lines of the alerts the guardian
#                     delivered to Telegram since <epoch>, for the container to
#                     record in its message history
#   set-timezone <IANA> — set the host clock's zone, then the container's, to
#                     the install's zone (JSON result; host jobs then follow
#                     local time, as on a fresh install)
#   host-profile    — read-only host body-schema JSON (meminfo/nproc/kernel,
#                     storage pool, incus version + container limits.*) for the
#                     container's infra_profile host plane
#   cc-tmp-apply    — attach ~/.genesis/cc-tmp to its dedicated incus volume IF
#                     no CC session is live (idempotent; JSON result token)
#   bundle-status   — read-only offline repo-bundle archive JSON (host-only
#                     archived `git bundle` copies + newest stamp; F.4 lifeline)
#   provision-status          — read-only Proxmox host capacity (audit token)
#   provision-grow-disk <disk> <GiB> — EXECUTE a pre-approved VM disk grow +
#                     absorb (execute-only: NO Telegram gate; caller approves)
#   provision-grow-memory <MiB>      — EXECUTE a pre-approved VM memory grow
#   provision-disk-limits <disk> <k=v,...> — EXECUTE a pre-approved IO limit
#                     change on one VM disk (only the named keys change)
#   provision-vzdump          — EXECUTE a pre-approved backup START (two-phase:
#                     launches vzdump, ledgers at start, returns the UPID)
#   provision-vzdump-status [UPID]   — verify probe for a started backup (no
#                     arg = resume latest in-flight; flips ledger + rotates)
#   storage-expand            — absorb an already-grown disk into the storage
#                     pool (LVM-thin: pvresize; btrfs-on-LVM: + lvextend/resize)
#   configure-provisioning <k=v ...> — land host provisioning config as a
#                     state-dir override (survives redeploys; no secrets)
#   reharden-key    — rewrite the guardian authorized_keys line to the canonical
#                     hardened options with a self-proving from= (dead-man's-
#                     switch restores the previous file unless a fresh
#                     connection confirms the rewrite works)
#   ping            — liveness check
#
# SSH authorized_keys entry (replace CONTAINER_IP with the container's
# host-facing source IP — install_guardian.sh derives and installs this):
#   from="CONTAINER_IP",command="~/.local/bin/guardian-gateway.sh",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty ssh-ed25519 ...
#
# This restricts Genesis to a fixed set of verbs on the host. Treat that as a
# ROBUSTNESS boundary (a buggy or rogue command can't run arbitrary host ops),
# NOT a security boundary against a *compromised* container. The `redeploy` verb
# by design installs guardian code the container supplies, which the host then
# runs as a passwordless-sudo user — so a compromised container can reach host
# root through it. The sha256 on redeploy verifies TRANSFER INTEGRITY (the
# container supplies that hash too), not PROVENANCE. Container compromise should
# be treated as host compromise; the per-verb validation bounds blast radius from
# bugs and mistakes, not from a hostile container. (Closing that gap would take a
# host-side signature against a key the container does not hold — a deliberate
# posture upgrade, not claimed here.)

set -euo pipefail

# Resolve HOME when unset: stripped-env/systemd/sandbox invocations can leave
# HOME unset, which under `set -u` aborts at the first ${HOME} use. Fall back
# to the passwd entry for the current uid (same source Path.home() uses); fail
# closed if unresolvable. See CC memory sandbox_shell_no_home.
if [ -z "${HOME:-}" ]; then
    HOME="$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6)" || HOME=""
    [ -n "$HOME" ] || { echo "ERROR: HOME is unset and could not be resolved from passwd." >&2; exit 1; }
    export HOME
fi

# Honor the GUARDIAN_STATE_DIR override (the same env the guardian config reads,
# config.py) so the pause file the gateway writes lands where _gateway_pause_active
# looks. Default matches GuardianConfig.state_dir. (A guardian.yaml-only override
# with no env is a pre-existing gateway limitation shared by the status verb.)
STATE_DIR="${GUARDIAN_STATE_DIR:-${HOME}/.local/state/genesis-guardian}"

# Write the gateway pause file with a bounded TTL (arg = seconds ahead). The
# Guardian (check.py::_gateway_pause_active) stands down while this is present and
# unexpired, and IGNORES it once expires_at passes — so a deploy killed before
# `resume` runs self-heals rather than muting the watchdog. The cap mirrors the
# guardian's gateway_pause_max_ahead_s (3600). Distinct from the container-side
# ~/.genesis/paused.json (the shared runtime kill switch).
_write_gateway_pause() {
    local ttl="$1"
    mkdir -p "$STATE_DIR"
    local now_epoch expires_epoch now_iso expires_iso
    now_epoch=$(date -u +%s)
    expires_epoch=$((now_epoch + ttl))
    now_iso=$(date -u -d "@${now_epoch}" +%Y-%m-%dT%H:%M:%SZ)
    expires_iso=$(date -u -d "@${expires_epoch}" +%Y-%m-%dT%H:%M:%SZ)
    # Atomic write (temp + mv): a guardian read racing the write must never see
    # truncated JSON. The fail direction is already safe (ValueError -> not
    # paused), but a torn read at deploy start could still cost one tick.
    local tmp="$STATE_DIR/paused.json.tmp.$$"
    printf '{"paused": true, "reason": "deploy", "since": "%s", "expires_at": "%s"}' \
        "$now_iso" "$expires_iso" > "$tmp"
    mv -f "$tmp" "$STATE_DIR/paused.json"
    printf '{"ok": true, "action": "pause", "expires_at": "%s"}\n' "$expires_iso"
}

case "${SSH_ORIGINAL_COMMAND:-}" in
    restart-timer)
        systemctl --user restart genesis-guardian.timer
        echo '{"ok": true, "action": "restart-timer"}'
        ;;
    pause)
        _write_gateway_pause 1800
        ;;
    pause\ *)
        # pause <ttl_seconds> — deploy sets a generous TTL; EXIT-trap resume ends
        # it early on success. Validate strictly (mirrors the redeploy arg guard).
        _PAUSE_TTL="${SSH_ORIGINAL_COMMAND#pause }"
        case "$_PAUSE_TTL" in
            ''|*[!0-9]*)
                echo '{"ok": false, "action": "pause", "error": "invalid ttl (want positive integer seconds)"}' >&2
                exit 1
                ;;
        esac
        # Reject oversized magnitudes BEFORE base-10 conversion. Bash arithmetic
        # uses fixed-width integers with NO overflow check, so a value beyond
        # 64-bit (e.g. `pause 18446744073709551617`) silently WRAPS into the
        # accepted range and reports success. Max valid is 3600 (4 digits): strip
        # leading zeros, then reject anything longer than 4 digits — the numeric
        # range check below catches 4-digit overshoot (e.g. 3601).
        _TTL_MAG="${_PAUSE_TTL#"${_PAUSE_TTL%%[!0]*}"}"
        [ -z "$_TTL_MAG" ] && _TTL_MAG=0
        if [ "${#_TTL_MAG}" -gt 4 ]; then
            echo '{"ok": false, "action": "pause", "error": "ttl out of range (1-3600)"}' >&2
            exit 1
        fi
        # Force base-10: a leading-zero value (e.g. 0888) would be read as octal
        # by bash arithmetic and abort under set -e.
        _PAUSE_TTL=$((10#$_PAUSE_TTL))
        if [ "$_PAUSE_TTL" -lt 1 ] || [ "$_PAUSE_TTL" -gt 3600 ]; then
            echo '{"ok": false, "action": "pause", "error": "ttl out of range (1-3600)"}' >&2
            exit 1
        fi
        _write_gateway_pause "$_PAUSE_TTL"
        ;;
    resume)
        rm -f "$STATE_DIR/paused.json"
        echo '{"ok": true, "action": "resume"}'
        ;;
    status)
        cat "$STATE_DIR/state.json" 2>/dev/null || echo '{"current_state": "unknown"}'
        ;;
    canary-status)
        # Read-only: the recovery brain's CC auth canary (cc_canary.json, written by
        # the guardian's check tick) and the times of the changes that can break CC
        # auth: the guardian's own deployed_at; the newest ctime over every symlink
        # hop of the binary the canary recorded running, and its resolved target (so
        # a relinked or upgraded binary counts, and an unrecorded or vanished one is
        # null, never this PATH's `claude`) and that path's file identity now (so a
        # symlinked directory or a renamed version directory counts); and the
        # synced token file's ctime and
        # presence (stat only, never read). A caller judges the canary fresh only if
        # it ran after all of them. Never runs the canary.
        # System python3 in isolated mode (-I: no cwd or PYTHON* on sys.path), like
        # `version`, so no venv and no source-skew guard; regular files under 64 KiB
        # only, so a FIFO or a huge file cannot hang or bloat it; a missing,
        # malformed or non-finite file reads as null and the output is always one
        # strict JSON object. STATE_DIR comes in through the environment.
        GENESIS_SD="$STATE_DIR" timeout 10 python3 -I -c 'import datetime,json,os,stat
sd=os.environ["GENESIS_SD"]
def load(n):
    p=os.path.join(sd,n)
    try:
        st=os.stat(p)
        if not stat.S_ISREG(st.st_mode) or st.st_size>65536:
            return None
        with open(p) as f:
            d=json.load(f)
        return d if isinstance(d,dict) else None
    except Exception:
        return None
def iso(t):
    return datetime.datetime.fromtimestamp(t,datetime.timezone.utc).isoformat()
def ctime(p):
    try:
        return iso(os.stat(p).st_ctime) if p else None
    except Exception:
        return None
def chain(p):
    try:
        if not isinstance(p,str) or not os.path.isabs(p):
            return None
        ts=[os.stat(p).st_ctime]
        for _ in range(40):
            st=os.lstat(p); ts.append(st.st_ctime)
            if not stat.S_ISLNK(st.st_mode):
                return iso(max(ts))
            p=os.path.join(os.path.dirname(p),os.readlink(p))
        return None
    except Exception:
        return None
def ident(p):
    try:
        if not isinstance(p,str) or not os.path.isabs(p):
            return None
        st=os.stat(p)
        return [os.path.realpath(p),st.st_dev,st.st_ino]
    except Exception:
        return None
c=load("cc_canary.json"); d=load("deploy_state.json") or {}
at=d.get("deployed_at")
tok=os.path.join(sd,"shared","guardian","cc_oauth_token.env")
out={"ok":True,"action":"canary-status","canary":c,
 "guardian_deployed_at":at if isinstance(at,str) else None,
 "cc_binary_changed_at":chain(c.get("cc_binary") if c else None),
 "cc_binary_id":ident(c.get("cc_binary") if c else None),
 "cc_token_changed_at":ctime(tok),
 "cc_token_present":os.path.isfile(tok)}
try:
    print(json.dumps(out,allow_nan=False))
except ValueError:
    out["canary"]=None
    print(json.dumps(out))'
        ;;
    paused)
        # Read-only: report whether an UNEXPIRED gateway pause is currently active,
        # so a deploy can avoid clobbering a pause it did not create. Mirrors the
        # guardian's own check.py::_gateway_pause_active — present + paused is the
        # literal boolean true + expires_at in the future. Fail-safe: a missing,
        # malformed, or expired file reads as NOT paused (single-line python, like
        # the version verb, to avoid case-body indentation errors).
        # Fully mirror check.py::_gateway_pause_active: paused is literal true, and
        # now < expires_at <= now + 3600 (max_ahead — a far-future pause is IGNORED,
        # so it never mutes monitoring; 3600 matches this gateway's own TTL cap and
        # the guardian's default gateway_pause_max_ahead_s). A naive timestamp is
        # coerced to UTC (as check.py does) so the compare can't raise.
        _PAUSED_STATE=$(python3 -c "import json,datetime as dt;d=json.load(open('$STATE_DIR/paused.json'));e=d.get('expires_at');now=dt.datetime.now(dt.timezone.utc);x=(dt.datetime.fromisoformat(e.replace('Z','+00:00')) if e else None);x=(x.replace(tzinfo=dt.timezone.utc) if (x and x.tzinfo is None) else x);print('true' if (d.get('paused') is True and x is not None and now<x<=now+dt.timedelta(seconds=3600)) else 'false')" 2>/dev/null || echo false)
        printf '{"paused": %s}\n' "$_PAUSED_STATE"
        ;;
    reset-state)
        # Reset Guardian state to HEALTHY when stuck in confirmed_dead/recovering/recovered.
        # Safety: refuses to reset from active investigation states (healthy, confirming, surveying).
        STATE_FILE="$STATE_DIR/state.json"
        if [ ! -f "$STATE_FILE" ]; then
            echo '{"ok": false, "error": "no state file"}' >&2
            exit 1
        fi
        # A Guardian check saves this file when it ends, so one running now (or
        # starting during the reset) would undo it. Stop the timer for the
        # reset (the EXIT trap starts it again, only if this run stopped it: a
        # timer someone stopped on purpose stays stopped), then refuse while a
        # check is still running: a running oneshot reads "activating".
        # A systemd answer that cannot be read refuses (a plain failure, which
        # the watchdog escalates): an error is never taken to mean "not running".
        _TIMER_STOPPED=0
        trap 'if [ "$_TIMER_STOPPED" = 1 ]; then systemctl --user start genesis-guardian.timer 2>/dev/null || echo "reset-state: could not restart genesis-guardian.timer" >&2; fi' EXIT
        _TIMER_RC=0
        systemctl --user is-active --quiet genesis-guardian.timer 2>/dev/null || _TIMER_RC=$?
        case "$_TIMER_RC" in
            0)
                if ! systemctl --user stop genesis-guardian.timer 2>/dev/null; then
                    echo '{"ok": false, "busy": true, "error": "could not stop the Guardian timer; try again"}' >&2
                    exit 1
                fi
                _TIMER_STOPPED=1
                ;;
            3|4) ;;  # inactive, or no such unit: nothing to stop
            *)
                echo '{"ok": false, "error": "could not read the Guardian timer state"}' >&2
                exit 1
                ;;
        esac
        _GUARDIAN_UNIT_RC=0
        _GUARDIAN_UNIT_STATE=$(systemctl --user show -p ActiveState --value genesis-guardian.service 2>/dev/null) || _GUARDIAN_UNIT_RC=$?
        case "$_GUARDIAN_UNIT_RC:$_GUARDIAN_UNIT_STATE" in
            0:inactive|0:failed) ;;
            0:activating|0:active|0:reloading|0:deactivating)
                echo '{"ok": false, "busy": true, "error": "a Guardian check is running; try again when it ends"}' >&2
                exit 1
                ;;
            *)
                echo '{"ok": false, "error": "could not read the Guardian check state"}' >&2
                exit 1
                ;;
        esac
        # An owner approval question open, or the owner's Deny for this outage,
        # keeps the Guardian in confirmed_dead on purpose. Judged here, with no
        # check able to run, so a question opened after the caller read the
        # status is never wiped (the writer below re-checks the same predicate:
        # keep the two in step). Exit 10 = held, 0 = not held; any other exit
        # (an exception, a kill, no interpreter) is unreadable, never "not held".
        _HELD_RC=0
        python3 -c 'import json, sys
d = json.load(open(sys.argv[1]))
den = d.get("denied_incident")
sys.exit(10 if d.get("open_gate") or (den and den == d.get("first_failure_at")) else 0)' "$STATE_FILE" 2>/dev/null || _HELD_RC=$?
        case "$_HELD_RC" in
            0) ;;
            10)
                echo '{"ok": false, "held": true, "error": "an owner approval question or Deny holds this outage"}' >&2
                exit 1
                ;;
            *)
                echo '{"ok": false, "error": "could not read the Guardian state file"}' >&2
                exit 1
                ;;
        esac
        CURRENT=$(python3 -c "import json; print(json.load(open('$STATE_FILE')).get('current_state','unknown'))" 2>/dev/null || echo "unknown")
        case "$CURRENT" in
            confirmed_dead|recovering|recovered)
                # Read-modify-write with atomic rename (matches state_machine.py save_state)
                python3 << PYEOF
import json, os, sys, tempfile
from datetime import datetime, timezone
sf = "$STATE_FILE"
with open(sf) as f:
    d = json.load(f)
den = d.get("denied_incident")
if d.get("open_gate") or (den and den == d.get("first_failure_at")):
    # Judged again from the data this process rewrites: never write over a hold
    # (same predicate as the hold check above).
    print(json.dumps({"ok": False, "held": True,
                      "error": "an owner approval question or Deny holds this outage"}),
          file=sys.stderr)
    sys.exit(10)
prev = d.get("current_state", "unknown")
now = datetime.now(timezone.utc).isoformat()
d.update(current_state="healthy", consecutive_failures=0, recheck_count=0,
         first_failure_at=None, recovery_attempts=0, last_healthy_at=now,
         last_check_at=now, auto_reset_count=0, dialogue_sent_at=None,
         dialogue_eta_s=0, dialogue_action=None, cc_unavailable_since=None,
         last_cc_unavailable_alert_at=None, io_triage_attempts=0,
         sentinel_state="",
         # An owner approval question and a Deny belong to the outage being
         # reset; they end with it.
         open_gate=None, denied_incident=None, denied_signals=None)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(sf), suffix=".tmp")
try:
    os.write(fd, json.dumps(d, indent=2).encode())
    os.fsync(fd)
finally:
    os.close(fd)
os.rename(tmp, sf)
print(json.dumps({"ok": True, "action": "reset-state", "previous_state": prev}))
PYEOF
                ;;
            *)
                printf '{"ok": false, "error": "state is %s, not stuck"}\n' "$CURRENT" >&2
                exit 1
                ;;
        esac
        ;;
    version)
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        CC_VER=$(claude --version 2>/dev/null || echo "unavailable")
        NODE_VER=$(node --version 2>/dev/null || echo "unavailable")
        CODE_VER=$(cd "$INSTALL_DIR" && git rev-parse --short HEAD 2>/dev/null || echo "unknown")
        CODE_DATE=$(cd "$INSTALL_DIR" && git log -1 --format=%ci 2>/dev/null || echo "unknown")
        # Read deployed_commit AND the F.0 tree_sha256 in ONE python3 spawn —
        # `version` runs every 5-min awareness tick, so keep spawns off the hot
        # path (host OOM history). Line 1 = commit, line 2 = tree sha ("" legacy).
        _DEPLOY_INFO=$(python3 -c "import json; d=json.load(open('$STATE_DIR/deploy_state.json')); print(d.get('deployed_commit','unknown')); print(d.get('tree_sha256',''))" 2>/dev/null || printf 'unknown\n\n')
        DEPLOYED=$(printf '%s\n' "$_DEPLOY_INFO" | sed -n '1p')
        DEPLOYED_TREE_SHA=$(printf '%s\n' "$_DEPLOY_INFO" | sed -n '2p')
        [ -n "$DEPLOYED" ] || DEPLOYED="unknown"
        # sha256 of the DEPLOYED gateway script — lets the container detect a
        # stale/frozen gateway whose self-update silently failed (the install-dir
        # code can be current while ~/.local/bin/guardian-gateway.sh lags).
        GW_SHA=$(sha256sum "$HOME/.local/bin/guardian-gateway.sh" 2>/dev/null | cut -d' ' -f1 || echo "unknown")
        [ -n "$GW_SHA" ] || GW_SHA="unknown"
        # --- authorized_keys hardening indicators (consumed by the container's
        # _check_authkey_hardening reconciler; healed via `reharden-key`).
        # Least disclosure: booleans + sha256 hashes only — never the raw key
        # blob, the stored from= literal, or the observed source address.
        AK_NO_PTY=false; AK_HAS_FROM=false; AK_FROM_MATCHES=false
        AK_OPTS_HASH=""; AK_SRC_HASH=""
        AK_SRC=$(printf '%s' "${SSH_CONNECTION:-}" | awk '{print $1}')
        if [ -n "$AK_SRC" ]; then
            AK_SRC_HASH=$(printf '%s' "$AK_SRC" | sha256sum | cut -d' ' -f1)
        fi
        AK_LINE=$(grep -F "genesis-guardian-control" "$HOME/.ssh/authorized_keys" 2>/dev/null | head -1 || true)
        if [ -n "$AK_LINE" ]; then
            # Options = the line minus the keytype/blob/comment tail. The
            # keytype anchor is robust against options containing spaces.
            AK_KEYPART=$(printf '%s\n' "$AK_LINE" | grep -oE '(ssh|ecdsa|sk)-[A-Za-z0-9@.-]+ [A-Za-z0-9+/=]+( .*)?$' || true)
            AK_OPTS="${AK_LINE%"$AK_KEYPART"}"
            AK_OPTS="${AK_OPTS% }"
            case ",$AK_OPTS," in *,no-pty,*) AK_NO_PTY=true;; esac
            if [ -n "$AK_OPTS" ]; then
                AK_OPTS_HASH=$(printf '%s' "$AK_OPTS" | tr ',' '\n' | sort | sha256sum | cut -d' ' -f1)
            fi
            AK_FROM=$(printf '%s\n' "$AK_OPTS" | grep -oE 'from="[^"]*"' | head -1 | sed 's/^from="//;s/"$//' || true)
            if [ -n "$AK_FROM" ]; then
                AK_HAS_FROM=true
                if [ -n "$AK_SRC" ]; then
                    # sshd-style match: comma-separated fnmatch patterns.
                    # Negated (!) patterns are skipped — never report an
                    # operator's manual negation as a mismatch to "fix".
                    IFS=',' read -ra _AK_PATS <<< "$AK_FROM"
                    for _pat in "${_AK_PATS[@]}"; do
                        case "$_pat" in "!"*) continue;; esac
                        # shellcheck disable=SC2254  # glob match is the point (sshd fnmatch semantics)
                        case "$AK_SRC" in $_pat) AK_FROM_MATCHES=true; break;; esac
                    done
                fi
            fi
        fi
        # --- CC recovery-brain auth-health indicators (consumed by the
        # container's _check_cc_auth reconciler). Least disclosure: emit ONLY
        # loggedIn (tri-state), token presence, and age — NEVER token material,
        # and NEVER the account email/orgId that `claude auth status` also prints.
        # cc_logged_in is a JSON literal true/false/null (null = auth status
        # unavailable/unparseable, so an old CC or a transient failure never
        # false-alarms the reconciler).
        #
        # The loggedIn probe spawns `claude` (~1s, ~290MB transient RSS, no MCP),
        # and `version` runs on EVERY 5-min awareness tick — so cache it host-side
        # with a 1h TTL to keep that spawn off the hot path (host OOM history).
        # loggedIn here is an early-warning SIGNAL, not an incident-time decision
        # (the diagnosis path probes fresh, uncached), so ≤1h staleness is fine.
        # Token presence/age are cheap stats → per-tick, uncached.
        CC_NOW_EPOCH=$(date +%s)
        CC_LOGGED_IN=null
        CC_PROBE_CACHE="$STATE_DIR/cc_auth_probe.json"
        CC_PROBE_TTL=3600
        CC_PROBE_FRESH=false
        if [ -f "$CC_PROBE_CACHE" ]; then
            CC_CACHED=$(python3 -c '
import sys, json
try:
    d = json.load(open(sys.argv[1]))
    ts = int(d.get("checked_at", 0)); li = d.get("logged_in")
    now = int(sys.argv[2]); ttl = int(sys.argv[3])
    if 0 <= now - ts <= ttl and li in ("true", "false", "null"):
        print(li)
except Exception:
    pass
' "$CC_PROBE_CACHE" "$CC_NOW_EPOCH" "$CC_PROBE_TTL" 2>/dev/null || true)
            if [ -n "$CC_CACHED" ]; then CC_LOGGED_IN="$CC_CACHED"; CC_PROBE_FRESH=true; fi
        fi
        if [ "$CC_PROBE_FRESH" = false ]; then
            # timeout 15: node startup + a network round-trip, bounded so the
            # version verb can't hang the awareness tick on a wedged claude.
            CC_AUTH_JSON=$(timeout 15 claude auth status --json 2>/dev/null || true)
            if [ -n "$CC_AUTH_JSON" ]; then
                CC_LOGGED_IN=$(printf '%s' "$CC_AUTH_JSON" | python3 -c '
import sys, json
try:
    v = json.load(sys.stdin).get("loggedIn")
    print("true" if v is True else "false" if v is False else "null")
except Exception:
    print("null")
' 2>/dev/null || echo null)
            fi
            [ -n "$CC_LOGGED_IN" ] || CC_LOGGED_IN=null
            # Cache best-effort; a write failure just means we re-probe next tick.
            # We DELIBERATELY cache `null` too: the cache exists to bound the
            # ~290MB claude spawn on this OOM-history host, and a broken/hung
            # claude returns null every time — caching it keeps that at 1/hr
            # instead of 1/tick. The cost is ≤1h latency to notice a recovered
            # login (an early-warning signal only; the diagnosis path always
            # probes fresh at incident time), which is an acceptable trade.
            mkdir -p "$STATE_DIR" 2>/dev/null || true
            if printf '{"logged_in": "%s", "checked_at": %s}\n' "$CC_LOGGED_IN" "$CC_NOW_EPOCH" \
                    > "$CC_PROBE_CACHE.tmp" 2>/dev/null; then
                mv "$CC_PROBE_CACHE.tmp" "$CC_PROBE_CACHE" 2>/dev/null || true
            fi
        fi
        # Synced setup-token fallback: presence + age (from the shared mount the
        # credential-bridge writes to). Age drives a pre-expiry warning; -1 =
        # unknown. Never read or emit the token value itself.
        CC_TOKEN_FILE="$STATE_DIR/shared/guardian/cc_oauth_token.env"
        CC_TOKEN_PRESENT=false
        CC_TOKEN_AGE_DAYS=-1
        if [ -f "$CC_TOKEN_FILE" ]; then
            if grep -qE '^CLAUDE_CODE_OAUTH_TOKEN=.+' "$CC_TOKEN_FILE" 2>/dev/null; then
                CC_TOKEN_PRESENT=true
            fi
            CC_TOKEN_CREATED=$(grep '^GENESIS_CC_TOKEN_CREATED_AT=' "$CC_TOKEN_FILE" 2>/dev/null \
                | head -1 | cut -d= -f2- | tr -d '"' || true)
            if printf '%s' "$CC_TOKEN_CREATED" | grep -qE '^[0-9]+$'; then
                # 10# forces base-10: a corrupt leading-zero created_at (e.g.
                # 08…) would otherwise be read as octal → arithmetic error.
                CC_TOKEN_AGE_DAYS=$(( (CC_NOW_EPOCH - 10#$CC_TOKEN_CREATED) / 86400 ))
                # A future-dated created_at (clock skew / bad write) → clamp to 0,
                # never a negative that the reconciler would misread as unknown.
                if [ "$CC_TOKEN_AGE_DAYS" -lt 0 ]; then CC_TOKEN_AGE_DAYS=0; fi
            else
                CC_MTIME=$(stat -c %Y "$CC_TOKEN_FILE" 2>/dev/null || echo "")
                if printf '%s' "$CC_MTIME" | grep -qE '^[0-9]+$'; then
                    CC_TOKEN_AGE_DAYS=$(( (CC_NOW_EPOCH - 10#$CC_MTIME) / 86400 ))
                    if [ "$CC_TOKEN_AGE_DAYS" -lt 0 ]; then CC_TOKEN_AGE_DAYS=0; fi
                fi
            fi
        fi
        # --- systemd linger health (consumed by the container's _check_linger
        # host leg). Linger keeps this user's timers/services alive after logout;
        # if it is ever disabled the guardian's user timers die silently on the
        # next logout. Fail-safe: emit a JSON literal true/false/null — `null`
        # (NOT false) on any probe error, so a transient loginctl failure can
        # never false-alarm as "linger disabled". Only an explicit `Linger=no`
        # yields false. System-bus call (logind) — no PATH/login-shell dependence.
        HOST_LINGER=null
        _LINGER_RAW=$(loginctl show-user "$(id -un)" --property=Linger 2>/dev/null || true)
        case "$_LINGER_RAW" in
            Linger=yes) HOST_LINGER=true ;;
            Linger=no)  HOST_LINGER=false ;;
        esac
        # Surface the deployed tree_sha256 (F.0, read above) so the container can
        # tell a verified deploy from a legacy one, and advertise redeploy_verify
        # so a newer update.sh knows this gateway understands the sha-checked form.
        printf '{"cc_version": "%s", "node_version": "%s", "code_version": "%s", "code_date": "%s", "deployed_commit": "%s", "deployed_tree_sha256": "%s", "redeploy_verify": true, "gateway_sha": "%s", "authkey_no_pty": %s, "authkey_has_from": %s, "authkey_from_matches": %s, "authkey_observed_src_hash": "%s", "authkey_opts_hash": "%s", "cc_logged_in": %s, "cc_token_present": %s, "cc_token_age_days": %s, "host_linger": %s}\n' \
            "$CC_VER" "$NODE_VER" "$CODE_VER" "$CODE_DATE" "$DEPLOYED" "$DEPLOYED_TREE_SHA" "$GW_SHA" \
            "$AK_NO_PTY" "$AK_HAS_FROM" "$AK_FROM_MATCHES" "$AK_SRC_HASH" "$AK_OPTS_HASH" \
            "$CC_LOGGED_IN" "$CC_TOKEN_PRESENT" "$CC_TOKEN_AGE_DAYS" "$HOST_LINGER"
        ;;
    update)
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        if [ -d "$INSTALL_DIR/.git" ]; then
            cd "$INSTALL_DIR"
            OLD=$(git rev-parse --short HEAD 2>/dev/null || echo "unknown")
            # Discard CLAUDE.md before pull — it's a generated file that the
            # repo's version would overwrite with the wrong content (container
            # dev instructions vs Guardian diagnostic instructions). We
            # regenerate it from config/guardian-claude.md after every pull.
            # Clear skip-worktree first: legacy installs marked CLAUDE.md
            # --skip-worktree, which wedges `git pull` ("local changes would be
            # overwritten") the moment upstream touches the tracked CLAUDE.md.
            git update-index --no-skip-worktree CLAUDE.md 2>/dev/null || true
            git checkout -- CLAUDE.md >/dev/null 2>&1 || true
            # Stash remaining local config changes (container_ip, etc.)
            STASHED=0
            if ! git diff --quiet 2>/dev/null; then
                git stash --quiet >/dev/null 2>&1 && STASHED=1
            fi
            # NOTE: every git command in this verb redirects stdout to /dev/null.
            # The verb's contract is "JSON on stdout ONLY" (the container parses the
            # whole stdout with json.loads); git's diffstat / "Updating.."/ conflict
            # chatter on stdout would otherwise corrupt the response into a parse
            # failure (a successful update misread as {"ok": false}).
            if git pull --ff-only >/dev/null 2>&1; then
                # Restore local config changes
                CONFIG_RESET=0
                if [ "$STASHED" -eq 1 ]; then
                    if ! git stash pop --quiet >/dev/null 2>&1; then
                        # Conflict applying local config onto the freshly pulled
                        # tree. Reset the worktree to a clean post-pull state so the
                        # gateway stays functional, but DO NOT `git stash drop` — the
                        # local config (container_ip, etc.) stays recoverable via
                        # `git stash list`. Dropping it here silently destroyed the
                        # operator's config (the bug this fixes). Stashes may
                        # accumulate across repeated conflicts — that is benign and
                        # recoverable, unlike silent loss.
                        git reset --hard --quiet HEAD >/dev/null 2>&1 || git checkout -- . >/dev/null 2>&1 || true
                        CONFIG_RESET=1
                    fi
                fi
                # Self-update FIRST (before any best-effort step): copy the freshly
                # pulled gateway to ~/.local/bin so nothing below can leave the
                # deployed gateway stale. Atomic rename is safe mid-execution —
                # Linux preserves the old inode for this running process's fd.
                # Guarded so `set -e` can't abort the whole update if it fails.
                if [ -f "$INSTALL_DIR/scripts/guardian-gateway.sh" ]; then
                    cp "$INSTALL_DIR/scripts/guardian-gateway.sh" "$HOME/.local/bin/guardian-gateway.sh.new" \
                        && chmod +x "$HOME/.local/bin/guardian-gateway.sh.new" \
                        && mv "$HOME/.local/bin/guardian-gateway.sh.new" "$HOME/.local/bin/guardian-gateway.sh" \
                        || true
                fi
                # Regenerate Guardian CLAUDE.md from template (never use repo
                # version). Shared host/container facts live in the user-level
                # ~/.claude/CLAUDE.md (D16), so nothing is appended here.
                if [ -f "$INSTALL_DIR/config/guardian-claude.md" ]; then
                    cp "$INSTALL_DIR/config/guardian-claude.md" "$INSTALL_DIR/CLAUDE.md" || true
                fi
                # --- BEST-EFFORT host tuning below: every command is guarded so a
                # sudo/tee/cp failure can NEVER abort the update or suppress the
                # success JSON (Bug A — froze the deployed gateway for ~2 months
                # on a passwordless-sudo host where an unguarded sudo tee failed). ---
                # Update systemd units from repo (picks up MemoryMax, OOMScoreAdjust, etc.)
                SYSTEMD_DIR="$HOME/.config/systemd/user"
                mkdir -p "$SYSTEMD_DIR"
                for unit in genesis-guardian.service genesis-guardian.timer \
                            genesis-guardian-watchman.service genesis-guardian-watchman.timer; do
                    if [ -f "$INSTALL_DIR/config/$unit" ]; then
                        cp "$INSTALL_DIR/config/$unit" "$SYSTEMD_DIR/$unit" || true
                    fi
                done
                systemctl --user daemon-reload 2>/dev/null || true
                # Refresh host sysctl/udev configs (I/O tuning, BFQ scheduler)
                if sudo -n true 2>/dev/null; then
                    if [ -f "$INSTALL_DIR/config/60-ioscheduler.rules" ]; then
                        sudo cp "$INSTALL_DIR/config/60-ioscheduler.rules" /etc/udev/rules.d/ 2>/dev/null || true
                        sudo udevadm control --reload-rules 2>/dev/null || true
                        # reload alone only refreshes the rules DB; trigger re-applies
                        # the scheduler rule to already-present block devices (scoped to
                        # block so a live host's network/other udev isn't re-triggered).
                        sudo udevadm trigger --subsystem-match=block 2>/dev/null || true
                    fi
                    # Regenerate I/O sysctl from canonical values
                    sudo tee /etc/sysctl.d/99-genesis-io-tuning.conf > /dev/null 2>&1 << 'IOSYSCTL' || true
vm.swappiness = 10
vm.dirty_ratio = 10
vm.dirty_background_ratio = 3
vm.vfs_cache_pressure = 50
IOSYSCTL
                    # Regenerate OOM sysctl (same formula as install_guardian.sh Step 9).
                    # Guard the arithmetic: empty/odd /proc/meminfo would make
                    # $(( _HOST_RAM_KB / 100 )) a syntax error that aborts under set -e.
                    _HOST_RAM_KB=$(grep MemTotal /proc/meminfo 2>/dev/null | awk '{print $2}' || echo "")
                    if [ -n "$_HOST_RAM_KB" ]; then
                        _MIN_FREE=$(( _HOST_RAM_KB / 100 ))
                        # if-form (not `[ ] && x`): clearer + avoids any set -e
                        # ambiguity when the clamp condition is false.
                        if [ "$_MIN_FREE" -lt 131072 ]; then _MIN_FREE=131072; fi
                        if [ "$_MIN_FREE" -gt 1048576 ]; then _MIN_FREE=1048576; fi
                        sudo tee /etc/sysctl.d/99-genesis-oom-tuning.conf > /dev/null 2>&1 << OOMSYSCTL || true
vm.min_free_kbytes = $_MIN_FREE
vm.watermark_scale_factor = 50
vm.oom_kill_allocating_task = 1
OOMSYSCTL
                    fi
                    sudo sysctl --system > /dev/null 2>&1 || true
                fi
                # Restart timer so new check.py code takes effect immediately
                systemctl --user restart genesis-guardian.timer 2>/dev/null || true
                NEW=$(git rev-parse --short HEAD 2>/dev/null || echo "unknown")
                # Record the deployed commit so the watchdog's drift detection works
                # for pull-based installs (previously only `redeploy` wrote this →
                # drift detection silently skipped on a "unknown" deployed_commit).
                mkdir -p "$STATE_DIR"
                python3 << PYEOF 2>/dev/null || true
import json
from datetime import datetime, timezone
sf = "$STATE_DIR/deploy_state.json"
try:
    with open(sf) as f:
        d = json.load(f)
except Exception:
    d = {}
d["deployed_commit"] = "$NEW"
d["deployed_at"] = datetime.now(timezone.utc).isoformat()
with open(sf, "w") as f:
    json.dump(d, f, indent=2)
PYEOF
                if [ "$CONFIG_RESET" -eq 1 ]; then
                    printf '{"ok": true, "action": "update", "old": "%s", "new": "%s", "warning": "local config changes conflicted with the update and were preserved in git stash (recover with: git stash list); or re-run install_guardian.sh to regenerate"}\n' "$OLD" "$NEW"
                else
                    printf '{"ok": true, "action": "update", "old": "%s", "new": "%s"}\n' "$OLD" "$NEW"
                fi
            else
                [ "$STASHED" -eq 1 ] && git stash pop --quiet >/dev/null 2>&1 || true
                printf '{"ok": false, "action": "update", "error": "git pull failed"}\n' >&2
                exit 1
            fi
        else
            echo '{"ok": false, "action": "update", "error": "not a git repo"}' >&2
            exit 1
        fi
        ;;
    redeploy\ *)
        # Push-based redeploy: container sends a tar archive on stdin.
        # Usage: tar ... | ssh host "redeploy <commit_hash> [tar_sha256]"
        # The container is the source of truth — no git pull needed.
        #
        # F.0 tree-integrity: the ONLY gate here used to be tar's exit code, so
        # a truncated/corrupt stream (or an archive built with the wrong
        # pathspec) could overwrite a healthy install and record a good-looking
        # deploy_state — which every downstream drift check then trusts. Two
        # guards close that:
        #   1. When the optional 2nd arg (sha256 of the whole tar stream) is
        #      present, the stream is spooled and verified BEFORE the running
        #      guardian is disturbed (timer still up, no backup churn).
        #   2. A membership gate checks the tar CONTAINS the required files
        #      (tar -tf, also pre-extraction) on BOTH forms — catching a
        #      wrong-pathspec / partial archive.
        # These are ROBUSTNESS guards (they catch corruption/truncation/mistakes),
        # NOT provenance: the sha256 is container-supplied, so a compromised
        # container can ship attacker code with a matching hash. See the header
        # note — redeploy is container-ships-code-the-host-runs by design.
        # Older update.sh clients that send only <hash> still work (sha skipped).
        REDEPLOY_ARGS="${SSH_ORIGINAL_COMMAND#redeploy }"
        COMMIT_HASH="${REDEPLOY_ARGS%% *}"
        TREE_SHA=""
        if [ "$REDEPLOY_ARGS" != "$COMMIT_HASH" ]; then
            TREE_SHA="${REDEPLOY_ARGS#* }"
        fi
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        BACKUP_DIR="${STATE_DIR}/deploy-backup"

        # Validate commit hash (7-40 hex). Use bash [[ =~ ]] NOT `echo | grep`:
        # grep is line-oriented, so a multiline arg would pass on its first line
        # and pollute deployed_commit (the update-cc verb was hardened the same
        # way). [[ =~ ]] anchors against the WHOLE string.
        if ! [[ "$COMMIT_HASH" =~ ^[0-9a-f]{7,40}$ ]]; then
            echo '{"ok": false, "action": "redeploy", "error": "invalid commit hash"}' >&2
            exit 1
        fi
        # Validate the optional archive sha256 (exactly 64 hex when present)
        if [ -n "$TREE_SHA" ] && ! [[ "$TREE_SHA" =~ ^[0-9a-f]{64}$ ]]; then
            echo '{"ok": false, "action": "redeploy", "error": "invalid archive sha256"}' >&2
            exit 1
        fi

        # Spool the stdin tar to a temp file so we can (a) verify its sha256
        # before touching the running install and (b) extract deterministically.
        # Single-purpose process (one SSH command per invocation) → an EXIT trap
        # is the safe place to (1) always remove the spool AND (2) guarantee the
        # guardian timer comes back up if any post-stop step aborts under set -e
        # (a failed self-update/cp/write must never leave the guardian DOWN).
        mkdir -p "$STATE_DIR"
        SPOOL="$(mktemp "${STATE_DIR}/redeploy.XXXXXX.tar")"
        _TIMER_STOPPED=0
        # The restart is an if, not `[ ] && cmd`: under set -e a failing last
        # command of an && list inside an EXIT trap replaces the exit status.
        trap 'rm -f "$SPOOL" 2>/dev/null || true; if [ "$_TIMER_STOPPED" = 1 ]; then systemctl --user start genesis-guardian.timer 2>/dev/null || echo "redeploy: could not restart genesis-guardian.timer" >&2; fi' EXIT
        if ! cat > "$SPOOL"; then
            echo '{"ok": false, "action": "redeploy", "error": "failed to receive archive"}' >&2
            exit 1
        fi

        # Verify the stream sha256 BEFORE stopping the timer / taking a backup —
        # a bad transfer must not disturb the healthy running guardian at all.
        if [ -n "$TREE_SHA" ]; then
            ACTUAL_SHA="$(sha256sum "$SPOOL" | cut -d' ' -f1)"
            if [ "$ACTUAL_SHA" != "$TREE_SHA" ]; then
                echo '{"ok": false, "action": "redeploy", "error": "archive sha256 mismatch"}' >&2
                exit 1
            fi
        fi

        # Required-file gate — check the ARCHIVE CONTENTS (not the extracted
        # tree): the install is extracted as a MERGE onto the existing dir (so
        # host-specific config/guardian.yaml + secrets.env, which are NOT in the
        # archive, survive), which means a post-extract check would be masked by
        # stale files. Verifying membership in the tar catches an archive built
        # with the wrong pathspec, or a partial one that lost whole paths, and —
        # like the sha check — runs BEFORE the running guardian is disturbed.
        TAR_LIST="$(tar -tf "$SPOOL" 2>/dev/null || true)"
        REDEPLOY_TREE_OK=true
        # Whole-line membership via a PURE-BASH substring match — deliberately
        # NOT `printf '%s\n' "$TAR_LIST" | grep -qxF`. Under `set -o pipefail`,
        # grep -q short-circuits on a match and the writer (printf) then gets
        # SIGPIPE, so the pipeline exits non-zero and a PRESENT file reads as
        # missing — but only once the listing exceeds the ~64 KB pipe buffer
        # (a real archive's `tar -tf` is ~86 KB). Wrapping the list in newlines
        # and matching `\n<req>\n` as a substring has no subprocess, no pipe,
        # and no SIGPIPE, so it is correct at any size.
        _tar_wrapped=$'\n'"${TAR_LIST}"$'\n'
        for _req in src/genesis/guardian/check.py scripts/guardian-gateway.sh pyproject.toml; do
            case "$_tar_wrapped" in
                *$'\n'"$_req"$'\n'*) : ;;   # present
                *) REDEPLOY_TREE_OK=false; break ;;
            esac
        done
        if [ "$REDEPLOY_TREE_OK" != true ]; then
            echo '{"ok": false, "action": "redeploy", "error": "archive missing required files"}' >&2
            exit 1
        fi

        # Stop timer during extraction to prevent running on partial state.
        # From here on the EXIT trap guarantees the timer is restarted even if a
        # later best-effort step aborts under set -e.
        systemctl --user stop genesis-guardian.timer 2>/dev/null || true
        _TIMER_STOPPED=1

        # Backup current installation for rollback
        rm -rf "$BACKUP_DIR"
        if [ -d "$INSTALL_DIR/src" ]; then
            cp -a "$INSTALL_DIR" "$BACKUP_DIR"
        fi

        # Extract archive from the verified spool into install dir (merge — see
        # the required-file gate note above on why we don't wipe first).
        mkdir -p "$INSTALL_DIR"
        if ! tar -xf "$SPOOL" -C "$INSTALL_DIR" 2>/dev/null; then
            # Rollback on extraction failure
            if [ -d "$BACKUP_DIR" ]; then
                rm -rf "$INSTALL_DIR"
                mv "$BACKUP_DIR" "$INSTALL_DIR"
            fi
            # Restart timer with old code
            systemctl --user start genesis-guardian.timer 2>/dev/null || true
            echo '{"ok": false, "action": "redeploy", "error": "tar extraction failed"}' >&2
            exit 1
        fi

        # Self-update gateway script (atomic rename — safe mid-execution).
        # Best-effort: guarded so a failure here can't abort under set -e and
        # strand the guardian with its timer stopped (the sibling `update` verb
        # guards the identical lines the same way).
        if [ -f "$INSTALL_DIR/scripts/guardian-gateway.sh" ]; then
            cp "$INSTALL_DIR/scripts/guardian-gateway.sh" "$HOME/.local/bin/guardian-gateway.sh.new" \
                && chmod +x "$HOME/.local/bin/guardian-gateway.sh.new" \
                && mv "$HOME/.local/bin/guardian-gateway.sh.new" "$HOME/.local/bin/guardian-gateway.sh" \
                || true
        fi

        # Regenerate CLAUDE.md from template (never use repo version on host).
        # Shared host/container facts live in the user-level ~/.claude/CLAUDE.md
        # (D16), so nothing is appended here. Best-effort (see note above).
        if [ -f "$INSTALL_DIR/config/guardian-claude.md" ]; then
            cp "$INSTALL_DIR/config/guardian-claude.md" "$INSTALL_DIR/CLAUDE.md" || true
        fi

        # Refresh systemd units from the archived repo config (picks up
        # MemoryMax, OOMScoreAdjust, TimeoutStartSec, etc.) — mirrors the `update`
        # verb, which was the ONLY path that refreshed units, so push-redeploys
        # (the path update.sh actually uses) left host units frozen at install
        # time. Copy-if-present: an older client whose archive lacks the unit
        # files simply leaves the installed units untouched — the redeploy
        # required-file gate deliberately does NOT demand them (backward-compat).
        # Best-effort/guarded so a cp or daemon-reload failure can never abort the
        # redeploy under set -e and strand the Guardian with its timer stopped.
        SYSTEMD_DIR="$HOME/.config/systemd/user"
        mkdir -p "$SYSTEMD_DIR" 2>/dev/null || true
        for unit in genesis-guardian.service genesis-guardian.timer \
                    genesis-guardian-watchman.service genesis-guardian-watchman.timer; do
            if [ -f "$INSTALL_DIR/config/$unit" ]; then
                cp "$INSTALL_DIR/config/$unit" "$SYSTEMD_DIR/$unit" 2>/dev/null || true
            fi
        done
        systemctl --user daemon-reload 2>/dev/null || true

        # Record deployed commit + the verified tree sha (separate file —
        # state.json is overwritten by Guardian ticks). Values are passed via
        # the environment (not string-interpolated into the heredoc), and the
        # delimiter is quoted, so nothing in them can break out of the script —
        # defense in depth even though both are regex-validated above.
        # tree_sha256 is "" for a legacy no-sha deploy.
        mkdir -p "$STATE_DIR"
        GENESIS_COMMIT_HASH="$COMMIT_HASH" GENESIS_TREE_SHA="$TREE_SHA" GENESIS_SF="$STATE_DIR/deploy_state.json" \
            python3 << 'PYEOF'
import json
import os
from datetime import datetime, timezone
sf = os.environ["GENESIS_SF"]
commit = os.environ["GENESIS_COMMIT_HASH"]
tree_sha = os.environ.get("GENESIS_TREE_SHA", "")
d = {
    "deployed_commit": commit,
    "deployed_at": datetime.now(timezone.utc).isoformat(),
    "tree_sha256": tree_sha,
}
with open(sf, "w") as f:
    json.dump(d, f, indent=2)
print(json.dumps({
    "ok": True, "action": "redeploy", "commit": commit,
    "verified": bool(tree_sha),
}))
PYEOF

        # Restart timer so new code takes effect immediately
        systemctl --user restart genesis-guardian.timer 2>/dev/null || true
        _TIMER_STOPPED=0  # cleanly restarted — don't let the EXIT trap re-start

        # Host zram swap retrofit (E3): existing installs only ever receive
        # code via this verb — installer steps never re-run — so apply the
        # swap layer here. Runs AFTER the success JSON (this verb's stdout is
        # a parsed contract; all lib output goes to stderr), whole-block
        # best-effort so it can NEVER fail a redeploy, [ -f ] guarded for
        # transition-deploys from pre-E3 archives, and time-bounded
        # (`systemctl enable --now` could block on a wedged device; a stalled
        # redeploy SSH would stall update.sh — 60s is ~10x the observed apply
        # time and the block is best-effort by contract). The lib itself
        # degrades to a one-line skip on hosts that can't or shouldn't
        # (container vantage, no zram.ko, external zram, masked unit).
        if [ -f "$INSTALL_DIR/scripts/lib/host_swap.sh" ]; then
            timeout 60 bash -c \
                ". '$INSTALL_DIR/scripts/lib/host_swap.sh' && host_swap_apply" \
                1>&2 || true
        fi

        # cc-tmp blast-radius isolation: put the container's CC scratch dir on
        # its own size-capped storage volume. Same retrofit rationale as the
        # zram block above (installer steps never re-run — existing installs get
        # it here). Same best-effort/stderr-only/[ -f ]-guarded contract; 120s
        # because a volume create + several incus execs run. The lib resolves
        # the container from guardian.yaml and SKIPS when a CC session is live
        # (it will not attach over a running session, so this never disrupts an
        # in-flight session), converging on a later quiet apply.
        if [ -f "$INSTALL_DIR/scripts/lib/cc_tmp_volume.sh" ]; then
            timeout 120 bash -c \
                ". '$INSTALL_DIR/scripts/lib/cc_tmp_volume.sh' && cc_tmp_volume_apply" \
                1>&2 || true
        fi

        # Clean up backup on success
        rm -rf "$BACKUP_DIR"
        ;;
    update-cc\ *)
        # Controlled Claude Code version update on the host (WS-16).
        # Installs a single pinned version using the SAME npm that owns the
        # in-use `claude`, so the global prefix matches the binary that Guardian's
        # baked path (guardian.yaml, set by install_guardian.sh via
        # `command -v claude`) resolves — then verifies the result.
        VERSION="${SSH_ORIGINAL_COMMAND#update-cc }"
        # Strict allowlist on the arg: it is interpolated into a privileged
        # `npm install` under sudo, so accept ONLY a bare semver X.Y.Z
        # (anchored — mirrors the `redeploy` hash check above).
        # Whole-string anchor via bash regex — NOT `grep` (line-oriented: a
        # `1.2.3\n<payload>` would pass its `^…$`). SSH_ORIGINAL_COMMAND is
        # untrusted, so validate the entire value.
        if [[ ! "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
            echo '{"ok": false, "action": "update-cc", "error": "invalid version (expected X.Y.Z)"}' >&2
            exit 1
        fi
        # Resolve npm next to the in-use claude (fall back to PATH npm).
        CLAUDE_BIN="$(command -v claude 2>/dev/null || true)"
        if [ -n "$CLAUDE_BIN" ] && [ -x "$(dirname "$CLAUDE_BIN")/npm" ]; then
            NPM_BIN="$(dirname "$CLAUDE_BIN")/npm"
        else
            NPM_BIN="$(command -v npm 2>/dev/null || true)"
        fi
        if [ -z "$NPM_BIN" ]; then
            echo '{"ok": false, "action": "update-cc", "error": "npm not found"}' >&2
            exit 1
        fi
        if ! sudo -n true 2>/dev/null; then
            echo '{"ok": false, "action": "update-cc", "error": "passwordless sudo unavailable"}' >&2
            exit 1
        fi
        # Package name is hardcoded — never derived from input. PATH is passed
        # through sudo because npm is often nvm-managed (matches host-setup.sh).
        if ! sudo -n env "PATH=$PATH" "$NPM_BIN" install -g "@anthropic-ai/claude-code@${VERSION}" >/dev/null 2>&1; then
            echo '{"ok": false, "action": "update-cc", "error": "npm install failed"}' >&2
            exit 1
        fi
        # Verify: the in-use claude must now report exactly the requested version.
        INSTALLED="$(claude --version 2>/dev/null || echo unknown)"
        INSTALLED_VER="$(printf '%s' "$INSTALLED" | grep -oE '^[0-9]+\.[0-9]+\.[0-9]+' || true)"
        if [ "$INSTALLED_VER" != "$VERSION" ]; then
            printf '{"ok": false, "action": "update-cc", "error": "version mismatch after install", "requested": "%s", "installed": "%s"}\n' "$VERSION" "$INSTALLED" >&2
            exit 1
        fi
        # One-canonical-copy sweep — compact mirror of cc_shadow_scan in
        # scripts/lib/cc_version.sh (this script must stay hermetic; it is the
        # path that manages host CC when the install dir may be broken).
        # Runs ONLY after the verify above proved the resolved claude is at
        # the requested pin — the fail-safe: no proven-good copy, no removal.
        # Every host shadow incident to date was a USER-dir copy (nvm tree,
        # native installer symlink + version blobs), so this sweep is
        # user-dir-only — the gateway never sudo-removes files. Silent on
        # stdout (consumers parse the JSON line below); count in the JSON.
        SHADOWS_REMOVED=0
        CANON="$(readlink -f "$(command -v claude 2>/dev/null)" 2>/dev/null || true)"
        CANON_PKG=""
        case "$CANON" in
            */@anthropic-ai/claude-code/*)
                CANON_PKG="$(readlink -f "${CANON%%/@anthropic-ai/claude-code/*}/@anthropic-ai/claude-code" 2>/dev/null || true)"
                ;;
        esac
        if [ -n "$CANON" ] && [ "${CC_SHADOW_SCAN:-1}" != "0" ]; then
            for SHADOW in "$HOME"/.nvm/versions/node/*/bin/claude \
                          "$HOME/.local/bin/claude" \
                          "$HOME/.claude/local/claude" \
                          "$HOME/.npm-global/bin/claude"; do
                { [ -e "$SHADOW" ] || [ -L "$SHADOW" ]; } || continue
                [ "$(readlink -f "$SHADOW" 2>/dev/null)" = "$CANON" ] && continue
                T="$(readlink "$SHADOW" 2>/dev/null || true)"
                case "$T" in
                    *@anthropic-ai/claude-code*)
                        PKG="$(unset CDPATH; cd "$(dirname "$SHADOW")" 2>/dev/null && cd "$(dirname "$T")" 2>/dev/null && pwd || true)"
                        PKG="${PKG%%/@anthropic-ai/claude-code*}/@anthropic-ai/claude-code"
                        rm -f "$SHADOW"
                        case "$PKG" in
                            */@anthropic-ai/claude-code)
                                # Never rm the CANONICAL's package via a stale
                                # second link into it — the link alone goes.
                                if [ -d "$PKG" ] && [ "$(readlink -f "$PKG" 2>/dev/null)" != "$CANON_PKG" ]; then
                                    rm -rf "$PKG"
                                fi
                                ;;
                        esac
                        SHADOWS_REMOVED=$((SHADOWS_REMOVED + 1))
                        ;;
                    */.local/share/claude/*)
                        rm -f "$SHADOW"
                        SHADOWS_REMOVED=$((SHADOWS_REMOVED + 1))
                        ;;
                esac
            done
            # Native version blobs — unless the canonical IS a native install.
            case "$CANON" in
                "$HOME/.local/share/claude/"*) : ;;
                *)
                    if [ -d "$HOME/.local/share/claude/versions" ]; then
                        rm -rf "$HOME/.local/share/claude/versions"
                        SHADOWS_REMOVED=$((SHADOWS_REMOVED + 1))
                    fi
                    ;;
            esac
        fi
        printf '{"ok": true, "action": "update-cc", "version": "%s", "installed": "%s", "shadows_removed": %s}\n' "$VERSION" "$INSTALLED" "$SHADOWS_REMOVED"
        ;;
    update-node\ *)
        # Controlled Node.js major upgrade on the host (WS-16).
        # The host runs `claude -p` for Guardian's intelligent diagnosis/recovery,
        # and Claude Code only runs on the Node major its pin requires (e.g. CC
        # 2.1.198 needs node >=22). This installs a pinned major via NodeSource —
        # the SAME mechanism host-setup.sh uses — so the host stays runnable.
        # Mirrors `update-cc`: strict arg allowlist, passwordless-sudo guard, and
        # a post-install verify by `node --version` (never trust the apt exit
        # code — dpkg can "succeed" while leaving the old binary first on PATH).
        MAJOR="${SSH_ORIGINAL_COMMAND#update-node }"
        # Strict allowlist: interpolated into a privileged NodeSource URL + a
        # package-manager install under sudo, so accept ONLY a bare 1-2 digit
        # major. Whole-string bash regex, NOT `grep` (line-oriented: a
        # `22\n<payload>` would pass its `^…$`); SSH_ORIGINAL_COMMAND is untrusted.
        if [[ ! "$MAJOR" =~ ^[0-9]{1,2}$ ]]; then
            echo '{"ok": false, "action": "update-node", "error": "invalid major (expected NN)"}' >&2
            exit 1
        fi
        if ! sudo -n true 2>/dev/null; then
            echo '{"ok": false, "action": "update-node", "error": "passwordless sudo unavailable"}' >&2
            exit 1
        fi
        # Idempotent: already on the requested major → no-op.
        CUR_MAJOR="$(node --version 2>/dev/null | grep -oE '^v[0-9]+' | tr -d 'v' || true)"
        if [ "$CUR_MAJOR" = "$MAJOR" ]; then
            printf '{"ok": true, "action": "update-node", "major": "%s", "installed": "%s", "note": "already-current"}\n' \
                "$MAJOR" "$(node --version 2>/dev/null)"
            exit 0
        fi
        # Add the NodeSource repo for the requested major, then install. The URL
        # is built ONLY from the validated major — no injection surface.
        if command -v apt-get >/dev/null 2>&1; then
            if ! curl -fsSL "https://deb.nodesource.com/setup_${MAJOR}.x" | sudo -n -E bash - >/dev/null 2>&1; then
                echo '{"ok": false, "action": "update-node", "error": "nodesource repo setup failed"}' >&2
                exit 1
            fi
            # A distro `nodejs` (not from NodeSource — the state that stranded an
            # earlier host on Node 18) causes a dpkg conflict on install. If the
            # straight install fails, purge the distro package and retry once.
            # TRADEOFF: the purge is destructive — if the retry then fails (e.g.
            # transient NodeSource unavailability) the host is left with no node.
            # Bounded acceptable: host node is CC-only, and the failure is
            # reported (mismatch JSON) → update.sh records it as a degraded
            # subsystem rather than swallowing it.
            if ! sudo -n apt-get install -y nodejs >/dev/null 2>&1; then
                sudo -n apt-get remove -y nodejs libnode-dev >/dev/null 2>&1 || true
                sudo -n apt-get autoremove -y >/dev/null 2>&1 || true
                if ! sudo -n apt-get install -y nodejs >/dev/null 2>&1; then
                    echo '{"ok": false, "action": "update-node", "error": "apt install nodejs failed (dpkg conflict?)"}' >&2
                    exit 1
                fi
            fi
        elif command -v dnf >/dev/null 2>&1; then
            if ! curl -fsSL "https://rpm.nodesource.com/setup_${MAJOR}.x" | sudo -n bash - >/dev/null 2>&1; then
                echo '{"ok": false, "action": "update-node", "error": "nodesource repo setup failed"}' >&2
                exit 1
            fi
            if ! sudo -n dnf install -y nodejs >/dev/null 2>&1; then
                echo '{"ok": false, "action": "update-node", "error": "dnf install nodejs failed"}' >&2
                exit 1
            fi
        else
            echo '{"ok": false, "action": "update-node", "error": "no supported package manager (apt/dnf)"}' >&2
            exit 1
        fi
        # Verify by node major — NOT apt's exit code.
        hash -r 2>/dev/null || true
        NEW_MAJOR="$(node --version 2>/dev/null | grep -oE '^v[0-9]+' | tr -d 'v' || true)"
        if [ "$NEW_MAJOR" = "$MAJOR" ]; then
            printf '{"ok": true, "action": "update-node", "major": "%s", "installed": "%s"}\n' \
                "$MAJOR" "$(node --version 2>/dev/null)"
        else
            printf '{"ok": false, "action": "update-node", "error": "version mismatch after install", "requested": "%s", "installed": "%s"}\n' \
                "$MAJOR" "$(node --version 2>/dev/null || echo unknown)" >&2
            exit 1
        fi
        ;;
    test-approval)
        # E2E self-test of the keyword-reply approval gate. Sends a test
        # prompt and polls getUpdates for an APPROVE/DENY reply (~120s).
        # No recovery is performed. Timeout-guarded just above the self-test's
        # internal 120s budget so a hung poll can't wedge this SSH session.
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "test-approval", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
        GUARDIAN_SECRETS="$INSTALL_DIR/secrets.env" \
            timeout 130 "$VENV_PY" -m genesis.guardian --test-approval
        ;;
    test-alert)
        # Send one Telegram test alert through the guardian's own dispatcher and
        # print one JSON line ({"ok","action","sent","error"}). No recovery, and
        # never queued for later replay. Timeout above the alert channel's own
        # send budget so a hung send cannot wedge this SSH session.
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "test-alert", "sent": false, "error": "guardian venv not found"}' >&2
            exit 1
        fi
        # Skew guard (see sent-log): an old src tree has no --test-alert branch,
        # and the flag would fall through main()'s if-chain into run_check().
        if ! grep -q -- '--test-alert' "$INSTALL_DIR/src/genesis/guardian/__main__.py" 2>/dev/null; then
            echo '{"ok": false, "action": "test-alert", "sent": false, "error": "guardian src predates test-alert — run update to redeploy"}' >&2
            exit 1
        fi
        _TA_RC=0
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
        GUARDIAN_SECRETS="$INSTALL_DIR/secrets.env" \
            timeout 130 "$VENV_PY" -m genesis.guardian --test-alert || _TA_RC=$?
        # A timeout kills the CLI before it prints, so say so here. The send
        # may still have happened; it is reported unconfirmed, never retried.
        if [ "$_TA_RC" -eq 124 ]; then
            echo '{"ok": false, "action": "test-alert", "sent": false, "error": "timed out; delivery not confirmed"}'
        fi
        exit "$_TA_RC"
        ;;
    disk-status)
        # Read-only: print storage-pool + snapshot JSON. Genesis's programmatic
        # window into host capacity (thin-pool data%/metadata%, VG free extents,
        # guardian snapshot list). No mutation, no secrets needed.
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "disk-status", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
            timeout 30 "$VENV_PY" -m genesis.guardian --disk-status
        ;;
    ram-status)
        # Read-only: print the guardian's RAM view JSON (container cgroup +
        # host-VM axes + worst-of tier). Genesis's window onto the out-of-band
        # RAM alert. No mutation, no secrets, no sudo.
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "ram-status", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        # Skew guard (see host-profile): sync-gateway redeploys THIS script
        # independently of the src tree. An old checkout has no --ram-status
        # branch — the flag would fall through main()'s if-chain into run_check(),
        # i.e. a FULL guardian recovery cycle triggered by a routine read-only poll.
        if [ ! -f "$INSTALL_DIR/src/genesis/guardian/memory_watch.py" ]; then
            echo '{"ok": false, "action": "ram-status", "error": "guardian src predates ram-status — run update to redeploy"}' >&2
            exit 1
        fi
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
            timeout 30 "$VENV_PY" -m genesis.guardian --ram-status
        ;;
    sent-log\ --since\ *)
        # Read-only: print the alerts the guardian delivered to Telegram since
        # <since> (epoch seconds) as JSON lines, then a terminal ok line. The
        # container stores them so guardian alerts appear in conversation
        # history. No mutation, no secrets, no sudo.
        _SINCE="${SSH_ORIGINAL_COMMAND#sent-log --since }"
        # Strict shape BEFORE use: up to 10 integer digits, optional fraction of
        # up to 6. No sign, no exponent, no whitespace, nothing shell-active.
        # The digits are LISTED, not a range: a range like [0-9] follows the
        # locale's collation and admitted a non-ASCII digit under UTF-8.
        if ! [[ "$_SINCE" =~ ^[0123456789]{1,10}(\.[0123456789]{1,6})?$ ]]; then
            echo '{"ok": false, "action": "sent-log", "error": "invalid since (want epoch seconds)"}' >&2
            exit 1
        fi
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "sent-log", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        # Skew guard (see host-profile): an old src tree has no --sent-log
        # branch, and the flag would fall through main()'s if-chain into
        # run_check(), a full guardian cycle triggered by a routine poll.
        if [ ! -f "$INSTALL_DIR/src/genesis/guardian/alert/sent_log.py" ]; then
            echo '{"ok": false, "action": "sent-log", "error": "guardian src predates sent-log — run update to redeploy"}' >&2
            exit 1
        fi
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
            timeout 15 "$VENV_PY" -m genesis.guardian --sent-log "$_SINCE"
        ;;
    cc-tmp-apply)
        # Host-side cc-tmp isolation apply — attaches ~/.genesis/cc-tmp to its
        # dedicated incus volume IF no CC session is live (the lib's own guard).
        # Fired opportunistically by the container's cc_tmp_align_host.sh (a
        # cold-start oneshot + a periodic timer), so the apply converges during a
        # quiet window instead of only when a redeploy happens to land quiet.
        # Emits ONE JSON line on stdout carrying the lib's result token; the lib's
        # human progress text goes to stderr to preserve the stdout=JSON contract.
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        _CCTMP_LIB="$INSTALL_DIR/scripts/lib/cc_tmp_volume.sh"
        if [ ! -f "$_CCTMP_LIB" ]; then
            echo '{"ok": false, "action": "cc-tmp-apply", "error": "cc_tmp_volume lib not found — run update to redeploy"}' >&2
            exit 1
        fi
        # shellcheck source=/dev/null
        . "$_CCTMP_LIB"
        cc_tmp_volume_apply 1>&2
        _cctmp_res="${_cctmpvol_result:-unknown}"
        _cctmp_procs="${_cctmpvol_claude_procs:-}"
        _cctmp_applied=false
        if [ "$_cctmp_res" = "applied" ]; then _cctmp_applied=true; fi
        if [[ "$_cctmp_procs" =~ ^[0-9]+$ ]]; then
            _cctmp_procs_json="$_cctmp_procs"
        else
            _cctmp_procs_json="null"
        fi
        printf '{"ok": true, "action": "cc-tmp-apply", "result": "%s", "claude_procs": %s, "applied": %s}\n' \
            "$_cctmp_res" "$_cctmp_procs_json" "$_cctmp_applied"
        ;;
    set-timezone\ *)
        # Set the host clock's zone, then the container's through incus, with the
        # calls the installers make (scripts/lib/timezone.sh, host-setup.sh). The
        # arg reaches sudo, so it is shape-checked whole, then must be a zone
        # timedatectl itself lists. stdout: one JSON line whose "ok" means the
        # host leg succeeded; a failed container leg is reported there with exit
        # 0. Refusals and host failures go to stderr with exit 1.
        _TZ="${SSH_ORIGINAL_COMMAND#set-timezone }"
        # LISTED, not ranged: a range follows the locale's collation, and SSH
        # forwards the caller's LC_* by default.
        _TZ_C='ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_+-'  # pragma: allowlist secret (a character list)
        if [ "${#_TZ}" -gt 64 ] || ! [[ "$_TZ" =~ ^[ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz][${_TZ_C}]*(/[${_TZ_C}]+){0,2}$ ]]; then
            echo '{"ok": false, "action": "set-timezone", "error": "invalid zone (want an IANA name such as Europe/Paris)"}' >&2
            exit 1
        fi
        # Captured, then matched without a pipeline: under pipefail an early
        # `grep -q` exit would SIGPIPE the lister and fail a listed zone.
        _tz_known="$(timedatectl list-timezones 2>/dev/null)" || _tz_known=""
        if [ -z "$_tz_known" ]; then
            echo '{"ok": false, "action": "set-timezone", "error": "could not list the zones this host knows"}' >&2
            exit 1
        fi
        if [[ $'\n'"$_tz_known"$'\n' != *$'\n'"$_TZ"$'\n'* ]]; then
            printf '{"ok": false, "action": "set-timezone", "error": "zone not known to this host: %s"}\n' "$_TZ" >&2
            exit 1
        fi
        if ! sudo -n true 2>/dev/null; then
            echo '{"ok": false, "action": "set-timezone", "error": "passwordless sudo unavailable"}' >&2
            exit 1
        fi
        _TZ_FROM="$(timedatectl show -p Timezone --value 2>/dev/null)" || _TZ_FROM=""
        if [ -z "$_TZ_FROM" ]; then
            echo '{"ok": false, "action": "set-timezone", "error": "could not read the current host zone"}' >&2
            exit 1
        fi
        if [ "$_TZ_FROM" != "$_TZ" ]; then
            if ! sudo -n timedatectl set-timezone -- "$_TZ" >/dev/null 2>&1 \
                || [ "$(timedatectl show -p Timezone --value 2>/dev/null)" != "$_TZ" ]; then
                printf '{"ok": false, "action": "set-timezone", "error": "host timedatectl set-timezone failed", "zone": "%s", "from": "%s"}\n' \
                    "$_TZ" "$_TZ_FROM" >&2
                exit 1
            fi
        fi
        # Container: guardian.yaml container_name, else "genesis" (as
        # scripts/lib/cc_tmp_volume.sh resolves it), read back after any set.
        # Each incus call gets </dev/null so the caller's SSH channel cannot hold it.
        _TZ_CT=""
        _tz_yaml="${HOME}/.local/share/genesis-guardian/config/guardian.yaml"
        if [ -f "$_tz_yaml" ]; then
            # A trailing "# comment" is YAML, not part of the name: drop it first.
            _TZ_CT="$(awk -F':' '/^container_name:/ {sub(/^[^:]*:/,""); sub(/[ \t]+#.*$/,""); gsub(/[" '"'"']/,""); print; exit}' "$_tz_yaml" 2>/dev/null)" || _TZ_CT=""
        fi
        _TZ_CT="${_TZ_CT:-genesis}"
        _tz_ct_zone() {
            local link
            incus exec "$_TZ_CT" -- timedatectl show -p Timezone --value </dev/null 2>/dev/null && return 0
            link="$(incus exec "$_TZ_CT" -- readlink /etc/localtime </dev/null 2>/dev/null)" || return 1
            [[ "$link" == *zoneinfo/* ]] && printf '%s\n' "${link#*zoneinfo/}"
        }
        if ! command -v incus >/dev/null 2>&1; then
            _TZ_CT_RES="no-incus"
        elif ! [[ "$_TZ_CT" =~ ^[abcdefghijklmnopqrstuvwxyz0123456789][abcdefghijklmnopqrstuvwxyz0123456789-]{0,62}$ ]]; then
            _TZ_CT_RES="failed"
        elif [ "$(_tz_ct_zone)" = "$_TZ" ]; then
            _TZ_CT_RES="unchanged"
        else
            # The ln fallback counts only when the zone file exists (host-setup.sh).
            # shellcheck disable=SC2016  # $1 expands in the container's sh, on purpose
            incus exec "$_TZ_CT" -- timedatectl set-timezone -- "$_TZ" </dev/null >/dev/null 2>&1 \
                || incus exec "$_TZ_CT" -- sh -c \
                    'test -f "/usr/share/zoneinfo/$1" && ln -sf "/usr/share/zoneinfo/$1" /etc/localtime' \
                    sh "$_TZ" </dev/null >/dev/null 2>&1 \
                || true
            if [ "$(_tz_ct_zone)" = "$_TZ" ]; then _TZ_CT_RES="set"; else _TZ_CT_RES="failed"; fi
        fi
        printf '{"ok": true, "action": "set-timezone", "zone": "%s", "from": "%s", "changed": %s, "container": "%s"}\n' \
            "$_TZ" "$_TZ_FROM" "$([ "$_TZ_FROM" != "$_TZ" ] && echo true || echo false)" "$_TZ_CT_RES"
        ;;
    host-profile)
        # Read-only: print the host body-schema JSON (system identity, storage
        # pool, virtualization stack + this container's limits.*). Consumed by
        # the container's infra_profile host-plane collector. No mutation, no
        # secrets. One read-only `sudo -n cat` of the container cgroup's io.max
        # (cgroup_ops.read_io_max); -n never waits for a password.
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "host-profile", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        # Skew guard: sync-gateway redeploys THIS script independently of the
        # src tree. An old checkout has no --host-profile branch — the flag
        # would fall through main()'s if-chain into run_check(), i.e. a FULL
        # guardian recovery cycle triggered by a routine read-only poll.
        if [ ! -f "$INSTALL_DIR/src/genesis/guardian/host_profile.py" ]; then
            echo '{"ok": false, "action": "host-profile", "error": "guardian src predates host-profile — run update to redeploy"}' >&2
            exit 1
        fi
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
            timeout 45 "$VENV_PY" -m genesis.guardian --host-profile
        ;;
    bundle-status)
        # Read-only: print the offline repo-bundle archive JSON (host-only
        # archived `git bundle` copies + the newest stamp). The container's window
        # onto its offline re-clone lifeline. No mutation, no secrets, no sudo.
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "bundle-status", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        # Skew guard (see host-profile): sync-gateway redeploys THIS script
        # independently of the src tree. An old checkout has no --bundle-status
        # branch — the flag would fall through main()'s if-chain into run_check(),
        # i.e. a FULL guardian recovery cycle triggered by a routine read-only poll.
        if [ ! -f "$INSTALL_DIR/src/genesis/guardian/bundle_watch.py" ]; then
            echo '{"ok": false, "action": "bundle-status", "error": "guardian src predates bundle-status — run update to redeploy"}' >&2
            exit 1
        fi
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
            timeout 30 "$VENV_PY" -m genesis.guardian --bundle-status
        ;;
    provision-status)
        # Read-only host capacity via the Proxmox AUDIT token (VM cores/RAM,
        # per-disk sizes, storage + node-RAM headroom). No mutation, no sudo.
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "provision-status", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
        GUARDIAN_SECRETS="$INSTALL_DIR/secrets.env" \
            timeout 60 "$VENV_PY" -m genesis.guardian --provision-status
        ;;
    provision-grow-disk\ *)
        # EXECUTE-ONLY (approval is the CALLER's job — the container approves via
        # its own bot BEFORE calling this). Runs the execute-core: fresh
        # due-diligence re-check + rate cap + ONE resize attempt + verify +
        # ledger + storage-expand. Whole-string bash regex (NOT grep — grep is
        # line-oriented; SSH_ORIGINAL_COMMAND is untrusted) rejects anything but
        # exactly "<disk> <GiB>".
        ARGS="${SSH_ORIGINAL_COMMAND#provision-grow-disk }"
        PROV_DISK_RE='^(scsi|virtio|sata)[0-9]{1,2} [1-9][0-9]{0,2}$'
        if [[ ! "$ARGS" =~ $PROV_DISK_RE ]]; then
            echo '{"ok": false, "action": "provision-grow-disk", "error": "invalid args (expected <disk> <GiB 1-999>)"}' >&2
            exit 1
        fi
        DISK="${ARGS%% *}"
        GIB="${ARGS##* }"
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "provision-grow-disk", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
        GUARDIAN_SECRETS="$INSTALL_DIR/secrets.env" \
            timeout 600 "$VENV_PY" -m genesis.guardian --provision-grow-disk "$DISK" "$GIB"
        ;;
    provision-disk-limits\ *)
        # EXECUTE-ONLY (see provision-grow-disk). Sets the named IO limit keys on
        # one VM disk (#5161): fresh re-check + rate cap + ledger row + ONE
        # config PUT bound to the read's digest + re-read. Whole-string bash
        # regex over the untrusted SSH_ORIGINAL_COMMAND: "<disk> <key=value,...>"
        # with only the settable keys (no bps/bps_rd/bps_wr). The value pattern
        # is disk_limits.VALUE_RE verbatim; a test holds the two equal.
        ARGS="${SSH_ORIGINAL_COMMAND#provision-disk-limits }"
        LIMIT_KEY='(iops|iops_max|iops_max_length|iops_rd|iops_rd_max|iops_rd_max_length|iops_wr|iops_wr_max|iops_wr_max_length|mbps|mbps_max|mbps_rd|mbps_rd_max|mbps_wr|mbps_wr_max|bps_max_length|bps_rd_max_length|bps_wr_max_length)'
        LIMIT_VALUE='[0-9]{1,9}(\.[0-9]{1,3})?'
        PROV_LIMITS_RE="^(scsi|virtio|sata|ide)[0-9]{1,2} ${LIMIT_KEY}=${LIMIT_VALUE}(,${LIMIT_KEY}=${LIMIT_VALUE}){0,17}\$"
        if [[ ! "$ARGS" =~ $PROV_LIMITS_RE ]]; then
            echo '{"ok": false, "action": "set_disk_limits", "outcome": "refused", "error": "invalid args (expected <disk> <key=value,...>)"}' >&2
            exit 1
        fi
        DISK="${ARGS%% *}"
        LIMITS="${ARGS#* }"
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "set_disk_limits", "outcome": "refused", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        # Skew guard (see test-alert): an old src tree has no --provision-disk-limits
        # branch, and the flag would fall through main()'s if-chain into run_check().
        if ! grep -q -- '--provision-disk-limits' "$INSTALL_DIR/src/genesis/guardian/__main__.py" 2>/dev/null; then
            echo '{"ok": false, "action": "set_disk_limits", "outcome": "refused", "error": "guardian src predates provision-disk-limits; run update to redeploy"}' >&2
            exit 1
        fi
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
        GUARDIAN_SECRETS="$INSTALL_DIR/secrets.env" \
            timeout 600 "$VENV_PY" -m genesis.guardian --provision-disk-limits "$DISK" "$LIMITS"
        ;;
    provision-grow-memory\ *)
        # EXECUTE-ONLY (see provision-grow-disk). Grows configured VM memory;
        # takes effect only after a VM reboot (scheduled downtime).
        MIB="${SSH_ORIGINAL_COMMAND#provision-grow-memory }"
        if [[ ! "$MIB" =~ ^[1-9][0-9]{2,5}$ ]]; then
            echo '{"ok": false, "action": "provision-grow-memory", "error": "invalid MiB (100-999999)"}' >&2
            exit 1
        fi
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "provision-grow-memory", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
        GUARDIAN_SECRETS="$INSTALL_DIR/secrets.env" \
            timeout 120 "$VENV_PY" -m genesis.guardian --provision-grow-memory "$MIB"
        ;;
    provision-vzdump)
        # EXECUTE-ONLY (approval is the CALLER's job — see provision-grow-disk).
        # Phase 1 of 2: fresh gate re-check + ONE vzdump POST + ledger-at-start,
        # returns the UPID immediately (a full-VM dump runs for tens of
        # minutes+; verification is the separate status verb). Timeout covers
        # only gate reads + the POST + alerts, never the backup itself.
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "provision-vzdump", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
        GUARDIAN_SECRETS="$INSTALL_DIR/secrets.env" \
            timeout 300 "$VENV_PY" -m genesis.guardian --provision-vzdump
        ;;
    provision-vzdump-status|provision-vzdump-status\ *)
        # Phase 2 of 2: one verify probe (read-only + ledger flip + rotation on
        # verified). Optional UPID arg — whole-string bash regex; a real UPID
        # carries ':' '@' '!' so this charset is deliberately wider than other
        # verbs' but still excludes whitespace/quotes/;/$ (no injection
        # surface: always expanded quoted). No arg = resume latest in-flight.
        # Timeout covers probe reads + on-verify prune task + alerts.
        UPID=""
        if [ "$SSH_ORIGINAL_COMMAND" != "provision-vzdump-status" ]; then
            UPID="${SSH_ORIGINAL_COMMAND#provision-vzdump-status }"
            UPID_RE='^UPID:[A-Za-z0-9:@!._-]{10,220}$'
            if [[ ! "$UPID" =~ $UPID_RE ]]; then
                echo '{"ok": false, "action": "provision-vzdump-status", "error": "invalid UPID"}' >&2
                exit 1
            fi
        fi
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "provision-vzdump-status", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        if [ -n "$UPID" ]; then
            PYTHONPATH="$INSTALL_DIR/src" \
            GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
            GUARDIAN_SECRETS="$INSTALL_DIR/secrets.env" \
                timeout 300 "$VENV_PY" -m genesis.guardian --provision-vzdump-status "$UPID"
        else
            PYTHONPATH="$INSTALL_DIR/src" \
            GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
            GUARDIAN_SECRETS="$INSTALL_DIR/secrets.env" \
                timeout 300 "$VENV_PY" -m genesis.guardian --provision-vzdump-status
        fi
        ;;
    storage-expand)
        # Absorb an already-grown virtual disk into the LVM-thin pool
        # (pvresize → autoextend profile → verify). Strictly additive LVM ops
        # (they use sudo -n internally), so guard passwordless sudo up front.
        if ! sudo -n true 2>/dev/null; then
            echo '{"ok": false, "action": "storage-expand", "error": "passwordless sudo unavailable"}' >&2
            exit 1
        fi
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "storage-expand", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
            timeout 600 "$VENV_PY" -m genesis.guardian --storage-expand
        ;;
    grow-root\ *)
        # EXECUTE-ONLY (approval is the CALLER's job — the container approves via
        # its own bot BEFORE calling). Local incus op: grow the container root
        # device to <GB> total (incus resizes the thin LV + filesystem online).
        # Whole-string bash regex (NOT grep) rejects anything but exactly "<GB>";
        # a digits-only arg can never word-split into a flag-shaped argv token.
        GB="${SSH_ORIGINAL_COMMAND#grow-root }"
        if [[ ! "$GB" =~ ^[1-9][0-9]{0,3}$ ]]; then
            echo '{"ok": false, "action": "grow-root", "error": "invalid arg (expected <GB total 1-9999>)"}' >&2
            exit 1
        fi
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "grow-root", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        # Skew guard (see host-profile): an old checkout has no --grow-root branch
        # — the flag would fall through main()'s if-chain into run_check().
        if [ ! -f "$INSTALL_DIR/src/genesis/guardian/grow_capacity.py" ]; then
            echo '{"ok": false, "action": "grow-root", "error": "guardian src predates grow-root — run update to redeploy"}' >&2
            exit 1
        fi
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
            timeout 300 "$VENV_PY" -m genesis.guardian --grow-root "$GB"
        ;;
    set-container-limits\ *)
        # EXECUTE-ONLY (see grow-root). Raise the container cgroup caps
        # (limits.memory / limits.cpu), grow-only, applied live. Whole-string
        # regex: two tokens, each digits-or-'-' (no flag-shaped token can match).
        ARGS="${SSH_ORIGINAL_COMMAND#set-container-limits }"
        if [[ ! "$ARGS" =~ ^([1-9][0-9]{2,6}|-)\ ([1-9][0-9]{0,2}|-)$ ]]; then
            echo '{"ok": false, "action": "set-container-limits", "error": "invalid args (expected <mem_mib|-> <cpu|->)"}' >&2
            exit 1
        fi
        MEM="${ARGS%% *}"
        CPU="${ARGS##* }"
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "set-container-limits", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        if [ ! -f "$INSTALL_DIR/src/genesis/guardian/grow_capacity.py" ]; then
            echo '{"ok": false, "action": "set-container-limits", "error": "guardian src predates set-container-limits — run update to redeploy"}' >&2
            exit 1
        fi
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
            timeout 60 "$VENV_PY" -m genesis.guardian --set-container-limits "$MEM" "$CPU"
        ;;
    configure-provisioning\ *)
        # Land/refresh host provisioning config as a state-dir override
        # (provisioning.local.yaml — survives redeploys, never edits the tracked
        # guardian.yaml). key=value args only; strict charset guards the untrusted
        # SSH_ORIGINAL_COMMAND (no shell metacharacters). NO secrets here — the two
        # Proxmox tokens cross the credential bridge, not this verb.
        ARGS="${SSH_ORIGINAL_COMMAND#configure-provisioning }"
        # Require EVERY token to be key=value — a bare flag-shaped token (e.g.
        # "--storage-expand") would otherwise word-split into argv and hijack
        # main()'s `if "--x" in sys.argv` dispatch to a different guardian verb.
        # key = lowercase field name; value = [-A-Za-z0-9_.] (covers IPs,
        # local-lvm, scsiN, true/false, ints). No leading "-" token can match.
        PROV_KV_RE='^[a-z_][a-z0-9_]*=[-A-Za-z0-9_.]*( [a-z_][a-z0-9_]*=[-A-Za-z0-9_.]*)*$'
        if [[ ! "$ARGS" =~ $PROV_KV_RE ]]; then
            echo '{"ok": false, "action": "configure-provisioning", "error": "invalid args (expected key=value tokens; key [a-z_], value [-A-Za-z0-9_.])"}' >&2
            exit 1
        fi
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        VENV_PY="$INSTALL_DIR/.venv/bin/python"
        if [ ! -x "$VENV_PY" ]; then
            echo '{"ok": false, "action": "configure-provisioning", "error": "guardian venv not found"}' >&2
            exit 1
        fi
        # ARGS is charset-validated above; intentional word-split into argv tokens.
        # shellcheck disable=SC2086
        PYTHONPATH="$INSTALL_DIR/src" \
        GUARDIAN_CONFIG="$INSTALL_DIR/config/guardian.yaml" \
        GUARDIAN_SECRETS="$INSTALL_DIR/secrets.env" \
            timeout 30 "$VENV_PY" -m genesis.guardian --configure-provisioning $ARGS
        ;;
    sync-gateway)
        # Recovery: redeploy the gateway script from the (already-pulled) install
        # dir to ~/.local/bin, WITHOUT a git pull. Recovers a stale/frozen deployed
        # gateway when the `update` self-update path is unavailable (e.g. a gateway
        # too old to have this verb is bootstrapped by a one-time host-local copy).
        # No git, no sudo — just an idempotent copy of a repo-tracked file.
        INSTALL_DIR="${HOME}/.local/share/genesis-guardian"
        SRC="$INSTALL_DIR/scripts/guardian-gateway.sh"
        DEST="$HOME/.local/bin/guardian-gateway.sh"
        if [ ! -f "$SRC" ]; then
            echo '{"ok": false, "action": "sync-gateway", "error": "install-dir gateway not found"}' >&2
            exit 1
        fi
        OLD_SHA=$(sha256sum "$DEST" 2>/dev/null | cut -d' ' -f1 || echo "none")
        [ -n "$OLD_SHA" ] || OLD_SHA="none"
        mkdir -p "$(dirname "$DEST")"
        # Guard the copy so a write failure reports a clean JSON error rather
        # than a bare set -e abort with no output.
        if cp "$SRC" "$DEST.new" && chmod +x "$DEST.new" && mv "$DEST.new" "$DEST"; then
            NEW_SHA=$(sha256sum "$DEST" 2>/dev/null | cut -d' ' -f1 || echo "unknown")
            printf '{"ok": true, "action": "sync-gateway", "old_sha": "%s", "new_sha": "%s"}\n' \
                "$OLD_SHA" "$NEW_SHA"
        else
            rm -f "$DEST.new" 2>/dev/null || true
            echo '{"ok": false, "action": "sync-gateway", "error": "failed to deploy gateway"}' >&2
            exit 1
        fi
        ;;
    reharden-key)
        # Rewrite the guardian authorized_keys line to the canonical hardened
        # options, deriving from= from THIS connection's source address —
        # self-proving: sshd authenticated this very connection from that
        # address, and the container always re-dials the same host_ip, so the
        # next connection presents the same source. Zero input is taken from
        # the caller; key material comes from the FILE, options are hardcoded.
        #
        # Un-brickable by construction: the previous file is snapshotted and a
        # systemd dead-man's-switch restores it after 120s unless a fresh
        # connection arrives to cancel it. Any arrival at this verb
        # authenticated against the CURRENT file is living proof the file
        # works — so the container's second call doubles as the confirm.
        AK="$HOME/.ssh/authorized_keys"
        AK_BAK="$AK.guardian-bak"
        AK_MARKER="genesis-guardian-control"
        # Canonical hardened options. Deliberately duplicated from
        # install_guardian.sh Step 11 (this script must stay hermetic — it is
        # the recovery path when the install dir is broken); byte-identity is
        # enforced by tests/test_guardian/test_gateway_reharden.py
        # (TestOptionsDivergenceGuardrail).
        GUARD_BASE_OPTS="command=\"$HOME/.local/bin/guardian-gateway.sh\",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty"

        # A connection reaching this verb proves the current file works →
        # cancel any pending restore (the confirm path after a rewrite).
        systemctl --user stop genesis-authkey-restore.timer 2>/dev/null || true
        systemctl --user stop genesis-authkey-restore.service 2>/dev/null || true

        COUNT=$(grep -cF "$AK_MARKER" "$AK" 2>/dev/null) || COUNT=0
        if [ "$COUNT" -ne 1 ]; then
            # 0 = nothing safe to rewrite; >1 = ambiguous/tampered. Refuse —
            # a human must resolve this, the reconciler will escalate.
            printf '{"ok": false, "action": "reharden-key", "error": "expected exactly 1 guardian line, found %s"}\n' "$COUNT" >&2
            exit 1
        fi
        AK_LINE=$(grep -F "$AK_MARKER" "$AK")
        # keytype anchor tolerates options containing spaces; blob + comment
        # are preserved exactly as stored.
        KEYPART=$(printf '%s\n' "$AK_LINE" | grep -oE '(ssh|ecdsa|sk)-[A-Za-z0-9@.-]+ [A-Za-z0-9+/=]+( .*)?$' || true)
        BLOB=$(printf '%s\n' "$KEYPART" | awk '{print $2}')
        if [ -z "$KEYPART" ] || [ -z "$BLOB" ]; then
            echo '{"ok": false, "action": "reharden-key", "error": "cannot parse guardian key line"}' >&2
            exit 1
        fi
        SRC=$(printf '%s' "${SSH_CONNECTION:-}" | awk '{print $1}')
        HAS_FROM=false
        if [ -n "$SRC" ]; then
            NEW_LINE="from=\"${SRC}\",${GUARD_BASE_OPTS} ${KEYPART}"
            HAS_FROM=true
        else
            # Never guess a source. Hardened-without-from matches the
            # installer's fallback and cannot lock the container out.
            NEW_LINE="${GUARD_BASE_OPTS} ${KEYPART}"
        fi
        if [ "$NEW_LINE" = "$AK_LINE" ]; then
            printf '{"ok": true, "action": "reharden-key", "changed": false, "has_from": %s}\n' "$HAS_FROM"
            exit 0
        fi
        # Validate the rebuilt line parses as an authorized_keys entry BEFORE
        # touching the real file. mktemp beside the target (tiny file; also
        # keeps everything on one filesystem).
        CHECK_TMP=$(mktemp "$AK.check.XXXXXX")
        printf '%s\n' "$NEW_LINE" > "$CHECK_TMP"
        if ! ssh-keygen -l -f "$CHECK_TMP" >/dev/null 2>&1; then
            rm -f "$CHECK_TMP"
            echo '{"ok": false, "action": "reharden-key", "error": "rebuilt line failed ssh-keygen validation"}' >&2
            exit 1
        fi
        rm -f "$CHECK_TMP"
        # Snapshot + arm the dead-man's-switch BEFORE any write. No armed
        # switch → no safety net → refuse to modify the file at all. The
        # fixed unit name doubles as a concurrency lock (a second concurrent
        # reharden's systemd-run fails while one is pending).
        cp "$AK" "$AK_BAK"
        if ! systemd-run --user --collect --on-active=120 \
                --unit=genesis-authkey-restore \
                /bin/cp "$AK_BAK" "$AK" >/dev/null 2>&1; then
            rm -f "$AK_BAK"
            echo '{"ok": false, "action": "reharden-key", "error": "cannot arm restore switch (systemd-run failed); refusing to modify authorized_keys"}' >&2
            exit 1
        fi
        AK_TMP=$(mktemp "$AK.XXXXXX")
        # Drop the guardian line by its blob (unique key material — immune to
        # option/comment drift), keep every other line untouched, append the
        # rebuilt line.
        grep -vF "$BLOB" "$AK" > "$AK_TMP" || true
        printf '%s\n' "$NEW_LINE" >> "$AK_TMP"
        OLD_N=$(grep -c '' "$AK") || OLD_N=0
        NEW_N=$(grep -c '' "$AK_TMP") || NEW_N=0
        if [ "$OLD_N" -ne "$NEW_N" ]; then
            # Aborting WITHOUT writing → the file is unchanged, so disarm the
            # switch we armed above (keep "armed iff we wrote" symmetry). The
            # restore would be a harmless self-copy either way, but leaving a
            # pending timer around is untidy.
            rm -f "$AK_TMP"
            systemctl --user stop genesis-authkey-restore.timer 2>/dev/null || true
            printf '{"ok": false, "action": "reharden-key", "error": "line-count invariant violated (%s -> %s); file untouched"}\n' "$OLD_N" "$NEW_N" >&2
            exit 1
        fi
        chmod 600 "$AK_TMP"
        mv "$AK_TMP" "$AK"
        printf '{"ok": true, "action": "reharden-key", "changed": true, "has_from": %s}\n' "$HAS_FROM"
        ;;
    ping)
        echo '{"ok": true, "action": "ping"}'
        ;;
    *)
        echo '{"ok": false, "error": "denied"}' >&2
        exit 1
        ;;
esac
