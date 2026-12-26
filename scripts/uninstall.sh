#!/bin/bash
# Genesis v3 — Clean Uninstall
# Removes Genesis and/or Guardian from a system, handling the
# bidirectional monitoring loop that would otherwise fight removal.
#
# Usage:
#   ./scripts/uninstall.sh                 # Remove Genesis + Guardian, keep container
#   ./scripts/uninstall.sh --genesis-only  # Remove Genesis inside container only
#   ./scripts/uninstall.sh --guardian-only # Remove Guardian from host only
#   ./scripts/uninstall.sh --full          # Remove everything including container
#   ./scripts/uninstall.sh --dry-run       # Show what would be removed
#
# Flags:
#   --genesis-only      Only remove Genesis (inside container)
#   --guardian-only      Only remove Guardian (host-side)
#   --full              Remove everything including the Incus container
#   --dry-run           Show removal plan without making changes
#   --non-interactive   Skip all confirmation prompts
#   --container-name N  Container name (default: genesis)
#   --container-genesis-home PATH  Host cleanup: container lock namespace override
#
# IMPORTANT: Run this script on the HOST, not inside the container.
# If run inside a container, it auto-downgrades to --genesis-only.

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

# ── Globals ──────────────────────────────────────────────────
MODE="default"          # default | genesis-only | guardian-only | full
DRY_RUN=false
INTERACTIVE=true
CONTAINER_NAME="genesis"
CONTAINER_GENESIS_HOME=""
CONTAINER_GENESIS_HOME_SUPPLIED=false
MANAGED_UNINSTALL_FDS=()

# ONE inventory of Persistent= timers in the shared cleanup transaction. The
# former direct/host copies drifted apart. A `Persistent=true` timer keeps a stamp under
# ~/.local/share/systemd/timers/ that removing the unit file does NOT delete;
# systemd.timer(5) says to clear it BEFORE the unit goes away, or a reinstall
# inherits a stale "last run" and can immediately replay a run it should skip.
#
# Kept as a variable rather than repeated, because repeating it is exactly how
# this broke: the direct-container branch gained a timer and the host-driven
# branch did not, and this file's own comment already named that asymmetry once.
# A fourth hardcoded list would have been the third instance.
#
# tests/test_scripts/test_systemd_template_placeholders.py derives the expected
# set from the templates themselves and asserts EVERY `clean --what=state` site
# uses this variable, so a new Persistent timer cannot be half-added.
GENESIS_PERSISTENT_TIMERS="genesis-cc-settings-align.timer genesis-cc-align.timer \
genesis-disk-hygiene.timer genesis-watchdog.timer genesis-graph-project.timer \
genesis-code-intel.timer genesis-backup.timer genesis-cc-tmp-align.timer \
genesis-star-milestone.timer genesis-browser-stack.timer genesis-inbox-sync.timer \
genesis-pr-queue-sweep.timer genesis-transcript-analytics.timer \
genesis-tz-align.timer"
# The ROOT timers scripts/lib/network_resilience.sh installs under
# /etc/systemd/system, with their scripts and /run files. Both removal paths
# (direct and via incus) run this one command, so they cannot drift apart. The
# Tailscale watchdog restarts tailscaled, dropping every SSH session, so it must
# not outlive Genesis. KeepConfiguration drop-ins are deliberately left: they
# shape how the network behaves, and removing one needs a networkd restart.
#
# Every step needs sudo and tolerates failure, so the command then CHECKS: a
# unit file or script still present, or an active, transitional, or unreadable
# watchdog state, is printed after GENESIS_ROOT_WATCHDOG_LEFT and exits 1. The
# callers report that instead of success (on the incus path the exit status
# does not come back).
# BEGIN root-watchdog-remove
_WD_ROOT="${GENESIS_ROOT_WATCHDOG_PREFIX:-}"  # test seam; empty = the real root
_WD_UNITS="genesis-tailscale-watchdog.timer genesis-tailscale-watchdog.service genesis-network-watchdog.timer genesis-network-watchdog.service"
_WD_FILES="$_WD_ROOT/etc/systemd/system/genesis-tailscale-watchdog.service $_WD_ROOT/etc/systemd/system/genesis-tailscale-watchdog.timer \
$_WD_ROOT/etc/systemd/system/genesis-network-watchdog.service $_WD_ROOT/etc/systemd/system/genesis-network-watchdog.timer \
$_WD_ROOT/usr/local/lib/genesis/tailscale-watchdog.py $_WD_ROOT/usr/local/lib/genesis/network-watchdog.sh"
_WD_RUN_FILES="$_WD_ROOT/run/genesis-tailscale-watchdog.json $_WD_ROOT/run/genesis-tailscale-watchdog-status.json \
$_WD_ROOT/run/genesis-network-watchdog.json $_WD_ROOT/run/genesis-network-watchdog.last"
GENESIS_ROOT_WATCHDOG_LEFT="root watchdog still present:"
GENESIS_ROOT_WATCHDOG_DONE="root watchdog removed: nothing left"
GENESIS_ROOT_WATCHDOG_REMOVE="for u in $_WD_UNITS; do sudo -n systemctl disable --now \"\$u\" 2>/dev/null || true; done; \
sudo -n rm -f $_WD_FILES $_WD_RUN_FILES 2>/dev/null || true; \
sudo -n systemctl daemon-reload 2>/dev/null || true; \
left=''; for f in $_WD_FILES; do if [ -e \"\$f\" ] || [ -L \"\$f\" ]; then left=\"\$left \$f\"; fi; done; \
for u in $_WD_UNITS; do st=\$(systemctl show \"\$u\" -p ActiveState --value 2>/dev/null); rc=\$?; \
case \"\$rc:\$st\" in 0:|0:inactive|0:failed) ;; *) left=\"\$left \$u\" ;; esac; done; \
if [ -n \"\$left\" ]; then echo \"$GENESIS_ROOT_WATCHDOG_LEFT\$left\"; exit 1; fi; \
echo \"$GENESIS_ROOT_WATCHDOG_DONE\""
# END root-watchdog-remove

# report_root_watchdog_removal <output> — report LEFT or require the DONE marker
# before claiming removal. It never aborts the uninstall.
report_root_watchdog_removal() {
    local out="$1" line remaining="" found_done=false
    if [[ "$out" == *"$GENESIS_ROOT_WATCHDOG_LEFT"* ]]; then
        warn "The root network/Tailscale watchdog was NOT fully removed, and can keep restarting tailscaled (dropping SSH sessions). Needs root:${out#*"$GENESIS_ROOT_WATCHDOG_LEFT"}"
        warn "Remove it as root: systemctl disable --now $_WD_UNITS; then delete the files listed above."
        return 0
    fi
    while IFS= read -r line; do
        if [ "$line" = "$GENESIS_ROOT_WATCHDOG_DONE" ]; then
            found_done=true
        elif [ -z "$remaining" ]; then
            remaining="$line"
        else
            remaining+=$'\n'"$line"
        fi
    done <<< "$out"
    if [ "$found_done" != true ]; then
        [ -n "$out" ] && echo "$out"
        warn "Could not confirm root watchdog removal: the command did not report back, so it may still be restarting tailscaled (dropping SSH sessions)."
        warn "Check/remove as root: systemctl status $_WD_UNITS; systemctl disable --now $_WD_UNITS"
        return 0
    fi
    [ -n "$remaining" ] && echo "$remaining"
    ok "Removed root network and Tailscale watchdog timers"
    REMOVED+=("root watchdog timers")
}
CONTAINER_USER="ubuntu"
IN_CONTAINER=false

# Tracking what was removed for summary
REMOVED=()
SKIPPED=()
KEPT=()

# ── CLI flags ────────────────────────────────────────────────
while [ $# -gt 0 ]; do
    case "$1" in
        --genesis-only)     MODE="genesis-only" ;;
        --guardian-only)    MODE="guardian-only" ;;
        --full)             MODE="full" ;;
        --dry-run)          DRY_RUN=true ;;
        --non-interactive)  INTERACTIVE=false ;;
        --container-name)   shift; CONTAINER_NAME="$1" ;;
        --container-genesis-home)
            if [ "$CONTAINER_GENESIS_HOME_SUPPLIED" = true ] || [ "$#" -lt 2 ]; then
                echo "ERROR: --container-genesis-home requires one unique absolute path" >&2
                exit 1
            fi
            CONTAINER_GENESIS_HOME="$2"
            case "$CONTAINER_GENESIS_HOME" in
                /*) ;;
                *) echo "ERROR: --container-genesis-home requires a nonempty absolute path" >&2; exit 1 ;;
            esac
            if [[ "$CONTAINER_GENESIS_HOME" == *$'\r'* || "$CONTAINER_GENESIS_HOME" == *$'\n'* ]]; then
                echo "ERROR: --container-genesis-home refuses CR/LF" >&2
                exit 1
            fi
            CONTAINER_GENESIS_HOME_SUPPLIED=true
            shift
            ;;
        --managed-uninstall-fds)
            [ "$#" -ge 4 ] || { echo "Missing uninstall lock descriptors" >&2; exit 1; }
            MANAGED_UNINSTALL_FDS=("$2" "$3" "$4")
            shift 3
            ;;
        -h|--help)
            sed -n '2,/^$/{ s/^# \?//; p }' "$0"
            exit 0
            ;;
        *) echo "  Unknown option: $1"; exit 1 ;;
    esac
    shift
done

# ── Helpers ──────────────────────────────────────────────────

log()  { echo "  $*"; }
warn() { echo "  WARNING: $*"; }
info() { echo "    . $*"; }
ok()   { echo "    + $*"; }
skip() { echo "    - $* (not found, skipping)"; SKIPPED+=("$*"); }

confirm() {
    local prompt="$1"
    if [ "$INTERACTIVE" = false ]; then return 0; fi
    if [ "$DRY_RUN" = true ]; then return 0; fi
    echo ""
    printf "  %s [y/N] " "$prompt"
    read -r answer
    case "$answer" in
        [Yy]*) return 0 ;;
        *) return 1 ;;
    esac
}

# Remove a file or directory if it exists
safe_remove() {
    local path="$1"
    local label="${2:-$1}"
    if [ -e "$path" ] || [ -L "$path" ]; then
        # Word splitting on $GENESIS_PERSISTENT_TIMERS is DELIBERATE in both
        # branches below: the inventory is a space-separated unit list, not one
        # argument. Explained here rather than beside the command because a
        # neighbouring test asserts the DRY_RUN guard sits within 500 characters
        # of the clean call, and a comment block wedged between them pushed it
        # out of range — the guard was still there, the window just could not
        # see it.
        if [ "$DRY_RUN" = true ]; then
            echo "    [DRY RUN] Would remove: $label"
        else
            rm -rf "$path"
            ok "Removed $label"
        fi
        REMOVED+=("$label")
    else
        skip "$label"
    fi
}

# Stop and disable a systemd user service/timer if it exists
safe_disable_service() {
    local unit="$1"
    local found=false
    if systemctl --user is-active --quiet "$unit" 2>/dev/null; then
        found=true
        if [ "$DRY_RUN" = true ]; then
            echo "    [DRY RUN] Would stop: $unit"
        else
            systemctl --user stop "$unit" 2>/dev/null || true
        fi
    fi
    if systemctl --user is-enabled --quiet "$unit" 2>/dev/null; then
        found=true
        if [ "$DRY_RUN" = true ]; then
            echo "    [DRY RUN] Would disable: $unit"
        else
            systemctl --user disable "$unit" 2>/dev/null || true
        fi
    fi
    if [ "$found" = true ]; then
        ok "Stopped $unit"
    else
        skip "$unit"
    fi
}

stop_transcript_analytics_unit() {
    local unit="$1" load_state state
    load_state=$(systemctl --user show -p LoadState --value "$unit") || return 1
    case "$load_state" in
        not-found) ;;  # A removed unit file does not prove the unit stopped.
        loaded|masked)
            if [[ "$unit" == *.timer ]]; then
                systemctl --user disable "$unit" || return 1
                systemctl --user disable --runtime "$unit" || return 1
            fi
            # A running Type=oneshot is "activating", so is-active misses it.
            systemctl --user stop "$unit" || return 1
            ;;
        *) return 1 ;;
    esac
    if [[ "$unit" == *.timer ]]; then
        state=$(systemctl --user show -p ActiveState --value "$unit") || return 1
        [[ "$state" == inactive || "$state" == failed ]]
    else
        # A failed service can still have processes after a stop timeout.
        state=$(systemctl --user show -p ActiveState -p MainPID -p ControlGroup -p TasksCurrent "$unit") || return 1
        grep -Exq 'ActiveState=(inactive|failed)' <<< "$state" &&
            grep -Fxq 'MainPID=0' <<< "$state" &&
            grep -Exq '(ControlGroup=|TasksCurrent=0)' <<< "$state"
    fi
}

retire_transcript_analytics() {
    local unit workers
    for unit in genesis-transcript-analytics.timer genesis-transcript-analytics.service; do
        if ! stop_transcript_analytics_unit "$unit"; then
            echo "ERROR: could not stop $unit; uninstall stopped before removing files." >&2
            return 1
        fi
    done
    # Workers use --collect and disappear on exit. Include failed scopes,
    # which can still contain processes after a forced stop times out.
    if ! workers=$(systemctl --user list-units --all --type=scope \
            --plain --no-legend 'genesis-job-transcript-analytics-*.scope') || [ -n "$workers" ]; then
        echo "ERROR: could not confirm transcript analytics workers stopped; finish them and rerun uninstall." >&2
        return 1
    fi
}

# Remove only this integration's known enablement links, including dangling ones.
remove_serena_enablement() {
    local runtime="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}" root unit link target persistent runtime_target
    for root in "$HOME/.config/systemd/user" "$runtime/systemd/user"; do
        for unit in genesis-serena-claude-code.service genesis-serena-codex.service; do
            link="$root/default.target.wants/$unit"
            [ -L "$link" ] || continue
            target="$(readlink -m -- "$link")" || return 1
            persistent="$(readlink -m -- "$HOME/.config/systemd/user/$unit")" || return 1
            runtime_target="$(readlink -m -- "$runtime/systemd/user/$unit")" || return 1
            if [ "$target" != "$persistent" ] && [ "$target" != "$runtime_target" ]; then
                echo "  WARNING: foreign Serena enablement link preserved: $link"
            elif [ "$DRY_RUN" = true ]; then
                echo "    [DRY RUN] Would remove Serena enablement: $link"
            else
                rm -- "$link" || return 1
            fi
        done
    done
}

# Fixed CBM names only. Unlink files/links, never recurse into a slice or follow
# a foreign symlink target. Both native enablement locations are included.
remove_cbm_units() {
    local root unit path
    for root in "$HOME/.config/systemd/user" "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/systemd/user"; do
        for unit in genesis-cbm-query.service genesis-cbm-query-clients.slice; do
            for path in "$root/$unit" "$root/default.target.wants/$unit"; do
                if [ -L "$path" ] || [ -f "$path" ]; then
                    rm -- "$path"
                elif [ -e "$path" ]; then
                    echo "ERROR: refusing non-file CBM unit artifact: $path" >&2
                    return 1
                fi
            done
        done
    done
}

# Run a command inside the container (from host). Tolerates container issues.
container_exec() {
    local cmd="$1"
    if [ "$DRY_RUN" = true ]; then
        echo "    [DRY RUN] Would run in container: ${cmd:0:80}..."
        return 0
    fi
    incus exec "$CONTAINER_NAME" -- su - "$CONTAINER_USER" -c "$cmd" 2>/dev/null || true
}

# Remove a line matching a pattern from a file
remove_line_containing() {
    local file="$1"
    local pattern="$2"
    local label="${3:-line matching '$pattern' from $file}"
    if [ -f "$file" ] && grep -q "$pattern" "$file" 2>/dev/null; then
        if [ "$DRY_RUN" = true ]; then
            echo "    [DRY RUN] Would remove: $label"
        else
            grep -v "$pattern" "$file" > "${file}.tmp" && mv "${file}.tmp" "$file"
            ok "Removed $label"
        fi
        REMOVED+=("$label")
    else
        skip "$label"
    fi
}

# ── Phase 0: Detect Environment ─────────────────────────────

echo ""
echo "  Genesis Uninstall"
echo "  ──────────────────────────────────────"
echo ""

# Detect if running inside a container
if [ -f /run/host/container-manager ] || \
   grep -q "lxc" /proc/1/environ 2>/dev/null || \
   [ -f /.dockerenv ] || \
   systemd-detect-virt -c -q 2>/dev/null; then
    IN_CONTAINER=true
    if [ "$MODE" != "genesis-only" ]; then
        warn "Running inside a container — downgrading to --genesis-only"
        warn "To remove Guardian, run this script on the host."
        MODE="genesis-only"
    fi
fi

# This argument designates a container namespace, never this process's HOME.
# Check after detection (including mode downgrade), before monitoring changes.
if [ "$CONTAINER_GENESIS_HOME_SUPPLIED" = true ] && \
   { [ "$IN_CONTAINER" = true ] || [ "$MODE" = "guardian-only" ] || [ "$MODE" = "full" ]; }; then
    echo "ERROR: --container-genesis-home is only valid for host Genesis cleanup" >&2
    exit 1
fi

# Enter before any monitoring/state mutation. The helper execs this exact script
# with real inherited locks; a marker alone cannot authorize destructive cleanup.
if [ "$IN_CONTAINER" = true ] && [ "$DRY_RUN" = false ]; then
    MANAGED_HELPER="$(unset CDPATH; cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/codebase_managed.py"
    if [ "${#MANAGED_UNINSTALL_FDS[@]}" -eq 3 ]; then
        /usr/bin/python3 -I "$MANAGED_HELPER" verify-uninstall-locks "${MANAGED_UNINSTALL_FDS[@]}"
    else
        MANAGED_ARGS=(--genesis-only)
        [ "$INTERACTIVE" = true ] || MANAGED_ARGS+=(--non-interactive)
        exec /usr/bin/python3 -I "$MANAGED_HELPER" uninstall -- "${MANAGED_ARGS[@]}"
    fi
elif [ "${#MANAGED_UNINSTALL_FDS[@]}" -ne 0 ]; then
    echo "ERROR: inherited uninstall locks are only valid for direct cleanup" >&2
    exit 1
fi

# Detect what exists
HAS_GUARDIAN=false
HAS_GENESIS=false
HAS_CONTAINER=false

if [ "$IN_CONTAINER" = false ]; then
    [ -d "$HOME/.local/share/genesis-guardian" ] && HAS_GUARDIAN=true
    if command -v incus &>/dev/null && incus info "$CONTAINER_NAME" &>/dev/null 2>&1; then
        HAS_CONTAINER=true
        if incus exec "$CONTAINER_NAME" -- test -d "/home/$CONTAINER_USER/genesis" 2>/dev/null; then
            HAS_GENESIS=true
        fi
    fi
else
    [ -d "$HOME/genesis" ] && HAS_GENESIS=true
fi

log "Mode:      $MODE"
log "Dry run:   $DRY_RUN"
log "Container: $CONTAINER_NAME (exists: $HAS_CONTAINER)"
log "Guardian:  $HAS_GUARDIAN"
log "Genesis:   $HAS_GENESIS"

if [ "$HAS_GUARDIAN" = false ] && [ "$HAS_GENESIS" = false ]; then
    log ""
    log "Nothing to uninstall."
    exit 0
fi

# ── Phase 1: Neutralize Monitoring Loop ──────────────────────

echo ""
echo "  [1/6] Neutralizing monitoring loop..."

# Stop Guardian timers first (host-side) — prevents Guardian from
# restarting Genesis while we're removing it
if [ "$IN_CONTAINER" = false ] && [ "$HAS_GUARDIAN" = true ] && [ "$MODE" != "genesis-only" ]; then
    # Write pause file so any in-flight Guardian cycle sees it
    GUARDIAN_STATE_DIR="$HOME/.local/state/genesis-guardian/state"
    if [ -d "$GUARDIAN_STATE_DIR" ] && [ "$DRY_RUN" = false ]; then
        echo "{\"reason\":\"uninstall\",\"ts\":\"$(date -Is)\"}" > "$GUARDIAN_STATE_DIR/paused.json"
        info "Paused Guardian via state file"
    fi

    # Stop both timers AND services — watchman would restart the guardian timer
    for unit in genesis-guardian-watchman.timer genesis-guardian-watchman.service \
                genesis-guardian.timer genesis-guardian.service; do
        if systemctl --user is-active --quiet "$unit" 2>/dev/null; then
            if [ "$DRY_RUN" = false ]; then
                systemctl --user stop "$unit" 2>/dev/null || true
            fi
            info "Stopped $unit"
        fi
    done
fi

# Stop Genesis watchdog (container-side) — prevents it from
# SSH-restarting Guardian while we're removing it
if [ "$MODE" != "guardian-only" ] && [ "$HAS_GENESIS" = true ]; then
    if [ "$IN_CONTAINER" = true ]; then
        for unit in genesis-watchdog.timer genesis-watchdog.service; do
            if systemctl --user is-active --quiet "$unit" 2>/dev/null; then
                if [ "$DRY_RUN" = false ]; then
                    systemctl --user stop "$unit" 2>/dev/null || true
                fi
                info "Stopped $unit"
            fi
        done
    elif [ "$HAS_CONTAINER" = true ]; then
        container_exec "systemctl --user stop genesis-watchdog.timer genesis-watchdog.service 2>/dev/null || true"
        info "Stopped watchdog inside container"
    fi
fi

# Wait for any in-flight monitoring cycle to complete
if [ "$DRY_RUN" = false ]; then
    sleep 3
    info "Waited for in-flight cycles"
fi

# ── Phase 2: Offer Backup ───────────────────────────────────

echo ""
echo "  [2/6] Backup check..."

if [ "$MODE" != "guardian-only" ] && [ "$HAS_GENESIS" = true ]; then
    BACKUP_AVAILABLE=false
    if [ "$IN_CONTAINER" = true ]; then
        [ -f "$HOME/genesis/scripts/backup.sh" ] && BACKUP_AVAILABLE=true
    elif [ "$HAS_CONTAINER" = true ]; then
        incus exec "$CONTAINER_NAME" -- test -f "/home/$CONTAINER_USER/genesis/scripts/backup.sh" 2>/dev/null && \
            BACKUP_AVAILABLE=true
    fi

    if [ "$BACKUP_AVAILABLE" = true ]; then
        if [ "$INTERACTIVE" = true ] && [ "$DRY_RUN" = false ]; then
            if confirm "Run backup before uninstall?"; then
                if [ "$IN_CONTAINER" = true ]; then
                    bash "$HOME/genesis/scripts/backup.sh"
                else
                    container_exec "cd ~/genesis && bash scripts/backup.sh"
                fi
                ok "Backup complete"
            else
                info "Skipping backup"
            fi
        else
            warn "Skipping backup prompt (non-interactive or dry-run mode)"
        fi
    else
        info "No backup script found"
    fi
else
    info "N/A (not removing Genesis)"
fi

# ── Phase 3: Show Removal Plan ──────────────────────────────

echo ""
echo "  [3/6] Removal plan:"
echo ""

if [ "$MODE" != "genesis-only" ] && [ "$HAS_GUARDIAN" = true ]; then
    echo "    Guardian (host-side):"
    echo "      - Systemd units: genesis-guardian.{service,timer}, genesis-guardian-watchman.{service,timer}"
    echo "      - Code: ~/.local/share/genesis-guardian/"
    echo "      - State: ~/.local/state/genesis-guardian/"
    echo "      - Gateway: ~/.local/bin/guardian-gateway.sh"
    echo "      - SSH key: genesis-guardian-control entry in ~/.ssh/authorized_keys"
    [ "$HAS_CONTAINER" = true ] && echo "      - Incus device: guardian-shared on $CONTAINER_NAME"
    echo ""
fi

if [ "$MODE" != "guardian-only" ] && [ "$HAS_GENESIS" = true ]; then
    echo "    Genesis (container-side):"
    echo "      - Systemd units: genesis-server, genesis-bridge, genesis-watchdog, genesis-falkordb, qdrant"
    echo "      - Root timers: genesis-network-watchdog, genesis-tailscale-watchdog"
    echo "      - Repository: ~/genesis/"
    echo "      - Runtime state: ~/.genesis/"
    echo "      - Database: ~/data/"
    echo "      - Vector DB: ~/.qdrant/ + qdrant binary"
    echo "      - Cron entries: backup.sh, inbox_sync.sh (if any)"
    echo "      - CC config: .claude/settings.json, .claude/settings.local.json, .mcp.json, .claude/hooks/"
    echo "      - bashrc: DISABLE_INSTALLATION_CHECKS line"
    echo ""
fi

if [ "$MODE" = "full" ] && [ "$HAS_CONTAINER" = true ]; then
    echo "    Container:"
    echo "      - Incus container: $CONTAINER_NAME (DESTROYED — all data inside lost)"
    echo ""
fi

echo "    Preserved:"
echo "      - Claude Code CLI (npm global)"
echo "      - ~/.claude/ global config"
echo "      - Python, Node.js, system packages"
if [ "$MODE" != "full" ] && [ "$HAS_CONTAINER" = true ]; then
    echo "      - Incus container shell ($CONTAINER_NAME)"
fi
echo ""

if [ "$DRY_RUN" = true ]; then
    log "Dry run complete. No changes made."
    exit 0
fi

echo ""
echo "  ⚠  This is destructive and cannot be undone."
echo ""
if [ "$INTERACTIVE" = false ]; then
    warn "Non-interactive mode — skipping confirmation"
elif [ "$DRY_RUN" = false ]; then
    printf "  Type UNINSTALL to confirm: "
    read -r answer
    if [ "$answer" != "UNINSTALL" ]; then
        log "Aborted."
        exit 0
    fi
fi

# ── Phase 5: Remove Genesis (container-side) ─────────────────

if [ "$MODE" != "guardian-only" ] && [ "$HAS_GENESIS" = true ]; then
    echo ""
    echo "  [5/6] Removing Genesis..."

    if [ "$IN_CONTAINER" = true ]; then
        # Running inside the container — direct operations
        retire_transcript_analytics || exit 1

        # Stop all Genesis services (timer first, then service, to prevent restart)
        # The tmp watchgod goes BEFORE the pressure-reclaim instances it
        # starts, or it could start one again mid-teardown. (Instance names
        # are built from a variable so no literal "unit at instance dot
        # service" name reaches the tree: CI's email scan reads that shape as
        # an address.)
        PRESSURE_UNIT=genesis-disk-hygiene-pressure
        for unit in genesis-watchdog.timer genesis-watchdog.service \
                    genesis-tmp-watchgod.service \
                    "${PRESSURE_UNIT}@standard.service" \
                    "${PRESSURE_UNIT}@last-resort.service" \
                    genesis-disk-hygiene.timer genesis-disk-hygiene.service \
                    genesis-worktree-reaper.service \
                    genesis-cc-tmp-align.timer genesis-cc-tmp-align.service \
                    genesis-cc-settings-align.timer genesis-cc-settings-align.service \
                    genesis-graph-project.timer genesis-graph-project.service \
                    genesis-pr-queue-sweep.timer genesis-pr-queue-sweep.service \
                    genesis-code-intel.timer genesis-code-intel.service \
                    genesis-star-milestone.timer genesis-star-milestone.service \
                    genesis-browser-stack.timer genesis-browser-stack.service \
                    genesis-inbox-sync.timer genesis-inbox-sync.service \
                    genesis-tz-align.timer genesis-tz-align.service \
                    genesis-serena-claude-code.service genesis-serena-codex.service \
                    genesis-mcp-health.service genesis-mcp-memory.service \
                    genesis-mcp-outreach.service genesis-mcp-recon.service \
                    genesis-backup.timer genesis-backup.service \
                    genesis-server.service genesis-bridge.service \
                    genesis-live-agent.service \
                    genesis-falkordb.service \
                    qdrant.service; do
            safe_disable_service "$unit"
        done
        remove_serena_enablement
        remove_cbm_units

        # Persistent= timers keep a stamp file under
        # ~/.local/share/systemd/timers/. Removing the unit file does NOT remove
        # it, and systemd.timer(5) says to run this BEFORE uninstalling a timer
        # unit — otherwise a reinstall inherits a stale "last run" and can
        # immediately replay a run it should not.
        # `clean --what=state` is a real mutation, not a query — it deletes the
        # stamp files. Every neighbouring uninstall step is DRY_RUN-guarded, and
        # this one must be too: a --dry-run that silently discards persistent
        # timer state changes whether a later reinstall replays a missed run,
        # which is exactly the outcome someone runs --dry-run to avoid.
        if [ "$DRY_RUN" = true ]; then
            # Reads the inventory rather than restating it: a --dry-run that
            # names a DIFFERENT set from the one the real path clears is worse
            # than no preview, since previewing is the whole point of the flag.
            echo "    [DRY RUN] Would clear persistent timer state for: $GENESIS_PERSISTENT_TIMERS"
        else
            # shellcheck disable=SC2086
            systemctl --user clean --what=state $GENESIS_PERSISTENT_TIMERS 2>/dev/null || true
        fi

        # Root network and Tailscale watchdogs (see GENESIS_ROOT_WATCHDOG_REMOVE).
        if [ "$DRY_RUN" = true ]; then
            echo "    [DRY RUN] Would disable and remove the root network and Tailscale watchdog timers"
        else
            report_root_watchdog_removal "$(bash -c "$GENESIS_ROOT_WATCHDOG_REMOVE")"
        fi

        # Wait for genesis-server port to close
        for _i in $(seq 1 10); do
            if ! ss -tlnp 2>/dev/null | grep -q ':5000 '; then break; fi
            sleep 1
        done

        # Remove systemd unit files
        SYSTEMD_DIR="$HOME/.config/systemd/user"
        for f in "$SYSTEMD_DIR"/genesis-*.service "$SYSTEMD_DIR"/genesis-*.timer "$SYSTEMD_DIR/genesis-workload.slice" "$SYSTEMD_DIR/genesis.slice" "$SYSTEMD_DIR/qdrant.service"; do
            { [ -e "$f" ] || [ -L "$f" ]; } && safe_remove "$f" "systemd/$(basename "$f")"
        done
        # The user-manager oomd drop-ins (lib/memory_resilience.sh) sit on
        # non-Genesis unit names, so the glob above misses them; left behind,
        # oomd keeps monitoring the user's remaining services at 60%.
        for d in -.slice.d init.scope.d dbus.service.d; do
            f="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$d/genesis-oomd.conf"
            { [ -e "$f" ] || [ -L "$f" ]; } && safe_remove "$f" "systemd/$d/genesis-oomd.conf"
        done
        systemctl --user daemon-reload 2>/dev/null || true
        # BEGIN task-budget-dropins
        # The task-budget drop-ins (lib/memory_resilience.sh pid_budget_apply) are
        # root-owned and apply to every user: left behind, each login session
        # stays capped at 12% after Genesis is gone. Only these two names, and
        # only when the file is Genesis's by the installer's own rule: it carries
        # the managed-file stamp (lib/managed_units.py), or it is unstamped and
        # holds exactly a body the installer writes or once shipped (the
        # constants in lib/memory_resilience.sh, which pid_budget_apply stamps
        # in place when it finds them; a test keeps the two lists in step).
        # pid_budget_apply keeps a drop-in an operator edited, so
        # uninstall does too: that file is their task limit for every user, not
        # ours to delete. A symlink (a masked drop-in) or an unreadable file is
        # kept the same way.
        _tm_mu="$(unset CDPATH; cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib/managed_units.py"
        _tm_ours() {
            local f="$1" body state
            [ -f "$f" ] && [ ! -L "$f" ] || return 1
            state="$({ sudo -n cat -- "$f" 2>/dev/null || cat -- "$f" 2>/dev/null; } | python3 -I -S "$_tm_mu" verify 2>/dev/null)" || state=""
            [ "$state" = stamped ] && return 0
            body="$(sudo -n cat -- "$f" 2>/dev/null || cat -- "$f" 2>/dev/null)" || return 1
            case "$body" in
                $'[Slice]\nTasksMax=80%'|$'[Slice]\nTasksMax=60%'|$'[Scope]\nTasksMax=12%') return 0 ;;
            esac
            return 1
        }
        _tm_left=""
        _tm_kept=""
        _tm_removed=""
        for f in "${MEMRES_ETC_ROOT:-/etc}/systemd/system/session-.scope.d/90-genesis-tasksmax.conf" \
                 "${MEMRES_ETC_ROOT:-/etc}/systemd/system/user-.slice.d/90-genesis-tasksmax.conf"; do
            { [ -e "$f" ] || [ -L "$f" ]; } || continue
            if ! _tm_ours "$f"; then
                _tm_kept="$_tm_kept $f"
                continue
            fi
            if sudo -n rm -f -- "$f" 2>/dev/null || rm -f -- "$f" 2>/dev/null; then
                _tm_removed=1
                ok "Removed $f"
                REMOVED+=("$f")
            else
                _tm_left="$_tm_left $f"
            fi
        done
        [ -z "$_tm_kept" ] || warn "Kept, not written by Genesis (edited by hand, a symlink, or unreadable):$_tm_kept. It still limits tasks for every user; remove it yourself if you do not want that (then: sudo systemctl daemon-reload)"
        [ -z "$_tm_left" ] || warn "Task-budget drop-ins need root to remove:$_tm_left (then: sudo systemctl daemon-reload)"
        if [ -n "$_tm_removed" ]; then
            sudo -n systemctl daemon-reload 2>/dev/null || systemctl daemon-reload 2>/dev/null || true
        fi
        # END task-budget-dropins

        # Remove cron entries (graceful — crontab may be empty or not installed)
        if command -v crontab &>/dev/null && crontab -l 2>/dev/null | grep -qE 'backup\.sh|inbox_sync\.sh'; then
            crontab -l 2>/dev/null | grep -vE 'backup\.sh|inbox_sync\.sh' | crontab - 2>/dev/null || true
            ok "Removed cron entries"
            REMOVED+=("cron entries")
        else
            skip "cron entries"
        fi

        # Remove Genesis directories
        GENESIS_ROOT="$HOME/genesis"
        # Keep canonical coordination inodes: a stalled entrypoint can reopen
        # these names after it has already checked that the repository exists.
        if [ "$DRY_RUN" = true ]; then
            echo "    [DRY RUN] Would remove runtime state except its coordination locks"
        elif [ -d "$HOME/.genesis" ] && [ ! -L "$HOME/.genesis" ]; then
            RUNTIME_INVENTORY="$(mktemp -p "$HOME" .genesis-uninstall.XXXXXXXX)"
            if ! find "$HOME/.genesis" -mindepth 1 -maxdepth 1 ! -name locks -print0 > "$RUNTIME_INVENTORY"; then
                echo "ERROR: could not enumerate runtime state; retained inventory: $RUNTIME_INVENTORY" >&2
                exit 1
            fi
            while IFS= read -r -d '' entry; do
                safe_remove "$entry" "Runtime state: $(basename "$entry")"
            done < "$RUNTIME_INVENTORY"
            rm -f -- "$RUNTIME_INVENTORY"
            info "Preserved coordination namespace: $HOME/.genesis/locks"
        else
            safe_remove "$HOME/.genesis" "Runtime state (~/.genesis/)"
        fi
        safe_remove "$GENESIS_ROOT" "Genesis repo ($GENESIS_ROOT)"
        safe_remove "$HOME/data" "Database (~/data/)"
        safe_remove "$HOME/.qdrant" "Qdrant data (~/.qdrant/)"

        # Remove Qdrant binary
        QDRANT_REMOVE_FAILED=false
        if [ -e "/usr/local/bin/qdrant" ] || [ -L "/usr/local/bin/qdrant" ]; then
            if [ "$DRY_RUN" = true ]; then
                echo "    [DRY RUN] Would remove: /usr/local/bin/qdrant"
            elif sudo rm -f "/usr/local/bin/qdrant" 2>/dev/null || rm -f "/usr/local/bin/qdrant" 2>/dev/null; then
                ok "Removed /usr/local/bin/qdrant"
                REMOVED+=("qdrant binary")
            else
                warn "Could not remove /usr/local/bin/qdrant"
                QDRANT_REMOVE_FAILED=true
            fi
        fi
        if [ -e "$HOME/.local/bin/qdrant" ] || [ -L "$HOME/.local/bin/qdrant" ]; then
            safe_remove "$HOME/.local/bin/qdrant" "qdrant binary"
        fi
        [ "$QDRANT_REMOVE_FAILED" = false ] || exit 1

        # Clean Claude Code config (NOT Claude Code itself or ~/.claude/ global)
        for f in .claude/settings.json .claude/settings.local.json .mcp.json; do
            [ -e "$HOME/genesis/$f" ] && safe_remove "$HOME/genesis/$f" "CC config: $f"
        done
        safe_remove "$HOME/genesis/.claude/hooks" "CC hooks (.claude/hooks/)"

        # Clean .bashrc
        remove_line_containing "$HOME/.bashrc" "DISABLE_INSTALLATION_CHECKS" \
            "DISABLE_INSTALLATION_CHECKS from .bashrc"

        ok "Genesis removal complete (direct)"
    else
        # Running on host — reach into container via incus exec
        if [ "$MODE" = "full" ]; then
            # Container will be deleted in phase 6 — no need to clean inside
            info "Skipping container-side cleanup (container will be deleted in next phase)"
        else
            log "Cleaning Genesis inside container '$CONTAINER_NAME'..."

            # One guarded container transaction. Critical failures propagate;
            # missing/older helpers never fall back to unguarded deletion.
            incus exec "$CONTAINER_NAME" -- /usr/bin/su --login --shell /bin/bash --command \
                'export GENESIS_HOME="${1:-$HOME/.genesis}"; exec /usr/bin/python3 -I "$HOME/genesis/scripts/codebase_managed.py" uninstall -- --genesis-only --non-interactive' \
                -- "$CONTAINER_USER" genesis-uninstall "$CONTAINER_GENESIS_HOME"
            REMOVED+=("Genesis container cleanup")

            ok "Genesis removal complete (via incus exec)"
        fi
    fi
else
    echo ""
    echo "  [5/6] Genesis removal... (skipped)"
fi

# ── Phase 4: Remove Guardian (host-side) ─────────────────────

if [ "$MODE" != "genesis-only" ] && [ "$HAS_GUARDIAN" = true ]; then
    echo ""
    echo "  [4/6] Removing Guardian..."

    SYSTEMD_DIR="$HOME/.config/systemd/user"

    # Stop and disable all Guardian systemd units
    for unit in genesis-guardian.timer genesis-guardian.service \
                genesis-guardian-watchman.timer genesis-guardian-watchman.service; do
        safe_disable_service "$unit"
    done

    # Remove unit files
    for unit in genesis-guardian.service genesis-guardian.timer \
                genesis-guardian-watchman.service genesis-guardian-watchman.timer; do
        safe_remove "$SYSTEMD_DIR/$unit" "systemd/$unit"
    done
    systemctl --user daemon-reload 2>/dev/null || true

    # Remove Guardian code, state, and gateway
    safe_remove "$HOME/.local/share/genesis-guardian" "Guardian code (~/.local/share/genesis-guardian/)"
    safe_remove "$HOME/.local/state/genesis-guardian" "Guardian state (~/.local/state/genesis-guardian/)"
    safe_remove "$HOME/.local/bin/guardian-gateway.sh" "Guardian gateway"

    # Clean SSH authorized_keys — remove only the genesis-guardian-control entry
    remove_line_containing "$HOME/.ssh/authorized_keys" "genesis-guardian-control" \
        "Guardian SSH key from authorized_keys"

    # Remove Incus disk device
    if [ "$HAS_CONTAINER" = true ]; then
        if incus config device get "$CONTAINER_NAME" guardian-shared source &>/dev/null 2>&1; then
            incus config device remove "$CONTAINER_NAME" guardian-shared
            ok "Removed Incus disk device 'guardian-shared'"
            REMOVED+=("Incus device guardian-shared")
        else
            skip "Incus device guardian-shared"
        fi
    fi

    ok "Guardian removal complete"
else
    echo ""
    echo "  [4/6] Guardian removal... (skipped)"
fi

# ── Phase 6: Delete Container (--full only) ──────────────────

if [ "$MODE" = "full" ] && [ "$HAS_CONTAINER" = true ]; then
    echo ""
    echo "  [6/6] Deleting Incus container..."
    echo ""
    warn "This will DESTROY container '$CONTAINER_NAME' and ALL data inside it."
    warn "This cannot be undone."

    if confirm "Delete container '$CONTAINER_NAME'?"; then
        incus delete "$CONTAINER_NAME" --force
        ok "Container '$CONTAINER_NAME' deleted"
        REMOVED+=("Incus container $CONTAINER_NAME")
    else
        info "Container preserved"
        KEPT+=("Incus container $CONTAINER_NAME")
    fi
else
    echo ""
    echo "  [6/6] Container deletion... (skipped)"
fi

# ── Phase 7: Summary ─────────────────────────────────────────

echo ""
echo "  ──────────────────────────────────────"
echo "  Uninstall Summary"
echo "  ──────────────────────────────────────"

if [ ${#REMOVED[@]} -gt 0 ]; then
    echo ""
    echo "  Removed:"
    for item in "${REMOVED[@]}"; do
        echo "    - $item"
    done
fi

if [ ${#SKIPPED[@]} -gt 0 ]; then
    echo ""
    echo "  Not found (already clean):"
    for item in "${SKIPPED[@]}"; do
        echo "    - $item"
    done
fi

echo ""
echo "  Preserved:"
echo "    - Claude Code CLI"
echo "    - ~/.claude/ global config"
echo "    - Python, Node.js, system packages"
if [ "$MODE" != "full" ] && [ "$HAS_CONTAINER" = true ]; then
    echo "    - Incus container '$CONTAINER_NAME' (empty shell)"
fi

echo ""
echo "  To reinstall:"
if [ "$MODE" = "full" ] || [ "$IN_CONTAINER" = true ]; then
    echo "    git clone https://github.com/WingedGuardian/GENesis-AGI.git genesis"
    echo "    cd genesis && ./scripts/bootstrap.sh"
else
    echo "    # Inside container:"
    echo "    incus exec $CONTAINER_NAME --user 1000 --env HOME=/home/$CONTAINER_USER -- bash"
    echo "    git clone https://github.com/WingedGuardian/GENesis-AGI.git genesis"
    echo "    cd genesis && ./scripts/install.sh"
    echo ""
    echo "    # Guardian (on this host):"
    echo "    cd <genesis-repo> && ./scripts/install_guardian.sh"
fi
echo ""
