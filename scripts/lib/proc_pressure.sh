#!/usr/bin/env bash
# proc_pressure.sh — shared system-pressure sampling for the code-intel idle
# gate (code_intel_runner.sh) and the entrypoint pressure watchdog
# (code_intel_index.sh). SOURCE this file, then call the functions below.
#
# Hosts and VMs use load and iowait. Incus uses cgroup-local pressure stall
# information because /proc/loadavg can report unrelated host work.
#
# Test seams (so behavioural tests need no real load):
#   CODE_INTEL_FAKE_LOADAVG     short-circuit loadavg1 with a fixed value
#   CODE_INTEL_FAKE_IOWAIT      short-circuit iowait% with a fixed value
#   CODE_INTEL_FAKE_CLAUDE_CPU  short-circuit the max-claude-CPU probe
#   CODE_INTEL_PROC_LOADAVG     path override for /proc/loadavg
#   CODE_INTEL_PROC_STAT        path override for /proc/stat

# 1-minute load average (float, e.g. "0.42").
pressure_loadavg1() {
    if [ -n "${CODE_INTEL_FAKE_LOADAVG:-}" ]; then
        printf '%s' "$CODE_INTEL_FAKE_LOADAVG"
        return
    fi
    local f="${CODE_INTEL_PROC_LOADAVG:-/proc/loadavg}"
    awk '{print $1}' "$f" 2>/dev/null || printf '0'
}

# iowait percentage over a ~1s window (integer 0-100). Two /proc/stat samples;
# iowait delta over total-jiffies delta. Returns 0 if it can't compute.
pressure_iowait_pct() {
    if [ -n "${CODE_INTEL_FAKE_IOWAIT:-}" ]; then
        printf '%s' "$CODE_INTEL_FAKE_IOWAIT"
        return
    fi
    local f="${CODE_INTEL_PROC_STAT:-/proc/stat}"
    local a b
    a="$(grep '^cpu ' "$f" 2>/dev/null)" || { printf '0'; return; }
    sleep 1
    b="$(grep '^cpu ' "$f" 2>/dev/null)" || { printf '0'; return; }
    awk -v A="$a" -v B="$b" 'BEGIN {
        na = split(A, x); nb = split(B, y)
        if (na < 6 || nb < 6) { print 0; exit }
        # fields: label user nice system idle iowait irq softirq steal ...
        dio = y[6] - x[6]
        dtot = 0
        for (i = 2; i <= (nb < na ? nb : na); i++) dtot += (y[i] - x[i])
        if (dtot <= 0) { print 0; exit }
        p = int(dio * 100 / dtot)
        if (p < 0) p = 0
        print p
    }'
}

# Highest %CPU among live `claude` processes (integer). The idle gate uses this
# so a full index never starts while a CC session is doing real work.
pressure_max_claude_cpu() {
    if [ -n "${CODE_INTEL_FAKE_CLAUDE_CPU:-}" ]; then
        printf '%s' "$CODE_INTEL_FAKE_CLAUDE_CPU"
        return
    fi
    # ps %cpu is per-process; comm match avoids matching this script's args.
    ps -eo pcpu=,comm= 2>/dev/null \
        | awk '$2 == "claude" && $1 > max { max = $1 } END { printf "%d", max + 0 }' \
        || printf '0'
}

# pressure_gt A B  → exit 0 (true) iff float A > float B. awk handles the
# float compare bash can't do natively; non-numeric A is treated as 0.
pressure_gt() {
    awk -v a="$1" -v b="$2" 'BEGIN { exit !((a + 0) > (b + 0)) }'
}

_pressure_container_kind() {
    /usr/bin/systemd-detect-virt --container 2>/dev/null || true
}

pressure_source() {
    if [ -n "${CODE_INTEL_FAKE_LOADAVG:-}${CODE_INTEL_FAKE_IOWAIT:-}${CODE_INTEL_PROC_LOADAVG:-}${CODE_INTEL_PROC_STAT:-}" ]; then
        printf 'host'
        return
    fi
    case "$(_pressure_container_kind)" in
        lxc|lxc-libvirt) printf 'incus' ;;
        *) printf 'host' ;;
    esac
}

_pressure_cgroup_root() {
    local root=/sys/fs/cgroup
    # The global cgroup root has no memory.max. Require the Incus namespace
    # view containing its own init, rather than a delegated service leaf.
    [ "$(stat -f -c %T -- "$root" 2>/dev/null)" = cgroup2fs ] &&
        [ -r "$root/memory.max" ] &&
        { grep -Fxq 1 "$root/cgroup.procs" 2>/dev/null ||
          grep -Fxq 1 "$root/init.scope/cgroup.procs" 2>/dev/null; } || return 1
    printf '%s' "$root"
}

_pressure_psi_avg10() {
    LC_ALL=C awk -v class="$2" '
        $1 == class {
            rows++
            for (i = 2; i <= NF; i++) if ($i ~ /^avg10=/) {
                fields++
                value = substr($i, 7)
            }
        }
        END {
            if (rows != 1 || fields != 1 || value !~ /^[0-9]+([.][0-9]+)?$/ || value + 0 > 100)
                exit 2
            print value
        }' "$1" 2>/dev/null
}

# The kill-after needs GNU's `timeout`: uutils' (the system's on Ubuntu 26.04) kills
# the direct child alone. This file also runs sealed, with no checkout beside it, so
# it cannot source gnu_timeout.sh and picks GNU's inline, by absolute path like the rest
# of this file (the unit lines pick it by name, #4501).
_pressure_scope_group() {
    local t=/usr/bin/timeout
    [ -x /usr/bin/gnutimeout ] && t=/usr/bin/gnutimeout
    "$t" --foreground --kill-after=.2s 1s /usr/bin/systemctl --user \
        --no-ask-password show --property=ControlGroup --value "$1.scope" </dev/null 2>/dev/null
}

_pressure_scope_mount() {
    /usr/bin/findmnt -n -o TARGET -T "$1" 2>/dev/null
}

_pressure_scope_file() {
    [ -f "$2" ] && [ -r "$2" ] &&
        [ "$(/usr/bin/realpath -e -- "$2" 2>/dev/null)" = "$2" ] &&
        [ "$(_pressure_scope_mount "$2")" = "$1" ]
}

_pressure_cpu_max() {
    local quota period extra
    read -r quota period extra 2>/dev/null < "$1" || return 1
    [[ -z "$extra" && "$period" =~ ^[1-9][0-9]{0,6}$ ]] &&
        (( period <= 1000000 )) &&
        [[ "$quota" = max || "$quota" =~ ^[1-9][0-9]{0,11}$ ]] || return 1
    printf '%s %s' "$quota" "$period"
}

_pressure_cpu_count() {
    LC_ALL=C awk '
        NR == 1 {
            last = -1
            n = split($0, spans, ",")
            for (i = 1; i <= n; i++) {
                if (spans[i] !~ /^[0-9]+(-[0-9]+)?$/) exit 1
                k = split(spans[i], bounds, "-")
                start = bounds[1] + 0
                end = (k == 2 ? bounds[2] + 0 : start)
                if (start <= last || end < start || end > 2147483647) exit 1
                count += end - start + 1
                last = end
            }
        }
        END {
            if (NR != 1 || count < 1) exit 1
            printf "%.0f", count
        }' "$1" 2>/dev/null
}

_pressure_scope_cpu_count() {
    local root="$1" point="$2" control controllers cpus
    cpus="$point/cpuset.cpus.effective"
    # A parent that never enabled cpuset cannot give its child a different set.
    # Check each edge before using the nearest effective set in the hierarchy.
    while [ ! -e "$cpus" ] && [ ! -L "$cpus" ]; do
        [ "$point" != "$root" ] || return 1
        point="${point%/*}"
        control="$point/cgroup.subtree_control"
        _pressure_scope_file "$root" "$control" || return 1
        controllers="$(/usr/bin/cat -- "$control" 2>/dev/null)" || return 1
        [[ -z "$controllers" || "$controllers" =~ ^[a-z0-9_]+(\ [a-z0-9_]+)*$ ]] &&
            [[ " $controllers " != *" cpuset "* ]] || return 1
        cpus="$point/cpuset.cpus.effective"
    done
    _pressure_scope_file "$root" "$cpus" && _pressure_cpu_count "$cpus"
}

_pressure_cpu_headroom() {
    local root="$1" scope="$2" quota="$3" period="$4" cpu_count parent limits parent_quota parent_period
    cpu_count="$(_pressure_scope_cpu_count "$root" "$scope")" || return 1
    (( cpu_count * period >= quota + period )) || return 1
    parent="$scope"
    while [ "$parent" != "$root" ]; do
        parent="${parent%/*}"
        _pressure_scope_file "$root" "$parent/cpu.max" || return 1
        limits="$(_pressure_cpu_max "$parent/cpu.max")" || return 1
        read -r parent_quota parent_period <<< "$limits"
        if [ "$parent_quota" != max ] &&
            (( (parent_quota - parent_period) * period < quota * parent_period )); then
            return 1
        fi
    done
    return 0
}

_pressure_scope_cpu_capped() {
    local root="$1" unit="$2" requested="$3" group file limits quota period
    [[ "$unit" =~ ^code-intel-[0-9a-f]{12}-(cbm|gitnexus)-[1-9][0-9]*$ ]] &&
        [[ "$requested" =~ ^([0-9]+([.][0-9]*)?|[.][0-9]+)%$ ]] || return 1
    group="$(_pressure_scope_group "$unit")" || return 1
    [[ "$group" = /* && "${group##*/}" = "$unit.scope" ]] || return 1
    file="$root$group/cpu.max"
    _pressure_scope_file "$root" "$file" || return 1
    limits="$(_pressure_cpu_max "$file")" || return 1
    read -r quota period <<< "$limits"
    [ "$quota" != max ] && (( quota <= 2 * period )) || return 1
    LC_ALL=C awk -v quota="$quota" -v period="$period" -v requested="${requested%?}" \
        'BEGIN { exit !(quota * 100 <= requested * period) }' &&
        _pressure_cpu_headroom "$root" "${file%/*}" "$quota" "$period"
}

_pressure_incus_sample() {
    local phase="$1" target="$2" requested="$3" root cpu="" io memory cpu_max io_max
    case "$phase" in
        idle) cpu_max=10; io_max=10 ;;
        starved) cpu_max=20; io_max=20 ;;
        scope|pgid) cpu_max=25; io_max=25 ;;
        *) return 2 ;;
    esac
    if ! root="$(_pressure_cgroup_root)"; then
        printf 'container pressure unavailable'
        return 2
    fi
    # CPUQuota can itself add stalls to ancestor CPU PSI. Continue monitoring
    # CPU when the expected scope's actual finite quota cannot be proved.
    if [ "$phase" = scope ] && _pressure_scope_cpu_capped "$root" "$target" "$requested"; then
        cpu_max=""
    fi
    if ! io="$(_pressure_psi_avg10 "$root/io.pressure" full)" ||
        ! memory="$(_pressure_psi_avg10 "$root/memory.pressure" full)" ||
        { [ -n "$cpu_max" ] && ! cpu="$(_pressure_psi_avg10 "$root/cpu.pressure" some)"; }; then
        printf 'container pressure unavailable'
        return 2
    fi
    if [ -n "$cpu_max" ]; then printf 'cpu.some.avg10=%s%% ' "$cpu"; fi
    printf 'io.full.avg10=%s%% memory.full.avg10=%s%%' "$io" "$memory"
    if pressure_gt "$io" "$io_max" || pressure_gt "$memory" 10 ||
        { [ -n "$cpu_max" ] && pressure_gt "$cpu" "$cpu_max"; }; then
        return 1
    fi
    return 0
}

# Print the sampled metrics. Return 0 when calm, 1 under pressure, or 2 when
# Incus telemetry is unavailable. The caller chooses the action and its cadence.
pressure_sample() {
    local source="$1" phase="$2" load_max="$3" iowait_max="$4" load iowait
    if [ "$source" = incus ]; then
        _pressure_incus_sample "$phase" "${5:-}" "${6:-}"
        return $?
    fi
    load="$(pressure_loadavg1)"
    iowait="$(pressure_iowait_pct)"
    printf 'load=%s iowait=%s%%' "$load" "$iowait"
    if pressure_gt "$load" "$load_max" || pressure_gt "$iowait" "$iowait_max"; then
        return 1
    fi
    return 0
}
