# shellcheck shell=bash
# Runaway writer-exit follow-up for tmp_watchgod.sh.
#
# Closes a runaway page once every writer it named has exited and the file is
# gone or has stopped growing. Pure helpers; sourced by watchgod_runaway.sh.

# shellcheck source=scripts/lib/gnu_timeout.sh
. "$(dirname "${BASH_SOURCE[0]}")/gnu_timeout.sh"

_rw_gen_holders() {
    # $1 generation ("dev:ino:birth"). One "pid fd" line per descriptor still
    # leading to that file and open FOR WRITING, whatever its size: the scan's
    # floor must not hide a replacement writer that truncated a paged file
    # under it (review finding). Same bounded walk and status convention as
    # _rw_scan ("#rc <status>" last; above 1 means the walk did not complete).
    local proc="${DG_PROC:-/proc}" key path pid fd listing rc=0 want="${1%:*}" want_birth="${1##*:}" cur_birth
    listing="$(timeout -k 2 "$DG_RUNAWAY_SCAN_TIMEOUT_S" find -L "$proc"/[0-9]*/fd -mindepth 1 -maxdepth 1 -type f \
                   -printf '%D:%i %p\n' 2>/dev/null)" || rc=$?
    while read -r key path; do
        [[ -n "$key" && "$key" == "$want" ]] || continue
        if [[ "$want_birth" =~ ^[1-9][0-9]*$ ]]; then
            cur_birth="$(stat -L -c '%W' -- "$path" 2>/dev/null || true)"
            if [[ "$cur_birth" =~ ^[1-9][0-9]*$ && "$cur_birth" != "$want_birth" ]]; then
                continue
            fi
        fi
        [[ "$path" =~ /([0-9]+)/fd/([0-9]+)$ ]] || continue
        pid="${BASH_REMATCH[1]}"; fd="${BASH_REMATCH[2]}"
        _rw_writer "$pid" "$fd" || continue
        printf '%s %s\n' "$pid" "$fd"
    done <<< "$listing"
    printf '#rc %s\n' "$rc"
    return 0
}

_rw_pid_departed() {
    # 0 when pid $1 is no longer the process that started at $2: established
    # departure (no /proc entry, or a read start time that differs), like
    # wg_same_gen's 1. An unknown start time ("?") can only say the pid's
    # entry is gone; a pid that cannot be told apart is not departed.
    local st="$2" rc=0
    if [[ "$st" =~ ^[0-9]+$ ]]; then
        wg_same_gen "$1" "$st" || rc=$?
        (( rc == 1 ))
    else
        [[ ! -e "${DG_PROC:-/proc}/$1" ]]
    fi
}

_rw_path_absent() {
    # $1 path: 0 when confidently absent, 1 when present, 2 when unknown.
    # Present means the path itself or a symlink at it exists (stat without
    # -L: a dangling symlink is present, exactly `test -e || test -L`).
    # The check runs under the scan timeout: a remembered pathname on a
    # FUSE/NFS mount whose lookup blocks must not hang the poll loop (the
    # builtin `[[ -e ]]` ran outside every timeout the scan and the
    # descriptor revalidation already have). A timeout (124, or 137 when
    # the -k kill lands) or any error other than "no such file" is UNKNOWN,
    # never absent: stat exits 1 for EACCES too, and nothing here may claim
    # the file is gone on a check that did not finish. LC_ALL=C keeps that
    # message comparable.
    local st=0 err=""
    err="$(LC_ALL=C timeout -k 2 "${DG_RUNAWAY_SCAN_TIMEOUT_S:-10}" stat -c %F -- "$1" 2>&1 >/dev/null)" || st=$?
    case "$st" in
        0) return 1 ;;
        # GNU stat ends its diagnostic with the errno text, after the QUOTED
        # pathname: `stat: cannot statx '<path>': No such file or directory`.
        # Only that trailing text names the error category: a pathname may
        # itself contain "No such file or directory", and matching it
        # anywhere would read an EACCES on such a file as absent (review
        # finding). The pathname is quoted, never parsed, and anything that
        # does not end with the ENOENT text is UNKNOWN.
        1) [[ "$err" == *": No such file or directory" ]] && return 0 || return 2 ;;
        *) return 2 ;;
    esac
}

_rw_writer_exit_followup() {
    # Close a sent runaway page once every writer it named has exited and
    # the file is gone or has stopped growing. $1 now, $2 walk-ok, $3 mode
    # tag. Reads size_now (this poll's sizes, _RW_PREV still the previous
    # poll's) from wg_runaway_check's scope.
    local now="$1" walk_ok="$2" pg="$3"
    (( walk_ok )) || return 0
    local gen writers w pid st all_departed numeric seen gone_file probe_unknown probe_rc stopped when spath fileline body title pkey closedkey raw cur_writers pf cpid cst cw page_ep
    for gen in "${!_RW_PAGE_WRITERS[@]}"; do
        [[ -n "${_RW_PAGE_WRITERS[$gen]:-}" ]] || continue
        page_ep="${_RW_PAGE_EP[$gen]:-}"
        closedkey="${gen}${pg}:${page_ep:-0}"
        [[ -z "${_RW_PAGE_CLOSED[$closedkey]:-}" ]] || continue
        writers="${_RW_PAGE_WRITERS[$gen]}"
        seen=0
        [[ -n "${size_now[$gen]:-}" ]] && seen=1
        # The current writer set, this poll: _RW_LINKS[gen] was rebuilt by
        # the scan above from descriptors revalidated to still lead to this
        # file (and seen says it was rebuilt this poll, not remembered from
        # an earlier one). A replacement writer holding the file now must
        # be accounted for before any close: if it took over after the
        # paged writer exited, one unchanged-size poll is not "stopped".
        cur_writers=""
        if (( seen )) && [[ -n "${_RW_LINKS[$gen]:-}" ]]; then
            for pf in ${_RW_LINKS[$gen]}; do
                cpid="${pf%/*}"
                cst="${_RW_IDENT[$cpid]:-}"; cst="${cst%%$'\t'*}"
                [[ "$cst" =~ ^[0-9]+$ ]] || cst="?"
                case " $cur_writers " in *" $cpid:$cst "*) continue ;; esac
                cur_writers+="${cur_writers:+ }$cpid:$cst"
            done
        fi
        all_departed=1; numeric=1
        for w in $writers; do
            pid="${w%%:*}"; st="${w#*:}"
            [[ "$st" == "$w" ]] && st="?"
            [[ "$st" =~ ^[0-9]+$ ]] || numeric=0
            _rw_pid_departed "$pid" "$st" || all_departed=0
        done
        if (( ! all_departed )); then
            # Still tracked writers present. Adopt any current writer not
            # yet tracked, so when the paged writer later exits the
            # replacement's own exit is what closes the page.
            if [[ -n "$cur_writers" ]]; then
                for cw in $cur_writers; do
                    case " $writers " in *" $cw "*) ;; *) writers+="${writers:+ }$cw" ;; esac
                done
                _RW_PAGE_WRITERS[$gen]="$writers"
            fi
            unset "_RW_GONE_POLLS[$gen]"
            continue
        fi
        # An unseen file may still be held by a REPLACEMENT writer that
        # truncated it under the scan's floor: the scan omits it, and the
        # remembered descriptors above only cover the writers the page
        # named (review finding). Before closing on "no writer seen", check
        # every holder of this generation without the floor, bounded like
        # the scan. A writer found keeps the page open and is tracked; a
        # check that did not complete keeps it open unadopted (unknown,
        # never "nothing needs to be stopped").
        if (( ! seen )) && [[ -z "$cur_writers" ]]; then
            local holder_out holder_rc="" hp hfd holder_writers=""
            holder_out="$(_rw_gen_holders "$gen")" || holder_out="#rc unknown"
            while read -r hp hfd; do
                [[ -n "$hp" ]] || continue
                if [[ "$hp" == "#rc" ]]; then holder_rc="$hfd"; continue; fi
                case " $holder_writers " in *" $hp:? "*) continue ;; esac
                holder_writers+="${holder_writers:+ }$hp:?"
            done <<< "$holder_out"
            if [[ -n "$holder_writers" ]]; then
                cur_writers="$holder_writers"
            elif [[ ! "$holder_rc" =~ ^[01]$ ]]; then
                continue
            fi
        fi
        if [[ -n "$cur_writers" ]]; then
            # Every writer the page named has departed, yet a writer holds
            # the file now: a replacement took over (or the pid was reused
            # between polls, which _rw_pid_departed above established for
            # the paged generation). The page stays open -- it still names
            # a live runaway -- and tracking transfers to the current
            # writers, so their later exit closes it. Closing it here as
            # "writer exited; nothing needs to be stopped" would be false,
            # and _RW_PAGED would then suppress any later page for the
            # replacement's growth.
            _RW_PAGE_WRITERS[$gen]="$cur_writers"
            unset "_RW_GONE_POLLS[$gen]"
            continue
        fi
        raw="${_RW_PAGE_PATH[$gen]:-}"
        gone_file=0; probe_unknown=0
        if [[ -n "$raw" && "$raw" != "?" ]]; then
            probe_rc=0
            _rw_path_absent "$raw" || probe_rc=$?
            case "$probe_rc" in
                0) gone_file=1 ;;
                2) probe_unknown=1 ;;
            esac
        fi
        if (( probe_unknown )); then
            # The disappearance check could not be completed within its
            # bound: unknown, not gone. Defer the close to a later poll
            # rather than claiming the file is gone (or stopped) on a
            # lookup that never finished.
            continue
        fi
        stopped=0
        if (( seen )) && [[ -n "${_RW_PREV[$gen]:-}" && "${size_now[$gen]}" == "${_RW_PREV[$gen]}" ]]; then
            stopped=1
        fi
        # A writer with a known start time that is established gone cannot
        # come back, so an unseen file closes at once. Without one, a
        # writer that merely closed its file for a poll looks identical for
        # one poll: require the file itself gone, or a second such poll.
        if (( seen && ! stopped )); then
            unset "_RW_GONE_POLLS[$gen]"
            continue
        fi
        _RW_GONE_POLLS[$gen]=$(( ${_RW_GONE_POLLS[$gen]:-0} + 1 ))
        local gone_n=${_RW_GONE_POLLS[$gen]} fire=0
        if (( gone_file || stopped || (numeric && ! seen) || (gone_n >= 2 && ! seen) )); then
            fire=1
        fi
        (( fire )) || continue
        when="$(date -d "@${now}" '+%H:%M' 2>/dev/null)" || when="${now}"
        spath="$(_rw_show "$raw")"
        if (( gone_file )); then
            fileline="the file is gone"
        elif (( seen )); then
            fileline="the file has stopped growing at $(( ${size_now[$gen]} / 1048576 )) MB"
        else
            fileline="the file has stopped growing (no writer holds it open any more)"
        fi
        body="Update on ${spath}: the writer exited at ${when}; ${fileline}. Nothing needs to be stopped for it any more."
        title="Runaway file writer exited: ${spath##*/}"
        pkey="watchgod:runaway:${gen}"
        [[ -n "$page_ep" ]] && pkey+=":e${page_ep}"
        pkey+=":writer-exited"
        if _wg_page info "$title" "$body" "$pkey" "writer exited for runaway ${spath}"; then
            _RW_PAGE_CLOSED[$closedkey]=1
            unset "_RW_PAGE_WRITERS[$gen]" "_RW_PAGE_PATH[$gen]" "_RW_PAGE_EP[$gen]" "_RW_GONE_POLLS[$gen]"
            # Re-arm runaway paging so a later writer reopening and growing this
            # file triggers a new critical page with a fresh episode key.
            if [[ "${_RW_EP[$gen]:-}" == "$page_ep" ]]; then
                unset "_RW_PAGED[$gen]" "_RW_DUE[$gen]" "_RW_DUE[${gen}_observe]"
                _RW_EP[$gen]="$now"
            fi
            log INFO "runaway file ${spath}: writer exited at ${when}; ${fileline}"
        fi
    done
    return 0
}
