# shellcheck shell=bash
# Runaway-file detection for tmp_watchgod.sh.
#
# A disk does not fill on its own: some process is writing a file. The tiers
# in tmp_watchgod.sh see the free space fall; this file names the FILE and its
# WRITERS while they are still writing, on every watched filesystem.
#
# Why this exists. A Claude Code background task once wrote a 1.7 GB output file
# into the cc-tmp volume: a recursive grep whose search tree included that
# output, so it read its own output and wrote it out again. The volume's quota
# stopped it, every session's Bash failed with EDQUOT, and the daemon's writer
# attribution named the wrong process. /proc/<pid>/io charged the bytes to the
# session's `claude` process, while the descriptor holding the file belonged to
# the command's own shell. So the writer is taken from who holds the file open,
# never from I/O counters.
#
# It DETECTS and PAGES on every watched filesystem. It ACTS in one case only:
# a Claude Code Bash command's tasks/*.output in cc-tmp that is GROWING fast
# (the growth test, live this poll), while its domain is ORANGE or RED and the
# guardian is in act mode. Then it pauses that command (SIGSTOP: never the
# session, never a kill), records the pause for `scripts/watchgod thaw|kill`,
# and once every writer it paused is confirmed stopped, empties the file
# (keeping its last MB where there is room; a writer it missed only refills
# it, and is paused again). Nothing else is stopped or changed.
#
# One poll costs one size-filtered walk of /proc/*/fd. A file is followed only
# when it is held open FOR WRITING by a process this uid can see and has at
# least DG_RUNAWAY_MIN_MB ALLOCATED, and fdinfo is read only for those
# candidates. MEASURED on a live install: 30 ms for the filtered walk against
# 297 ms for reading every descriptor's fdinfo.
#
# Size is the space a file actually uses (allocated blocks), never its apparent
# length: a sparse file with a huge length and few blocks fills nothing (review
# finding).
#
# A file is RUNAWAY when either holds:
#   * it uses >= DG_RUNAWAY_PCT % of its domain's total, or
#   * it grows at >= DG_RUNAWAY_RATE_PCT % of that total per POLL_INTERVAL.
# Growth is normalised to POLL_INTERVAL, in bytes, not measured per poll: the
# fast poll is 6x shorter, and a per-poll test would see one sixth of the same
# writer's growth there, drop out of fast mode, and flap (review finding).
# Growth needs two sightings, so a file is never "fast" on its first poll.
# Growth of at least half the rate threshold asks for the fast poll interval.
#
# A file's identity is its GENERATION: device, inode and birth time (stat %W;
# 0 where the filesystem does not record it). Growth history, paging state and
# the page's dedupe key all use it, so a file replaced by another under a reused
# inode starts afresh instead of inheriting the old one's state (review
# finding). It is derived, never remembered: a restart re-sends the same dedupe
# key, which the alert drainer collapses. Known limit: an inode reused within
# the same second, or on a filesystem without birth times, shares a generation,
# and with it a paged file's state for up to DG_RUNAWAY_PAGED_FORGET_S.
#
# A file pages once per mode per EPISODE. An episode ends when a paged file is
# seen at half its size at the previous sighting or less (emptied, truncated,
# rotated by copy-truncate): the paged modes are cleared, and a refill pages
# again under its own key, "<generation>:e<start time>" (#3023). Never on the
# poll that ended it: a shrink is the cure, not a new runaway. Half, not "any
# decrease": allocated size moves a little on its own.
# A paged file is FOLLOWED: when the scan does not report it (it reports only
# files over the floor), its writers' descriptors from the last sighting are
# re-checked, and one that still leads to the same file, still open for
# writing, gives its size, however small. So a held file emptied is seen
# empty, never inferred from a later size (review finding: a refill within one
# poll was missed). A followed file under the floor updates the baseline and
# is never paged itself. Only when no writer was seen at all (the old writer
# gone, a new one truncating on open) is the size inferred on return: at least
# halfway down from its last size to the floor (review findings: a reopen a
# little smaller is not an empty file).
# What counts as a refill: growth fast enough for the growth threshold, or a
# CROSSING of the size threshold from below. A file still over the size
# threshold after its shrink is not paged again for its size until it has been
# seen under it (review finding: the size alone would re-page a file that was
# shrunk and left). Known limit, accepted: a file cut to a size still over the
# threshold that then regrows slowly is not paged again; one size page covers
# one stretch over the threshold.
# The first episode keeps the bare generation key, so a restart still collapses
# with the page it re-sends. Episodes live in memory: after a restart, a refill
# pages under the bare key, which the drainer suppresses while it still holds
# the first page (24 h) (accepted).
# A page that could not be queued stays DUE: its reason is kept and sent on the
# next poll even if the condition that raised it has passed (review finding: a
# crossing seen once, on a poll whose enqueue failed, was otherwise lost).
#
# A file out of sight keeps its last size and when it was measured, so a writer
# that closes its file for a poll and reopens it is judged against that
# baseline over the whole gap, not as a first sighting (#3024). An unpaged file
# is forgotten after DG_RUNAWAY_FORGET_S out of sight; a paged one only after
# DG_RUNAWAY_PAGED_FORGET_S, the alert drainer's dedupe window, so a writer that
# opens and closes its file cannot re-queue the page on every reappearance
# (review finding: during a delivery outage those copies would pile up), and a
# slow refill still finds the baseline that ends its episode.
#
# A page names each writer (program, pid, parent) and its owning Claude Code
# session, captured at the moment of the page: the writer may exit a moment
# later (a package installer downloading a large wheel into the temp root
# did, before anyone read its page), and an identity read later is a process
# that is gone. A page never shows a command line: it leaves the machine,
# and no scrubber catches every way a password can ride in arguments
# (attached short options such as `curl -ualice:secret`, or a credential
# inside a `bash -c` string), so there is deliberately no command-line text
# and no fallback of any kind to show when the ancestry read fails. The
# session is found by walking the writer's ancestry to its claude process
# (wg_proc.py pageinfo, through each writer's own /proc handle; its registry
# entry, else the --session-id that claude was started with), falling back
# to the session in the file's path when the ancestry has none: a file
# written directly under the temp root, like a package manager's scratch
# directory, carries no session in its path.
# When every writer a page named has exited and the file is gone or has
# stopped growing, a short follow-up closes that page, so nobody is told to
# stop a process that no longer exists.
#
# A holder's identity is read through ONE handle on its /proc entry
# (scripts/lib/wg_proc.py): the descriptor still leading to the file, the
# process's start time, its name and its parent all come from that process,
# never from a pid that was reused in between. _RW_IDENT[pid] holds what it
# read this poll ("starttime state comm ppid pcomm", tab-separated, "?" where
# it could not tell). Names are made safe for a page there: a process chooses
# its own name, and a newline in it could forge page lines. Without python3,
# or if the read does not finish, the holders are the ones the stat above
# found, with unknown identity and control bytes removed from their names.
#
# Pure functions; at source time it only loads gnu_timeout.sh. DG_PROC (default
# /proc) lets the tests point the walk at a fake process table.

# shellcheck source=scripts/lib/gnu_timeout.sh
. "$(dirname "${BASH_SOURCE[0]}")/gnu_timeout.sh"

DG_RUNAWAY_PCT=25
DG_RUNAWAY_RATE_PCT=5
DG_RUNAWAY_MIN_MB=50
# Bound on the /proc walk: it stats every held file, and one on a hung network
# mount must not stall the poll loop (OOM capture included). -k: a find stuck
# in uninterruptible sleep ignores the TERM.
DG_RUNAWAY_SCAN_TIMEOUT_S=10
# A page lists at most this many distinct writers, then "+N more". One line
# each is about 60 characters, so the page stays well inside a chat message.
DG_RUNAWAY_MAX_HOLDERS=20
# An unpaged file's state outlives its absence by this long.
DG_RUNAWAY_FORGET_S=3600
# A paged file's state outlives its absence by this long: the alert drainer's
# dedupe window (governance's 24 h default for queued alerts). Forgotten
# sooner, a refill would re-send the bare key while the drainer still holds it.
DG_RUNAWAY_PAGED_FORGET_S=86400

# Per generation (device:inode:birth): space used at the previous poll, when it
# was last seen, and the modes it has been paged in.
declare -gA _RW_PREV=() _RW_LAST=() _RW_PAGED=()
# Per generation: when its current episode began, for every episode after the
# first (unset for the first one).
declare -gA _RW_EP=()
# Per generation: the writers' descriptors ("pid/fd ...") it was last seen
# through, to follow it once paged. Per generation AND mode ("<gen><mode tag>"):
# the reason of a page that could not be queued, sent on a later poll in that
# mode only, and cleared only by that mode's page.
declare -gA _RW_LINKS=() _RW_DUE=()
# Per generation: the writers a runaway page named ("pid:start ...", start
# "?" where it could not be read) and the file's raw path, remembered so a
# later poll can close the page when those writers have exited. Per
# generation and mode/episode ("<gen><mode tag>:<episode>"): its follow-up
# has been sent. _RW_GONE_POLLS counts consecutive polls with every paged
# writer gone, the file unseen and still on disk (see the follow-up below).
declare -gA _RW_PAGE_WRITERS=() _RW_PAGE_PATH=() _RW_PAGE_CLOSED=() _RW_GONE_POLLS=()
# Per pid, at page time only: its nearest claude ancestor's pid, and the
# session that ancestor holds. (Never its command line: see the header.)
declare -gA _RW_ANCESTOR_CLAUDE=() _RW_ANCESTOR_SESSION=()
# When a baseline in _RW_PREV is older than the last poll: a file an
# incomplete walk did not report keeps its last size and the time it was
# measured, so growth is still judged against it (review finding).
declare -gA _RW_PREV_AT=()
_RW_PREV_T=0
# Per pid, this poll only: the identity wg_proc.py read (see the header).
declare -gA _RW_IDENT=()
_RW_PROC_PY="${BASH_SOURCE[0]%/*}/wg_proc.py"
# Set by wg_runaway_check: 1 when some file grew fast enough to want 5 s polls.
# shellcheck disable=SC2034  # read by check_disks in tmp_watchgod.sh
RUNAWAY_FAST=0

_rw_writer() {
    # 0 when descriptor $2 of pid $1 is open for writing. fdinfo's flags are
    # octal; read access only (O_RDONLY: the low two bits are 0) is not a
    # writer, whatever the file is doing.
    local rest flags=""
    while read -r rest; do
        [[ "$rest" == flags:* ]] && { flags="${rest#flags:}"; flags="${flags//[[:space:]]/}"; break; }
    done 2>/dev/null < "${DG_PROC:-/proc}/$1/fdinfo/$2" || true   # stderr first: a vanished pid stays quiet
    [[ "$flags" =~ ^[0-7]+$ ]] && (( (8#$flags & 3) != 0 ))
}

_rw_scan() {
    # One line per descriptor held open FOR WRITING on a regular file using at
    # least DG_RUNAWAY_MIN_MB: "<dev:ino> <allocated bytes> <pid> <fd> <dev>".
    # The last line is "#rc <status>": anything above 1 means the walk did not
    # complete, so the caller says so instead of reading silence as "no
    # runaway file".
    local proc="${DG_PROC:-/proc}" key blocks path pid fd listing rc=0 min_b
    min_b=$(( DG_RUNAWAY_MIN_MB * 1048576 ))
    # find exits 1 on the unreadable descriptors of other users' processes,
    # which is normal. Anything above 1 (a timeout's 124, or 125-127 and a
    # signal) means the walk did not complete. A killed find also loses output
    # it had found but not yet flushed, so a timed-out walk may miss files it
    # had already reached. -size (apparent length) is only a cheap prefilter
    # and %b (512-byte blocks) decides. A file preallocated past its length
    # (fallocate --keep-size) is missed; a runaway writer appends, so its
    # length leads its allocation.
    listing="$(timeout -k 2 "$DG_RUNAWAY_SCAN_TIMEOUT_S" find -L "$proc"/[0-9]*/fd -mindepth 1 -maxdepth 1 -type f \
                   -size +"$(( DG_RUNAWAY_MIN_MB - 1 ))"M -printf '%D:%i %b %p\n' 2>/dev/null)" || rc=$?
    while read -r key blocks path; do
        [[ -n "$key" && "$blocks" =~ ^[0-9]+$ ]] || continue
        (( blocks * 512 >= min_b )) || continue
        [[ "$path" =~ /([0-9]+)/fd/([0-9]+)$ ]] || continue
        pid="${BASH_REMATCH[1]}"; fd="${BASH_REMATCH[2]}"
        _rw_writer "$pid" "$fd" || continue
        printf '%s %s %s %s %s\n' "$key" "$(( blocks * 512 ))" "$pid" "$fd" "${key%%:*}"
    done <<< "$listing"
    # The status rides the same stdout as the data: a status file would fail to
    # write on a full disk, which is exactly when this must still work.
    printf '#rc %s\n' "$rc"
    return 0
}

_rw_gen_holders() {
    # $1 generation ("dev:ino:birth"). One "pid fd" line per descriptor still
    # leading to that file and open FOR WRITING, whatever its size: the scan's
    # floor must not hide a replacement writer that truncated a paged file
    # under it (review finding). Same bounded walk and status convention as
    # _rw_scan ("#rc <status>" last; above 1 means the walk did not complete).
    local proc="${DG_PROC:-/proc}" key path pid fd listing rc=0 want="${1%:*}"
    listing="$(timeout -k 2 "$DG_RUNAWAY_SCAN_TIMEOUT_S" find -L "$proc"/[0-9]*/fd -mindepth 1 -maxdepth 1 -type f \
                   -printf '%D:%i %p\n' 2>/dev/null)" || rc=$?
    while read -r key path; do
        [[ -n "$key" && "$key" == "$want" ]] || continue
        [[ "$path" =~ /([0-9]+)/fd/([0-9]+)$ ]] || continue
        pid="${BASH_REMATCH[1]}"; fd="${BASH_REMATCH[2]}"
        _rw_writer "$pid" "$fd" || continue
        printf '%s %s\n' "$pid" "$fd"
    done <<< "$listing"
    printf '#rc %s\n' "$rc"
    return 0
}

wg_canon() {
    # $1 with every symlink resolved, or $1 itself when it cannot be resolved.
    # /proc reports a held file by its resolved path, so a watched root must be
    # compared in the same form (review finding: a symlinked cc-tmp matched no
    # root and was judged against the root disk's total).
    local c
    c="$(cd -P -- "$1" 2>/dev/null && pwd -P)" || c=""
    printf '%s' "${c:-$1}"
}

_rw_domain_for() {
    # $1 device number, $2 resolved file path, $3 the domains ("key dev total
    # path" lines, paths canonical). Prints "key total dpath" of the domain on
    # that device whose root is the longest prefix of the file's path. With no
    # matching root, only a filesystem-wide domain (a mount key, "<dev>m…")
    # may stand in, never a quota domain ("<dev>q…"): a quota bounds only its
    # own tree, and judging an outside file by it pages falsely (review
    # finding). Prints nothing when neither exists.
    local fdev="$1" fpath="$2" domains="$3" k d t dp best="" bestlen=-1 fallback=""
    while read -r k d t dp; do
        [[ -n "$k" && "$d" == "$fdev" ]] || continue
        [[ -z "$fallback" && "$k" == "${d}m"* ]] && fallback="$k $t $dp"
        if [[ "$fpath" == "$dp" || "$fpath" == "$dp"/* || "$dp" == / ]]; then
            if (( ${#dp} > bestlen )); then best="$k $t $dp"; bestlen=${#dp}; fi
        fi
    done <<< "$domains"
    # The fallback's own root is some other watched path on that filesystem;
    # label it with the file's mount point instead, so the page names where
    # the file is (the total, and so the percentage, are the same).
    if [[ -z "$best" && -n "$fallback" ]]; then
        local mnt
        mnt="$(timeout -k 1 2 stat -c %m -- "${fpath%/*}" 2>/dev/null)" || mnt=""
        [[ -n "$mnt" ]] && fallback="${fallback%% *} $(cut -d' ' -f2 <<< "$fallback") ${mnt}"
    fi
    printf '%s\n' "${best:-$fallback}"
}

_rw_show() {
    # $1 made safe for a page or a log line: a file name is chosen by whoever
    # created the file, and a newline, a Unicode line separator or a bidi
    # control in it could forge or disguise page lines (review finding). The
    # same sanitiser as the process names; printable ASCII only without it.
    local out
    if out="$(printf '%s' "$1" | timeout -k 1 5 python3 -I -S "$_RW_PROC_PY" - safe 2>/dev/null)" \
            && [[ -n "$out" ]]; then
        printf '%s' "$out"
    else
        printf '%s' "$1" | LC_ALL=C tr -c '[:print:]' '?'
    fi
}

_rw_holders() {
    # One line per distinct holder: "pid comm (parent ppid: comm)". Never the
    # command line: arguments can carry credentials, and the page leaves the
    # machine (review finding, P1).
    # Names come from the identity read through the holder's own /proc handle
    # (_RW_IDENT); without one, from comm with everything but printable
    # ASCII replaced (any locale: a multibyte line separator or bidi control
    # must not reach the page either).
    # _RW_HOLDERS_MAP names the identity map to read (default _RW_IDENT, the
    # runaway scan's); a caller with identities of its own passes its map. With
    # _RW_HOLDERS_STRICT=1 the map is complete: a pid it lacks was dropped by
    # the handle-based read (exited, or its descriptor moved), so it is shown
    # unknown rather than read by path, where a reused pid would lend its name.
    local proc="${DG_PROC:-/proc}" pid comm ppid pcomm
    local -n _rw_idmap="${_RW_HOLDERS_MAP:-_RW_IDENT}"
    for pid in "$@"; do
        if [[ -n "${_rw_idmap[$pid]:-}" ]]; then
            IFS=$'\t' read -r _ _ comm ppid pcomm <<< "${_rw_idmap[$pid]}"
        elif [[ "${_RW_HOLDERS_STRICT:-0}" == 1 ]]; then
            comm="?"; ppid="?"; pcomm="?"
        else
            comm="$(cat "$proc/$pid/comm" 2>/dev/null)" || comm="?"
            ppid="$(awk '/^PPid:/ { print $2; exit }' "$proc/$pid/status" 2>/dev/null)" || ppid=""
            pcomm="?"
            [[ "$ppid" =~ ^[0-9]+$ ]] && pcomm="$(cat "$proc/$ppid/comm" 2>/dev/null)" || true
            comm="$(printf '%s' "$comm" | LC_ALL=C tr -c '[:print:]' '?')"
            pcomm="$(printf '%s' "$pcomm" | LC_ALL=C tr -c '[:print:]' '?')"
        fi
        printf '  pid %s %s (parent %s: %s)\n' "$pid" "${comm:-?}" "${ppid:-?}" "${pcomm:-?}"
    done
}

_rw_page_info() {
    # Fill _RW_ANCESTOR_CLAUDE and _RW_ANCESTOR_SESSION for the writer pids
    # in $@, read at page time through each writer's own /proc handle
    # (wg_proc.py pageinfo: pid, start, claude pid, claude start, session).
    # No command line is read or shown, on success or on failure: a failed
    # read (no python3, an error, a timeout) leaves the maps empty for that
    # pid, and the page falls back to the plain holder lines and the path's
    # session: never a guess, and never text processed by a weaker scrubber.
    _RW_ANCESTOR_CLAUDE=(); _RW_ANCESTOR_SESSION=()
    [[ -n "$*" ]] || return 0
    local pid st in="" out line p_pid cpid sess rest
    local -a f=()
    for pid in "$@"; do
        st="${_RW_IDENT[$pid]:-}"; st="${st%%$'\t'*}"
        [[ "$st" =~ ^[0-9]+$ ]] || st="-"
        in+="${pid} ${st}"$'\n'
    done
    if [[ -n "$in" ]] && command -v python3 >/dev/null 2>&1; then
        if out="$(timeout -k 2 "$DG_RUNAWAY_SCAN_TIMEOUT_S" python3 -I -S "$_RW_PROC_PY" "${DG_PROC:-/proc}" pageinfo \
                      <<< "$in" 2>/dev/null)"; then
            # Split each row on tabs EXPLICITLY, preserving empty fields:
            # `IFS=$'\t' read` treats tab as IFS whitespace, so adjacent
            # tabs collapse and an empty field shifts every later column
            # (a known session was once shown as a claude pid). Fields
            # before the session are "-" placeholders in pageinfo's rows,
            # and this split keeps them where they belong even if a field
            # is empty.
            while IFS= read -r line || [[ -n "$line" ]]; do
                f=(); rest="$line"
                while [[ "$rest" == *$'\t'* ]]; do
                    f+=("${rest%%$'\t'*}"); rest="${rest#*$'\t'}"
                done
                f+=("$rest")
                p_pid="${f[0]:-}"
                if (( ${#f[@]} >= 6 )); then
                    # A legacy six-field row (pid start cmdline claude
                    # claude-start session): the cmdline column is dropped
                    # unread, but its position is preserved by the split
                    # above, so an empty cmdline cannot shift the rest.
                    cpid="${f[3]:-}"; sess="${f[5]:-}"
                else
                    cpid="${f[2]:-}"; sess="${f[4]:-}"
                fi
                [[ "$p_pid" =~ ^[0-9]+$ ]] || continue
                [[ "$cpid" =~ ^[0-9]+$ ]] && _RW_ANCESTOR_CLAUDE[$p_pid]="$cpid"
                [[ -n "$sess" ]] && _RW_ANCESTOR_SESSION[$p_pid]="$sess"
            done <<< "$out"
            return 0
        fi
        _wg_warn_once rw_pageinfo_fail "runaway-file ancestry read failed; its page names writers without their owning session"
    fi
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
    local gen writers w pid st all_departed numeric seen gone_file probe_unknown probe_rc stopped when spath fileline body title pkey closedkey raw cur_writers pf cpid cst cw
    for gen in "${!_RW_PAGE_WRITERS[@]}"; do
        [[ -n "${_RW_PAGED[$gen]:-}" ]] || continue
        closedkey="${gen}${pg}:${_RW_EP[$gen]:-0}"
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
        [[ -n "${_RW_EP[$gen]:-}" ]] && pkey+=":e${_RW_EP[$gen]}"
        pkey+=":writer-exited"
        if _wg_page info "$title" "$body" "$pkey" "writer exited for runaway ${spath}"; then
            _RW_PAGE_CLOSED[$closedkey]=1
            unset "_RW_GONE_POLLS[$gen]"
            log INFO "runaway file ${spath}: writer exited at ${when}; ${fileline}"
        fi
    done
    return 0
}

wg_deleted_holders() {
    # $1 device number, $2 watched path. Prints a block naming the processes
    # that hold DELETED files under that path on that device, largest first,
    # or nothing when they hold under 1 MB. Space held this way is invisible
    # to du: SQLite unlinks its spill files the moment it creates them, so a
    # spill filling a volume looks, by du, like a volume with nothing in it
    # (MEASURED on a live install: 40 MB free while du of the tree summed to
    # about 1.4 GB of a 2 GB quota). Link count 0 is the filter, so no
    # descriptor's target is read unless it is already deleted. Own-uid
    # processes only, like every other attribution here. Names come from
    # _rw_holders, never a command line.
    # $1 is the domain key (or a bare device number). A mount key ("<dev>m…")
    # is the whole filesystem, so nothing is narrowed by path: its path is only
    # the FIRST watched path on that device, and the file filling it may sit
    # under another (as _rw_domain_for treats it). A quota key ("<dev>q…") or
    # a bare number bounds its own tree, so only files under $2 count.
    local key="$1" fdev root proc="${DG_PROC:-/proc}" listing rc=0 d ino b link pid tgt filter=1
    fdev="${key%%[qm]*}"
    [[ "$key" == "${fdev}m"* ]] && filter=0
    root="$(wg_canon "$2")"
    listing="$(timeout -k 2 "$DG_RUNAWAY_SCAN_TIMEOUT_S" find -L "$proc"/[0-9]*/fd -mindepth 1 -maxdepth 1 \
                   -type f -links 0 -printf '%D %i %b %p\n' 2>/dev/null)" || rc=$?
    # Bytes per holder count every descriptor it holds the file through; the
    # headline total counts each deleted file (device, inode) once, so a file a
    # parent and child both inherited is not reported twice (review finding).
    local -A bytes_of=() files_of=() seen=()
    local cand=""
    local total=0 n=0
    while read -r d ino b link; do
        [[ "$d" == "$fdev" && "$b" =~ ^[0-9]+$ && "$ino" =~ ^[0-9]+$ ]] || continue
        [[ "$link" =~ /([0-9]+)/fd/([0-9]+)$ ]] || continue
        pid="${BASH_REMATCH[1]}"
        local cfd="${BASH_REMATCH[2]}"
        if (( filter )) && [[ "$root" != / ]]; then
            tgt="$(readlink -- "$link" 2>/dev/null)" || continue
            tgt="${tgt% (deleted)}"
            [[ "$tgt" == "$root"/* ]] || continue
        fi
        cand+="${d}:${ino} ${pid} ${cfd}"$'\n'
        bytes_of[$pid]=$(( ${bytes_of[$pid]:-0} + b * 512 ))
        files_of[$pid]=$(( ${files_of[$pid]:-0} + 1 ))
        if [[ -z "${seen[$ino]:-}" ]]; then
            seen[$ino]=1; total=$(( total + b * 512 )); n=$(( n + 1 ))
        fi
    done <<< "$listing"
    # A walk that did not complete is reported whatever it found: a killed find
    # loses output it had not flushed, so a small or empty total proves nothing
    # (review finding).
    if (( total < 1048576 )); then
        (( rc <= 1 )) || printf 'Deleted-file scan under %s did not complete (status %s): a holder of deleted files may be missing from this page.\n' \
            "$(_rw_show "$root")" "$rc"
        return 0
    fi
    # Identities read now, through each holder's own /proc handle (the descriptor
    # that still leads to the deleted file), never the runaway scan's cache from
    # an earlier poll: a holder may have exec'd or renamed itself since (review
    # finding). Without python3, or if the read fails, _rw_holders reads /proc
    # directly, which is current too. "openers", not "holders": a reader keeps a
    # deleted file's space too, and the runaway scan's writer filter would leave
    # it out of the strict map and print it as "?" (review finding).
    local -A fresh_ident=()
    local strict=0
    if [[ -n "$cand" ]] && command -v python3 >/dev/null 2>&1; then
        local idout fk fp fst fstate fcomm fppid fpcomm
        if idout="$(timeout -k 2 "$DG_RUNAWAY_SCAN_TIMEOUT_S" python3 -I -S "$_RW_PROC_PY" "$proc" openers \
                        <<< "$cand" 2>/dev/null)"; then
            while IFS=$'\t' read -r fk fp fst fstate fcomm fppid fpcomm; do
                [[ -n "$fk" && "$fp" =~ ^[0-9]+$ ]] || continue
                # shellcheck disable=SC2034  # read by name through _RW_HOLDERS_MAP below
                fresh_ident[$fp]="${fst}"$'\t'"${fstate}"$'\t'"${fcomm}"$'\t'"${fppid}"$'\t'"${fpcomm}"
            done <<< "$idout"
            strict=1
        fi
    fi
    printf 'Deleted but still open under %s: %s MB in %s file(s), invisible to du. Held by:\n' \
        "$(_rw_show "$root")" "$(( total / 1048576 ))" "$n"
    # The five largest holders of at least 1 MB each, then one line for the
    # rest, so small holders (a runtime's own scratch files) do not bury the
    # one filling the disk.
    local shown=0 rest=0 rest_b=0 line
    while read -r b pid; do
        [[ -n "$pid" ]] || continue
        if (( shown == 5 || b < 1048576 )); then
            rest=$(( rest + 1 )); rest_b=$(( rest_b + b )); continue
        fi
        line="$(_RW_HOLDERS_MAP=fresh_ident _RW_HOLDERS_STRICT=$strict _rw_holders "$pid")"
        printf '%s: %s MB in %s file(s)\n' "$line" "$(( b / 1048576 ))" "${files_of[$pid]}"
        shown=$(( shown + 1 ))
    done < <(for pid in "${!bytes_of[@]}"; do printf '%s %s\n' "${bytes_of[$pid]}" "$pid"; done | sort -rn)
    (( rest == 0 )) || printf '  and %s more process(es) holding %s MB between them\n' "$rest" "$(( rest_b / 1048576 ))"
    (( rc <= 1 )) || printf '  (the /proc walk did not complete: status %s, so this list may be short)\n' "$rc"
    return 0
}

_rw_episode_open() {
    # $1 generation, $2 now. The file's episode ended: page it again from here.
    unset "_RW_PAGED[$1]" "_RW_DUE[$1]" "_RW_DUE[${1}_observe]" \
          "_RW_PAGE_WRITERS[$1]" "_RW_PAGE_PATH[$1]" "_RW_GONE_POLLS[$1]"
    local k
    for k in "${!_RW_PAGE_CLOSED[@]}"; do [[ "$k" == "$1"* ]] && unset "_RW_PAGE_CLOSED[$k]"; done
    _RW_EP[$1]="$2"
}

_rw_session_of() {
    # The Claude Code session that owns a resolved path under cc-tmp, or nothing.
    local path="$1" root
    root="$(wg_canon "$CC_TMP_DIR")/"
    [[ "$path" == "$root"claude-* ]] || return 0
    local rel="${path#"$root"}"
    local -a part
    IFS=/ read -r -a part <<< "$rel"
    # claude-<uid>/<project>/<session>/…: a file directly in <project> has none.
    (( ${#part[@]} >= 4 )) && printf '%s' "${part[2]}"
    return 0
}

wg_runaway_check() {
    # $1: the watched domains of this poll, one "key dev total_mb path" per
    # line, paths canonical (check_disks builds it). Pages each runaway file
    # once per mode.
    local domains="$1" now key size pid fd dev
    now="$(date +%s)"
    RUNAWAY_FAST=0
    _rw_flush_pending
    local -A size_of=() dev_of=() fds_of=()
    local scan scan_rc=""
    scan="$(_rw_scan)" || scan="#rc unknown"
    while read -r key size pid fd dev; do
        [[ -n "$key" ]] || continue
        if [[ "$key" == "#rc" ]]; then scan_rc="$size"; continue; fi
        size_of[$key]="$size"; dev_of[$key]="$dev"
        fds_of[$key]="${fds_of[$key]:-}${fds_of[$key]:+ }$pid/$fd"
    done <<< "$scan"
    # Paged (or between episodes) and not reported: follow it through the
    # descriptors it was last seen through. Its size comes from the stat below.
    local gen pf
    local -A follow=()
    for gen in "${!_RW_LINKS[@]}"; do
        [[ -n "${_RW_PAGED[$gen]:-}${_RW_EP[$gen]:-}" ]] || continue
        key="${gen%:*}"
        [[ -n "${size_of[$key]:-}" && -z "${follow[$key]:-}" ]] && continue
        # An inode reused while an older generation is still remembered has
        # two candidates: follow both, and let the stat's birth time say which
        # one the descriptor leads to (review finding).
        size_of[$key]=0; dev_of[$key]="${key%%:*}"
        for pf in ${_RW_LINKS[$gen]}; do
            [[ " ${fds_of[$key]:-} " == *" $pf "* ]] || fds_of[$key]="${fds_of[$key]:-}${fds_of[$key]:+ }$pf"
        done
        follow[$key]="${follow[$key]:-}${follow[$key]:+ }$gen"
    done
    local walk_ok=1
    if [[ ! "$scan_rc" =~ ^[01]$ ]]; then
        walk_ok=0
        log WARN "runaway-file walk of /proc did not complete (status ${scan_rc:-missing}; timeout ${DG_RUNAWAY_SCAN_TIMEOUT_S} s) — files it did not report were not checked this poll"
    fi

    local dt pg path dom dkey dtotal dpath size_mb raw_b norm_b why sid body grew
    local link id birth blk pfpid st_line st_rc=0 opened vlinks
    local -A size_now=() st_of=()
    local -a holders links=()
    pg="$(_wg_mode_tag)"
    # Every descriptor is re-checked in ONE bounded stat: a held file on a
    # network or FUSE mount that stalled after the walk must not hang the poll
    # loop (review finding). /proc readlink never touches the target's
    # filesystem; stat -L does. stat exits 1 when some link is gone (normal).
    for key in "${!fds_of[@]}"; do
        for pf in ${fds_of[$key]}; do links+=("${DG_PROC:-/proc}/${pf%/*}/fd/${pf#*/}"); done
    done
    if (( ${#links[@]} )); then
        while IFS=$'\t' read -r link st_line; do
            [[ -n "$link" ]] && st_of[$link]="$st_line"
        done < <(rc=0
                 timeout -k 2 "$DG_RUNAWAY_SCAN_TIMEOUT_S" stat -L -c $'%n\t%d:%i %W %b' -- "${links[@]}" 2>/dev/null || rc=$?
                 printf '#rc\t%s\n' "$rc")
        st_rc="${st_of["#rc"]:-unknown}"
        if [[ ! "$st_rc" =~ ^[01]$ ]]; then
            walk_ok=0
            log WARN "runaway-file revalidation did not complete (status ${st_rc}; timeout ${DG_RUNAWAY_SCAN_TIMEOUT_S} s) — files were not revalidated this poll (a killed stat loses its buffered output)"
        fi
    fi
    # Bind each holder still pointing at its file to the process behind it:
    # one python3 run per poll, under the same bound as the stat (it stats the
    # descriptors again). bound[key pid] marks a holder it confirmed. If it did
    # not run to completion, holders stay as the stat above found them.
    local -A bound=()
    local bound_ok=0 cand="" ncand=0 bk bp bst bstate bcomm bppid bpcomm
    _RW_IDENT=()
    for key in "${!fds_of[@]}"; do
        for pf in ${fds_of[$key]}; do
            read -r id _ <<< "${st_of["${DG_PROC:-/proc}/${pf%/*}/fd/${pf#*/}"]:-}" || id=""
            [[ "$id" == "$key" ]] || continue
            cand+="${key} ${pf%/*} ${pf#*/}"$'\n'
            ncand=$(( ncand + 1 ))
        done
    done
    # Never silent (review finding): a read that fails leaves the writers
    # unbound, and one that confirms nobody hides every file this poll.
    if [[ -n "$cand" ]]; then
        local idout id_rc=0
        if ! command -v python3 >/dev/null 2>&1; then
            _wg_warn_once rw_ident_nopy "runaway-file identity read skipped: no python3; writers are named without their start time"
        elif idout="$(timeout -k 2 "$DG_RUNAWAY_SCAN_TIMEOUT_S" python3 -I -S "$_RW_PROC_PY" "${DG_PROC:-/proc}" holders \
                          <<< "$cand" 2>/dev/null)"; then
            bound_ok=1
            while IFS=$'\t' read -r bk bp bst bstate bcomm bppid bpcomm; do
                [[ -n "$bk" && "$bp" =~ ^[0-9]+$ ]] || continue
                bound["$bk $bp"]=1
                _RW_IDENT[$bp]="${bst}"$'\t'"${bstate}"$'\t'"${bcomm}"$'\t'"${bppid}"$'\t'"${bpcomm}"
            done <<< "$idout"
            (( ${#bound[@]} )) || log WARN "runaway-file identity read confirmed none of the ${ncand} writers the stat found; the files only they hold are not checked this poll"
        else
            id_rc=$?
            _wg_warn_once "rw_ident_rc${id_rc}" "runaway-file identity read failed (status ${id_rc}; timeout ${DG_RUNAWAY_SCAN_TIMEOUT_S} s); writers are named without their start time"
        fi
    fi
    for key in "${!size_of[@]}"; do
        # Every descriptor is re-checked: since the walk, one may have been
        # closed, its number reused, or its process gone. A holder counts only
        # through a descriptor that still leads to the file measured, each
        # holder once (review findings). No such descriptor: skip the file.
        link=""; birth=""; blk=""; holders=(); vlinks=""
        local -A counted=()
        for pf in ${fds_of[$key]}; do
            pfpid="${pf%/*}"
            local l="${DG_PROC:-/proc}/${pfpid}/fd/${pf#*/}" b="" k=""
            read -r id b k <<< "${st_of[$l]:-}" || id=""
            [[ "$id" == "$key" ]] || continue
            # Not confirmed through its own /proc handle: closed, exited, or
            # its pid reused since the stat.
            (( bound_ok )) && [[ -z "${bound["$key $pfpid"]:-}" ]] && continue
            # A followed descriptor must still be a writer's: the same number
            # reopened read-only is not the writer that was paged (review
            # finding). The scan already checked its own.
            [[ -n "${follow[$key]:-}" ]] && ! _rw_writer "$pfpid" "${pf#*/}" && continue
            [[ -n "$link" ]] || { link="$l"; birth="$b"; blk="$k"; }
            # Once each: two generations' lists can name the same descriptor
            # (review finding: the copies grew by one every poll).
            [[ " $vlinks " == *" $pf "* ]] && continue
            vlinks+="${vlinks:+ }$pf"
            [[ -n "${counted[$pfpid]:-}" ]] && continue
            counted[$pfpid]=1
            holders+=("$pfpid")
        done
        unset counted
        [[ -n "$link" ]] || continue
        [[ "$birth" =~ ^[0-9]+$ ]] || birth=0
        gen="${key}:${birth}"
        if [[ -n "${follow[$key]:-}" ]]; then
            # Followed: only the same generation, and its size from the stat.
            [[ " ${follow[$key]} " == *" $gen "* && "$blk" =~ ^[0-9]+$ ]] || continue
            size_of[$key]=$(( blk * 512 ))
        fi
        _RW_LAST[$gen]=$now
        _RW_LINKS[$gen]="$vlinks"
        size_now[$gen]="${size_of[$key]}"
        # Down to half its size at the previous sighting since it was paged:
        # that episode is over. Back after a poll with NO writer seen (a
        # carried baseline: neither scanned nor followed), half of a small
        # baseline can never be seen (the scan stops at the floor), so it must
        # be at least halfway down from its baseline to the floor: a writer
        # that exits and a new one that truncates and refills is the case
        # (review finding); a file merely reopened a little smaller is not.
        opened=0
        if [[ -n "${_RW_PAGED[$gen]:-}" && -n "${_RW_PREV[$gen]:-}" ]] \
                && { (( ${size_of[$key]} * 2 <= ${_RW_PREV[$gen]} )) \
                     || { [[ -n "${_RW_PREV_AT[$gen]:-}" ]] \
                          && (( ${size_of[$key]} * 2 <= ${_RW_PREV[$gen]} + DG_RUNAWAY_MIN_MB * 1048576 )); }; }; then
            _rw_episode_open "$gen" "$now"
            opened=1
        fi
        # A followed file under the scan's floor only moves the baseline.
        [[ -n "${follow[$key]:-}" ]] && (( ${size_of[$key]} < DG_RUNAWAY_MIN_MB * 1048576 )) && continue
        path="$(readlink -- "$link" 2>/dev/null)" || path="?"
        dom="$(_rw_domain_for "${dev_of[$key]}" "${path% (deleted)}" "$domains")"
        [[ -n "$dom" ]] || continue   # not on a watched filesystem
        read -r dkey dtotal dpath <<< "$dom"
        [[ "$dtotal" =~ ^[0-9]+$ ]] && (( dtotal > 0 )) || continue
        size_mb=$(( ${size_of[$key]} / 1048576 ))
        raw_b=-1; norm_b=-1
        dt=$(( now - ${_RW_PREV_AT[$gen]:-$_RW_PREV_T} ))
        if [[ -n "${_RW_PREV[$gen]:-}" ]] && (( _RW_PREV_T > 0 && dt > 0 )); then
            raw_b=$(( ${size_of[$key]} - ${_RW_PREV[$gen]} ))
            (( raw_b >= 0 )) && norm_b=$(( raw_b * POLL_INTERVAL / dt ))
        fi
        why=""
        # Between episodes (opened, not yet paged), the size counts only on a
        # crossing: it was under the threshold at the previous sighting, in
        # the same whole MB as the test below (review finding: exact bytes here
        # could call a file "over" that the size test calls "under").
        local size_armed=1
        if [[ -n "${_RW_EP[$gen]:-}" && -z "${_RW_PAGED[$gen]:-}" && -n "${_RW_PREV[$gen]:-}" ]] \
                && (( ${_RW_PREV[$gen]} / 1048576 * 100 >= DG_RUNAWAY_PCT * dtotal )); then
            size_armed=0
        fi
        local over=0
        if (( size_armed && size_mb * 100 >= DG_RUNAWAY_PCT * dtotal )); then
            over=1
            why="it alone uses $(( size_mb * 100 / dtotal ))% of ${dpath} (threshold ${DG_RUNAWAY_PCT}%)"
        fi
        grew=0
        if (( norm_b >= 0 && norm_b * 100 >= DG_RUNAWAY_RATE_PCT * dtotal * 1048576 )); then
            grew=1
            why="${why}${why:+; }it grew $(( raw_b / 1048576 )) MB in ${dt} s, $(( norm_b * 100 / (dtotal * 1048576) ))% of ${dpath} per ${POLL_INTERVAL} s (threshold ${DG_RUNAWAY_RATE_PCT}%)"
        fi
        if (( norm_b >= 0 && norm_b * 200 >= DG_RUNAWAY_RATE_PCT * dtotal * 1048576 )); then
            # shellcheck disable=SC2034  # read by check_disks in tmp_watchgod.sh
            RUNAWAY_FAST=1
        fi
        # Due in THIS mode only: an observe page never stands in for the one
        # an acting poll owes (review finding).
        if [[ -z "$why" && -n "${_RW_DUE[$gen$pg]:-}" ]]; then
            why="${_RW_DUE[$gen$pg]} (found at an earlier poll, whose page could not be queued)"
        fi
        # The response, every poll while it holds: only for a Claude Code task
        # output, only once its domain is ORANGE or RED, and only when it is
        # GROWING fast this poll or every writer of it is one this guardian
        # paused (its emptying is still owed, whatever its size: review
        # finding, a paused file under the size threshold was never retried).
        # Never on size alone otherwise: a writer someone thawed would be
        # paused again for the size it left behind. The one size exception: a
        # file over the size threshold within the episode this guardian's own
        # emptying opened, whose size was all written after it (review
        # finding: a missed writer refilling slowly). Never on a reason carried
        # from an earlier poll, and never on the poll that opened an episode.
        _RW_ACTED=""; _RW_PAUSED_NOW=0; _RW_EMPTIED=0; _RW_OWED=0
        if (( ! opened )) && [[ "${RW_TIER[$dkey]:-}" == orange || "${RW_TIER[$dkey]:-}" == red ]] \
                && _rw_task_output "$path" \
                && { (( grew )) \
                     || { (( over )) && [[ -n "${_RW_EP[$gen]:-}" && "${_RW_EMPTIED_EP[$gen]:-}" == "${_RW_EP[$gen]}" ]]; } \
                     || { _rw_all_paused "$key" "${holders[@]}" && _RW_OWED=1; }; }; then
            if (( ! WATCHGOD_ACT )); then
                _wg_warn_once "rw_obs_${gen}" "OBSERVE: would pause the command writing $(_rw_show "$path") (pid ${holders[*]})"
            elif (( ! walk_ok )); then
                log WARN "runaway $(_rw_show "$path"): not paused this poll: the /proc walk did not complete"
            else
                _rw_respond "$gen" "$key" "$path" "$size_mb" "$domains" "${holders[@]}"
            fi
        fi
        # Emptied this poll: the action page says everything, and the episode
        # it closed must not page "again" for the size it no longer has. Its
        # baseline is the empty file, not the size before the truncate.
        if (( _RW_EMPTIED )); then
            # shellcheck disable=SC2034  # read by handle_fs in tmp_watchgod.sh
            RUNAWAY_RELIEVED[$dkey]=1
            size_now[$gen]=0
            continue
        fi
        [[ -n "$why" ]] || continue
        (( opened )) && continue
        [[ " ${_RW_PAGED[$gen]:-} " == *" mode${pg} "* ]] && continue
        # The raw path stays the key for the domain and the session; only
        # what is shown goes through the sanitiser. The writers' owning
        # session is captured now, at page time (see the header): the
        # ancestry session wins, the path's is the fallback. No writer's
        # command line is shown: a page names a process, never its arguments.
        local spath
        spath="$(_rw_show "$path")"
        local -a shown=("${holders[@]:0:DG_RUNAWAY_MAX_HOLDERS}")
        _rw_page_info "${shown[@]}"
        local writers_block="" wline have_wsid=0
        for pid in "${shown[@]}"; do
            wline="$(_rw_holders "$pid")"
            # Each writer keeps its own attribution: two writers can belong
            # to different Claude sessions, and one summary line would
            # discard all but the first (review finding).
            if [[ -n "${_RW_ANCESTOR_SESSION[$pid]:-}" ]]; then
                wline+=" [Claude Code session: $(_rw_show "${_RW_ANCESTOR_SESSION[$pid]}")]"
                have_wsid=1
            elif [[ -n "${_RW_ANCESTOR_CLAUDE[$pid]:-}" ]]; then
                wline+=" [claude pid ${_RW_ANCESTOR_CLAUDE[$pid]}]"
            fi
            writers_block+="${writers_block:+$'\n'}${wline}"
        done
        sid="$(_rw_session_of "${path% (deleted)}")"
        [[ -n "$sid" ]] && sid="$(_rw_show "$sid")"
        body="${spath}: ${size_mb} MB in use, held open for writing. Why flagged: ${why}."$'\n'"Writers:"$'\n'"${writers_block}"
        (( ${#holders[@]} > DG_RUNAWAY_MAX_HOLDERS )) && body+=$'\n'"  +$(( ${#holders[@]} - DG_RUNAWAY_MAX_HOLDERS )) more"
        if [[ -n "$sid" && $have_wsid -eq 0 ]]; then
            body+=$'\n'"Claude Code session: ${sid}"
        fi
        local pkey="watchgod:runaway:${gen}" again=""
        if [[ -n "${_RW_EP[$gen]:-}" ]]; then
            local since
            since="$(date -d "@${_RW_EP[$gen]}" '+%Y-%m-%d %H:%M %Z' 2>/dev/null)" || since="epoch ${_RW_EP[$gen]}"
            pkey+=":e${_RW_EP[$gen]}"; again=" (again since ${since})"
            body+=$'\n'"It shrank after an earlier page (at ${since}) and is over the threshold again."
        fi
        if [[ "$_RW_ACTED" == paused ]]; then
            body+=$'\n'"The guardian paused the command writing it (its action page says how to resume or end it); the file could not be emptied yet."
        elif [[ "$_RW_ACTED" == unconfirmed ]]; then
            body+=$'\n'"The guardian sent SIGSTOP to the command writing it, but no stop is confirmed yet (its action page says how to resume or end it). Make sure the writer stops before the filesystem fills."
        elif [[ -n "$_RW_ACTED" ]]; then
            body+=$'\n'"The guardian did not pause it (${_RW_ACTED}). Stop the writer, or empty the file, before the filesystem fills."
        else
            body+=$'\n'"The guardian has not acted on it. Stop the writer, or empty the file, before the filesystem fills."
        fi
        if _wg_page critical "Runaway file on ${dpath}: ${spath##*/}${again}" "$body" \
                "$pkey" "CRITICAL — runaway ${spath} (${size_mb} MB)${again}"; then
            _RW_PAGED[$gen]="${_RW_PAGED[$gen]:-} mode${pg}"
            # Only this mode's debt: the other mode still owes its own page
            # (review finding).
            unset "_RW_DUE[$gen$pg]"
            # Remember who was named, so a later poll can close this page
            # when they have exited (keys match _rw_writer_exit_followup).
            local pw="" pst
            for pid in "${holders[@]}"; do
                pst="${_RW_IDENT[$pid]:-}"; pst="${pst%%$'\t'*}"
                [[ -n "$pst" ]] || pst="?"
                pw+="${pw:+ }${pid}:${pst}"
            done
            _RW_PAGE_WRITERS[$gen]="$pw"
            _RW_PAGE_PATH[$gen]="${path% (deleted)}"
            unset "_RW_PAGE_CLOSED[${gen}${pg}:${_RW_EP[$gen]:-0}]" "_RW_GONE_POLLS[$gen]"
            log WARN "runaway file ${spath} (${size_mb} MB; ${why}); writers: ${holders[*]}"
        else
            _RW_DUE[$gen$pg]="${why% (found at an earlier poll*}"
        fi
    done

    # A page whose writers have since exited is closed once, while this
    # poll's sizes still let the follow-up say whether the file is gone or
    # has stopped growing (before the baselines below are rebuilt).
    _rw_writer_exit_followup "$now" "$walk_ok" "$pg"

    # Out of sight long enough: forgotten (DG_RUNAWAY_FORGET_S, or
    # DG_RUNAWAY_PAGED_FORGET_S once paged in this episode). Seen again later,
    # it is queued again under the same key, which the drainer collapses. Only
    # a complete walk proves a file absent: during an outage of the walk
    # nothing is forgotten, or the baselines it carries would expire (review
    # finding).
    local ttl
    if (( walk_ok )); then
        for gen in "${!_RW_LAST[@]}"; do
            ttl=$DG_RUNAWAY_FORGET_S
            # Paged, or between episodes: the drainer still holds the last key.
            [[ -n "${_RW_PAGED[$gen]:-}${_RW_EP[$gen]:-}" ]] && ttl=$DG_RUNAWAY_PAGED_FORGET_S
            (( now - ${_RW_LAST[$gen]} > ttl )) || continue
            unset "_RW_LAST[$gen]" "_RW_PAGED[$gen]" "_RW_EP[$gen]" "_RW_PREV[$gen]" "_RW_PREV_AT[$gen]" \
                  "_RW_LINKS[$gen]" "_RW_DUE[$gen]" "_RW_DUE[${gen}_observe]" \
                  "_RW_PAGE_WRITERS[$gen]" "_RW_PAGE_PATH[$gen]" "_RW_GONE_POLLS[$gen]"
            for k in "${!_RW_PAGE_CLOSED[@]}"; do [[ "$k" == "$gen"* ]] && unset "_RW_PAGE_CLOSED[$k]"; done
            # Its tail markers too (watchgod_act.sh; one per episode).
            for k in "${!_RW_TAILED[@]}"; do [[ "$k" == "$gen:"* ]] && unset "_RW_TAILED[$k]"; done
            unset "_RW_EMPTIED_EP[$gen]"
        done
    fi

    # A file this poll did not report keeps its baseline and its time until it
    # is forgotten, whether the walk completed or not: dropping it would make
    # its next sighting a first one, so a writer that closes its file for a
    # poll, or repeated incomplete walks, would hide a fast grower (#3024,
    # review finding).
    local -A carry=() carry_at=()
    for gen in "${!_RW_PREV[@]}"; do
        [[ -n "${size_now[$gen]:-}" ]] && continue
        carry[$gen]="${_RW_PREV[$gen]}"
        carry_at[$gen]="${_RW_PREV_AT[$gen]:-$_RW_PREV_T}"
    done
    _RW_PREV=(); _RW_PREV_AT=()
    for gen in "${!size_now[@]}"; do _RW_PREV[$gen]="${size_now[$gen]}"; done
    for gen in "${!carry[@]}"; do
        _RW_PREV[$gen]="${carry[$gen]}"; _RW_PREV_AT[$gen]="${carry_at[$gen]}"
    done
    _RW_PREV_T=$now
    _rw_repage "$now"
    return 0
}
