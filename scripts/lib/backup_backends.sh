# shellcheck shell=bash
# (sourced fragment, not an executable script — no shebang)
#
# Pluggable Tier-2 (off-site) backup backend interface — sourced by
# scripts/backup.sh and scripts/restore.sh.
#
# WHY: the off-site destination must be SELECTABLE, not hard-coded to SMB/NAS.
# The public repo offers a MENU (none/local/smb; rclone lands in a follow-on PR)
# and each install picks one in secrets.env — no prescribed provider. backup.sh
# writes a dated snapshot tree (Genesis/<host>/<UTC-stamp>/{data,qdrant,transcripts}/
# plus a COMPLETE marker) and restore.sh pulls the latest COMPLETE one; BOTH talk
# to this interface instead of a backend binary directly.
#
# SELECTOR:  GENESIS_BACKUP_TIER2_BACKEND ∈ {none, local, smb}
#   Backward-compat: if it is UNSET but GENESIS_BACKUP_NAS is set, the backend
#   resolves to `smb` (existing NAS installs keep working untouched).
#
# PER-BACKEND CONFIG (env):
#   smb:   GENESIS_BACKUP_NAS=//host/share  GENESIS_BACKUP_NAS_USER  GENESIS_BACKUP_NAS_PASS
#   local: GENESIS_BACKUP_LOCAL_PATH=/mnt/somewhere  (a mounted dir / other-host fs)
#   none:  no off-site copy (local staging only)
#
# INTERFACE — every <remote-*> path is RELATIVE to the backend root:
#   backend_mkdir  <remote-dir>              create dir + parents (idempotent)
#   backend_put    <local-file> <remote-path>
#   backend_get    <remote-path> <local-file>
#   backend_list   <remote-dir>              emit child NAMES (files+dirs), one/line
#   backend_list_dirs <remote-dir>           emit child DIRECTORY names only, one/line
#   backend_list_strict <remote-dir>         checked names; 3 absent, 1 failure
#   backend_list_dirs_strict <remote-dir>    checked directories; nonzero on failure
#   backend_probe_directory <remote-dir>    0 accessible, 3 absent, 1 unknown
#   backend_verify_empty_directory <remote-dir>   succeeds only on a checked empty listing
#   backend_mkdir_exclusive <remote-dir>    create the exact dir, fail on collision
#   backend_get_probe <remote-file> <local-file>   0 transferred, 3 absent, 1 unknown
#   backend_check_atomic_new <remote-dir> <scratch>   0 create-only publish works, 4 unsupported, 1 unknown
#   backend_put_atomic_new <local-file> <remote-file> <scratch>   verify stage, publish without replacement
#   backend_fence_file <remote-file>   sync a Local file and its directory chain
#   backend_exists <remote-path>             exit 0 if present, else 1
#   backend_delete <remote-path-or-dir>      recursive delete
#   backend_available                        exit 0 if the backend tool/config is usable
#
# LIFECYCLE:
#   backend_init     resolve backend + stage creds; call once, early.
#   backend_cleanup  remove transient creds; call from the caller's OWN EXIT handler.
#                    The lib registers NO trap of its own — backup.sh/restore.sh
#                    already own `trap … EXIT`, and a competing EXIT trap would
#                    silently replace theirs.
#
# NOTE on tier2_status: the CALLER maps backend outcomes to the EXISTING
# tier2_status value strings (ok/partial/not_configured/no_smbclient) — those are
# read by the dashboard + health alerts (src/genesis/mcp/health/errors.py), so the
# strings are deliberately unchanged here.

# Resolved state (set by backend_init).
_BACKEND=""             # resolved backend name: none|local|smb
_BACKEND_CREDS=""       # smb: temp creds file (cleaned by backend_cleanup)
_BACKEND_NAS=""         # smb: //host/share
_BACKEND_LOCAL_ROOT=""  # local: root directory

# ── Operation timeouts ───────────────────────────────────────────────
# Named failure mode: a hung SMB/NFS mount (or dead smbclient TCP session)
# blocks forever inside a backend op. Since SF5 both scripts hold the shared
# backup-restore flock for their whole run, an unbounded hang here would hold
# the DR lock indefinitely — blocking a real disaster-recovery restore. Every
# backend op is therefore bounded, in three tiers sized to the work:
#   ctl  (60s):   mkdir/list/exists — session setup + one dir op; seconds on
#                 any live link, 60s is 10-20x headroom.
#   xfer (1800s): put/get — the largest real payload is the episodic_memory
#                 Qdrant snapshot (~282MB and growing); at a worst-case
#                 0.3MB/s that is ~940s, so 900 would kill a slow-but-alive
#                 link. 1800 bounds a hung mount at 30min without capping a
#                 healthy slow transfer.
#   del  (600s):  recursive delete — O(files) server-side (a dated snapshot
#                 holds 1000+ transcript files); per-file SMB round trips can
#                 legitimately exceed the ctl tier.
# Env-overridable for unusual links (levers, not hardcoded policy).
_BACKEND_CTL_TIMEOUT="${GENESIS_BACKUP_CTL_TIMEOUT:-60}"
_BACKEND_XFER_TIMEOUT="${GENESIS_BACKUP_XFER_TIMEOUT:-1800}"
_BACKEND_DEL_TIMEOUT="${GENESIS_BACKUP_DEL_TIMEOUT:-600}"
# shellcheck source=scripts/lib/gnu_timeout.sh
. "$(dirname "${BASH_SOURCE[0]}")/gnu_timeout.sh"
# `-k 10`: if the op ignores/blocks SIGTERM at the deadline, SIGKILL it 10s
# later. (A truly uninterruptible D-state mount wait survives even SIGKILL
# until the kernel IO returns — no userland timeout can escape that; the -k
# just bounds the SIGTERM-ignoring case.)
_BACKEND_TIMEOUT_OPTIONS=()
_BACKEND_DEADLINE=""

# Seed/export supplies the supervisor's absolute monotonic deadline. Recompute
# even for retries and probes. A zero duration disables GNU timeout, so never
# pass it for an expired batch. Other callers keep their original arguments.
_backend_timeout() {
    local duration="$1"
    shift
    if [ -n "$_BACKEND_DEADLINE" ]; then
        duration=$(python3 -IS -c '
import math, sys, time
deadline, value = sys.argv[1:]
units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
suffix = value[-1:]
try:
    limit = float(value[:-1] if suffix in units else value) * units.get(suffix, 1)
except ValueError:
    sys.exit(125)
if not math.isfinite(limit) or limit < 0 or "_" in value:
    sys.exit(125)
remaining = float(deadline) - time.monotonic()
if remaining <= 0:
    sys.exit(124)
print(min(limit, remaining) if limit else remaining)
' "$_BACKEND_DEADLINE" "$duration") || return "$?"
    fi
    # Keep -k first so the GNU timeout guard finds this call.
    timeout -k 10 "${_BACKEND_TIMEOUT_OPTIONS[@]}" "$duration" "$@"
}

_t_ctl()  { _backend_timeout "$_BACKEND_CTL_TIMEOUT" "$@"; }
_t_xfer() { _backend_timeout "$_BACKEND_XFER_TIMEOUT" "$@"; }
_t_del()  { _backend_timeout "$_BACKEND_DEL_TIMEOUT" "$@"; }

_backend_resolve() {
    local b="${GENESIS_BACKUP_TIER2_BACKEND:-}"
    # Backward-compat: a configured NAS with no explicit selector means smb.
    if [ -z "$b" ] && [ -n "${GENESIS_BACKUP_NAS:-}" ]; then b="smb"; fi
    printf '%s' "${b:-none}"
}

backend_init() {
    _BACKEND="$(_backend_resolve)"
    case "$_BACKEND" in
        smb)
            _BACKEND_NAS="${GENESIS_BACKUP_NAS:-}"
            # Creds in a temp file (not on the command line — avoids /proc/*/cmdline
            # + ps exposure). The CALLER removes it via backend_cleanup in its EXIT.
            _BACKEND_CREDS="$(mktemp)" || return 1
            chmod 600 "$_BACKEND_CREDS" || return 1
            printf 'username=%s\npassword=%s\n' \
                "${GENESIS_BACKUP_NAS_USER:-}" "${GENESIS_BACKUP_NAS_PASS:-}" > "$_BACKEND_CREDS" || return 1
            ;;
        local)
            _BACKEND_LOCAL_ROOT="${GENESIS_BACKUP_LOCAL_PATH:-}"
            ;;
        *) : ;;  # none / unknown: nothing to stage
    esac
}

backend_cleanup() {
    # Preserve the path for an EXIT retry when the caller handles a failure.
    if [ -n "$_BACKEND_CREDS" ]; then
        rm -f -- "$_BACKEND_CREDS" || return 1
    fi
    _BACKEND_CREDS=""
}

# Name of the resolved backend (none|local|smb). For status/logging.
backend_name() { printf '%s' "$_BACKEND"; }

# 0 if the backend's tool + config are usable; non-zero otherwise.
# The local arm's dir probe is external `test` under timeout, NOT the `[ -d ]`
# builtin: a hung NFS/CIFS mount hangs the stat() inside the builtin with no
# way to bound it — and this probe runs FIRST, while the DR lock is held.
backend_available() {
    case "$_BACKEND" in
        smb)   [ -n "$_BACKEND_NAS" ] && command -v smbclient >/dev/null 2>&1 ;;
        local) [ -n "$_BACKEND_LOCAL_ROOT" ] && _t_ctl test -d "$_BACKEND_LOCAL_ROOT" ;;
        *)     return 1 ;;
    esac
}

# ── smb backend ──────────────────────────────────────────────────────
# _SMB_OP_TIMEOUT is dynamically scoped: put/get/delete override it per-call
# (bash `local` in the caller is visible here); everything else gets ctl.
_smb_run() {
    _backend_timeout "${_SMB_OP_TIMEOUT:-$_BACKEND_CTL_TIMEOUT}" \
        smbclient "$_BACKEND_NAS" -A "$_BACKEND_CREDS" "$@"
}

# Every smb operation is one `smbclient -c` string with the paths quoted inside
# it, and names reach it from the backups clone (anything pushed there). A path
# holding a quote, a command separator, a backslash or a newline could end the
# quoted name and add commands, so it is refused: never escaped, never passed.
# A refused put or get fails like a failed transfer (the caller marks the
# snapshot partial or warns); a refused mkdir only says so, since its put fails.
_smb_paths_ok() {
    local p
    for p in "$@"; do
        case "$p" in
            *[\"\;\\]* | *$'\n'* | *$'\r'*)
                printf 'backend: refusing smb path %q (it holds a quote, ";", a backslash or a newline); rename or remove that file in the backups clone\n' "$p" >&2
                return 1
                ;;
        esac
    done
    return 0
}

_smb_mkdir() {
    # smbclient mkdir is non-recursive — create each ancestor in one -c batch.
    _smb_paths_ok "$1" || return 0
    local acc="" cmd="" part parts=()
    # read -a splits on '/' without pathname expansion; an unquoted `for … in $1`
    # would glob a '*' against the working directory, after the path was checked.
    IFS='/' read -r -a parts <<<"$1"
    for part in "${parts[@]}"; do
        [ -n "$part" ] || continue
        acc="${acc:+$acc/}$part"
        cmd="${cmd}mkdir \"$acc\"; "
    done
    [ -n "$cmd" ] || return 0
    # Pre-existing levels fail harmlessly; the dir-tree is best-effort.
    _smb_run -c "$cmd" >/dev/null 2>&1 || true
}

_smb_put() {
    _smb_paths_ok "$1" "$2" || return 1
    local src="$1" dst="$2" _SMB_OP_TIMEOUT="$_BACKEND_XFER_TIMEOUT"
    # -D refuses a failed directory change before executing the ONE command.
    # A `cd; put` batch instead hides cd failure behind the last command's rc.
    # Successful diagnostics contain filenames; they are not an error channel.
    _smb_run -D "$(dirname "$dst")" -c "put \"$src\" \"$(basename "$dst")\"" >/dev/null 2>&1
}

_smb_get() {
    _smb_paths_ok "$1" "$2" || return 1
    local rem="$1" dst="$2" _SMB_OP_TIMEOUT="$_BACKEND_XFER_TIMEOUT"
    _smb_run -D "$(dirname "$rem")" -c "get \"$(basename "$rem")\" \"$dst\"" >/dev/null 2>&1
}

_smb_list() {
    # Emit child names, one per line. Real entries carry an attribute column
    # (D/A/H/S/R/N); the trailing "NNN blocks of size ..." summary and ./.. are
    # excluded. (Names with spaces are not produced by our snapshot layout.)
    _smb_paths_ok "$1" || return 0
    _smb_run -D "$1" -c ls 2>/dev/null \
        | awk '$1!="." && $1!=".." && $2 ~ /^[DAHSRN]+$/ {print $1}' || true
}

_smb_list_dirs() {
    # Like _smb_list but DIRECTORIES only — a directory's attribute column contains
    # D (e.g. "D", "DH"), a file's never does. Used for host/stamp discovery so a
    # stray file under Genesis/ can't be mistaken for a host dir (would corrupt the
    # sole-host auto-detect on a fresh DR box).
    _smb_paths_ok "$1" || return 0
    _smb_run -D "$1" -c ls 2>/dev/null \
        | awk '$1!="." && $1!=".." && $2 ~ /D/ {print $1}' || true
}

_smb_exists() {
    _smb_paths_ok "$1" || return 1
    local p="$1" b
    b="$(basename "$p")"
    _smb_run -D "$(dirname "$p")" -c "ls \"$b\"" 2>/dev/null \
        | awk -v n="$b" '$1==n && $2 ~ /^[DAHSRN]+$/ {f=1} END{exit !f}'
}

# deltree takes a mask, so a delete also refuses the SMB wildcards * ? < and >.
_smb_delete() {
    _smb_paths_ok "$1" || return 1
    case "$1" in
        *[\*\?\<\>]*)
            printf 'backend: refusing smb delete of %q (it holds * ? < or >, which deltree expands as a mask)\n' "$1" >&2
            return 1
            ;;
    esac
    local _SMB_OP_TIMEOUT="$_BACKEND_DEL_TIMEOUT"
    _smb_run -c "deltree \"$1\"" >/dev/null 2>&1
}

# ── local backend (cp/ls/test/rm to a mounted path) ──────────────────
# Also the real-filesystem regression anchor for tests (no binary stub needed).
# Every op runs under a tiered timeout: "local" here usually means a MOUNTED
# path (NFS/CIFS), where a dead server hangs mkdir/cp/ls/stat forever — and
# builtins (`[ -e ]`) can't be bounded, hence external `test`.
_local_mkdir()  { _t_ctl mkdir -p "$_BACKEND_LOCAL_ROOT/$1" 2>/dev/null; }
_local_put()    { _t_ctl mkdir -p "$(dirname "$_BACKEND_LOCAL_ROOT/$2")" 2>/dev/null && _t_xfer cp "$1" "$_BACKEND_LOCAL_ROOT/$2"; }
_local_get()    { _t_xfer cp "$_BACKEND_LOCAL_ROOT/$1" "$2"; }
_local_list()   { _t_ctl ls -1A "$_BACKEND_LOCAL_ROOT/$1" 2>/dev/null || true; }
_local_list_dirs() { _t_ctl find "$_BACKEND_LOCAL_ROOT/$1" -maxdepth 1 -mindepth 1 -type d -printf '%f\n' 2>/dev/null || true; }
_local_exists() { _t_ctl test -e "$_BACKEND_LOCAL_ROOT/$1"; }
_local_delete() { _t_del rm -rf "${_BACKEND_LOCAL_ROOT:?}/$1"; }

# ── dispatch ─────────────────────────────────────────────────────────
backend_mkdir() {
    case "$_BACKEND" in
        smb)   _smb_mkdir "$1" ;;
        local) _local_mkdir "$1" ;;
        *)     return 0 ;;
    esac
}
backend_put() {
    case "$_BACKEND" in
        smb)   _smb_put "$1" "$2" ;;
        local) _local_put "$1" "$2" ;;
        *)     return 1 ;;
    esac
}
backend_get() {
    case "$_BACKEND" in
        smb)   _smb_get "$1" "$2" ;;
        local) _local_get "$1" "$2" ;;
        *)     return 1 ;;
    esac
}

# Scratch must be an explicit caller-owned directory on the large-temp volume.
# Transfer acknowledgment does not authorize snapshot completion or retention.
backend_verify_remote() {
    local source="$1" remote="$2" scratch="$3" readback rc=0
    readback=$(mktemp -p "$scratch" .backend-readback.XXXXXXXXXX) || return 1
    backend_get "$remote" "$readback" && cmp -s -- "$source" "$readback" || rc=$?
    rm -f -- "$readback" || rc=1
    return "$rc"
}

backend_put_verified() {
    backend_put "$1" "$2" && backend_verify_remote "$1" "$2" "$3"
}
# Strict payload listing: 3 = absent optional directory, 1 = transport/list error.
backend_list_strict() {
    local output rc=0
    case "$_BACKEND" in
        local)
            output=$(LC_ALL=C _t_ctl ls -1A -- "$_BACKEND_LOCAL_ROOT/$1" 2>&1) || rc=$?
            if [ "$rc" -ne 0 ]; then
                if [ "$rc" -eq 2 ] && [[ "$output" == *"No such file or directory"* ]]; then return 3; fi
                return 1
            fi
            _t_ctl test -d "$_BACKEND_LOCAL_ROOT/$1" || return 1
            printf '%s\n' "$output" ;;
        smb)
            output=$(_smb_run -D "$1" -c ls 2>&1) || rc=$?
            if [ "$rc" -ne 0 ]; then
                # Classify only a failed starting-directory diagnostic, never
                # a successful listing or a status-like substring in a name.
                if [[ "$output" =~ (^|$'\n')cd\ .*:\ NT_STATUS_(OBJECT_(NAME|PATH)_NOT_FOUND|NO_SUCH_FILE)$ ]]; then return 3; fi
                return 1
            fi
            awk '$1!="." && $1!=".." && $2 ~ /^[DAHSRN]+$/ {print $1}' <<<"$output" ;;
        *) return 1 ;;
    esac
}

# The verified writer sends generated names only. Reject SMB syntax as well as
# absolute paths, empty components, and dot components on both backends.
_backend_generated_path_ok() {
    local LC_ALL=C
    [[ "$1" =~ ^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$ ]] || return 1
    case "/$1/" in
        */./* | */../*) return 1 ;;
    esac
}

# smbclient -D checks the starting directory before it runs the single command.
# At debug level zero successful mutations and downloads are silent, while the
# client still prints its command diagnostics. Reject any such diagnostic.
_smb_checked_command() {
    LC_ALL=C _smb_run -d 0 -D "$1" -c "$2" 2>&1
}

_smb_silent_success() {
    local output
    output=$(_smb_checked_command "$1" "$2") && [ -z "$output" ]
}

_smb_missing_directory() {
    local output="$1" name="\\${2//\//\\}"
    local missing='NT_STATUS_(OBJECT_(NAME|PATH)_NOT_FOUND|NO_SUCH_FILE)'
    [[ "$output" =~ ^cd\ ("$name"|"$name\\"):\ $missing$ ]]
}

_smb_missing_file() {
    local output="$1" name="\\${2//\//\\}"
    local missing='NT_STATUS_(OBJECT_(NAME|PATH)_NOT_FOUND|NO_SUCH_FILE)'
    [[ "$output" =~ ^$missing\ opening\ remote\ file\ "$name"$ ||
       "$output" =~ ^Failed\ to\ open\ "$name":\ $missing$ ]]
}

# Preserve ENOENT separately from permission and I/O failures. lstat each
# generated component so existing links cannot redirect a local fixture.
_local_generated_entry() {
    [ -n "$_BACKEND_LOCAL_ROOT" ] || return 1
    _t_ctl python3 - "$_BACKEND_LOCAL_ROOT" "$1" "$2" <<'PY'
import os
import stat
import sys

path, relative, kind = sys.argv[1:]
try:
    mode = os.stat(path).st_mode
    if not stat.S_ISDIR(mode):
        sys.exit(1)
except OSError:
    sys.exit(1)

parts = relative.split("/") if relative != "." else []
try:
    for part in parts:
        if not stat.S_ISDIR(mode):
            sys.exit(1)
        path = os.path.join(path, part)
        mode = os.lstat(path).st_mode
except FileNotFoundError:
    sys.exit(3)
except OSError:
    sys.exit(1)

if kind == "file":
    sys.exit(0 if stat.S_ISREG(mode) else 1)
if not stat.S_ISDIR(mode):
    sys.exit(1)
try:
    with os.scandir(path) as entries:
        sys.exit(0 if kind != "empty" or next(entries, None) is None else 1)
except OSError:
    sys.exit(1)
PY
}

backend_probe_directory() {
    local relative="$1" output rc=0
    _backend_generated_path_ok "$relative" || return 1
    case "$_BACKEND" in
        local)
            _local_generated_entry "$relative" directory || rc=$?
            [ "$rc" -eq 0 ] || [ "$rc" -eq 3 ] || return 1
            return "$rc"
            ;;
        smb)
            local share="${_BACKEND_NAS//\//\\}" name="\\${relative//\//\\}"
            while [[ "$share" == *\\ ]]; do share="${share%\\}"; done
            output=$(_smb_checked_command "$relative" pwd) || rc=$?
            if [ "$rc" -eq 0 ] && [[ "$output" == "Current directory is $share$name" ||
                                     "$output" == "Current directory is $share$name\\" ]]; then
                return 0
            fi
            if [ "$rc" -le 1 ] && _smb_missing_directory "$output" "$relative"; then return 3; fi
            return 1
            ;;
        *) return 1 ;;
    esac
}

backend_mkdir_exclusive() {
    local relative="$1" parent
    _backend_generated_path_ok "$relative" || return 1
    parent=$(dirname -- "$relative") || return 1
    case "$_BACKEND" in
        local)
            _local_generated_entry "$parent" directory || return 1
            _t_ctl mkdir -- "$_BACKEND_LOCAL_ROOT/$relative" 2>/dev/null || return 1
            ;;
        smb) _smb_silent_success "$parent" "mkdir \"${relative##*/}\"" ;;
        *) return 1 ;;
    esac
}

backend_verify_empty_directory() {
    local relative="$1" output line summary=0 dots=()
    local dot_row='^[[:blank:]]*(\.{1,2})[[:blank:]]+[AHSRN]*D[AHSRN]*[[:blank:]]+0[[:blank:]]+[A-Z][a-z]{2} [A-Z][a-z]{2} [ 0-9][0-9] [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}$'
    local volume='^[[:blank:]]*[0-9]+ blocks of size [0-9]+\. [0-9]+ blocks available$'
    local LC_ALL=C
    _backend_generated_path_ok "$relative" || return 1
    case "$_BACKEND" in
        local) _local_generated_entry "$relative" empty || return 1 ;;
        smb)
            output=$(_smb_checked_command "$relative" ls) || return 1
            while IFS= read -r line; do
                [[ "$line" =~ ^[[:blank:]]*$ ]] && continue
                [ "$summary" -eq 0 ] || return 1
                if [[ "$line" =~ $volume ]]; then
                    summary=1
                elif [[ "$line" =~ $dot_row ]]; then
                    case "${BASH_REMATCH[1]}" in
                        .) [ -z "${dots[0]:-}" ] || return 1; dots[0]=yes ;;
                        ..) [ -z "${dots[1]:-}" ] || return 1; dots[1]=yes ;;
                    esac
                else
                    return 1
                fi
            done <<<"$output"
            # The volume footer is emitted only after a complete listing.
            # Some servers omit both dot rows.
            [ "$summary" -eq 1 ] && [ "${dots[0]:-}" = "${dots[1]:-}" ]
            ;;
        *) return 1 ;;
    esac
}

backend_get_probe() (
    local relative="$1" destination="$2" parent download output rc=0
    _backend_generated_path_ok "$relative" || return 1
    parent=$(dirname -- "$relative") || return 1
    # A fresh destination distinguishes a real successful GET from stale bytes
    # or a silent no-op. Leave the caller's destination alone on failure.
    download=$(mktemp -d -p "$(dirname -- "$destination")" .backend-download.XXXXXXXXXX) || return 1
    trap 'rm -f -- "$download/payload"; rmdir -- "$download"' EXIT
    case "$_BACKEND" in
        local)
            _local_generated_entry "$relative" file || rc=$?
            if [ "$rc" -eq 3 ]; then return 3; fi
            [ "$rc" -eq 0 ] && _t_xfer cp -T -- "$_BACKEND_LOCAL_ROOT/$relative" "$download/payload" || return 1
            ;;
        smb)
            _smb_paths_ok "$download/payload" || return 1
            local _SMB_OP_TIMEOUT="$_BACKEND_XFER_TIMEOUT"
            output=$(_smb_checked_command "$parent" "get \"${relative##*/}\" \"$download/payload\"") || rc=$?
            if [ "$rc" -ne 0 ] || [ -n "$output" ]; then
                if [ "$rc" -le 1 ] && { _smb_missing_file "$output" "$relative" ||
                    _smb_missing_directory "$output" "$parent"; }; then return 3; fi
                return 1
            fi
            ;;
        *) return 1 ;;
    esac
    [ -f "$download/payload" ] && mv -fT -- "$download/payload" "$destination" || return 1
)

# Publish a local stage under a name only if that name is free. A hard link is
# create-only on every filesystem that has one, the server deciding on NFS and
# CIFS. Filesystems without hard links (vfat, exfat, some FUSE or CIFS shares)
# get renameat2(RENAME_NOREPLACE): Linux local filesystems check the free name
# under the parent directory lock; on FUSE and network mounts the guarantee is
# the server honouring the flag, and the DR lock rules out a race on this host.
# Never an overwriting rename.
# Exit 0 published, 4 neither primitive is supported, 1 any other failure
# (including an existing name). The stage may remain after a hard link.
_local_publish_new() {
    _t_ctl python3 - "$1" "$2" <<'PY'
import ctypes
import errno
import os
import sys

stage, target = sys.argv[1:]
UNSUPPORTED = {errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.ENOTSUP}
try:
    os.link(stage, target, follow_symlinks=False)
    sys.exit(0)
except FileExistsError:
    sys.exit(1)
except OSError:
    # Shares report a missing link operation under different errnos (EPERM,
    # EACCES, EIO); the no-replace rename below is safe to try after any of them.
    pass
try:
    renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
except (AttributeError, OSError):
    sys.exit(4)
renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
renameat2.restype = ctypes.c_int
AT_FDCWD = -100
RENAME_NOREPLACE = 1
if renameat2(AT_FDCWD, os.fsencode(stage), AT_FDCWD, os.fsencode(target), RENAME_NOREPLACE) == 0:
    sys.exit(0)
sys.exit(4 if ctypes.get_errno() in UNSUPPORTED else 1)
PY
}

# SMB has no capability query, so ask the server: put two fresh files, rename
# one onto the other without -f, and read both back. Only smbclient's collision
# diagnostic with both files intact proves refusal; 4 when the server replaced
# the target, 1 for any other outcome. The names are random and proved absent
# first, so the cleanup deletes only what the probe wrote. A result of 1 after
# the probe files were written says why on stderr. smbclient runs with -d 0 and
# reads its credentials from a file, so what it prints is a status and paths.
_smb_check_atomic_new() (
    local relative="$1" scratch="$2" nonce work a b name output="" rename_rc=0 renamed="" probe_rc result=1
    [ -n "$scratch" ] && _smb_paths_ok "$scratch" || return 1
    nonce=$(LC_ALL=C od -An -N16 -tx1 /dev/urandom) || return 1
    nonce=${nonce// /}
    [[ "$nonce" =~ ^[0-9a-f]{32}$ ]] || return 1
    a=".partial-$nonce-probe-a" b=".partial-$nonce-probe-b"
    work=$(mktemp -d -p "$scratch" .backend-atomic-probe.XXXXXXXXXX) || return 1
    trap 'rm -f -- "$work/a" "$work/b" "$work/readback"; rmdir -- "$work"' EXIT
    printf 'create-only probe A %s\n' "$nonce" >"$work/a" &&
        printf 'create-only probe B %s\n' "$nonce" >"$work/b" || return 1
    for name in "$a" "$b"; do
        probe_rc=0
        backend_get_probe "$relative/$name" "$work/readback" || probe_rc=$?
        [ "$probe_rc" -eq 3 ] || return 1
    done
    if _smb_silent_success "$relative" "put \"$work/a\" \"$a\"" &&
        _smb_silent_success "$relative" "put \"$work/b\" \"$b\""; then
        output=$(_smb_checked_command "$relative" "rename \"$a\" \"$b\"") || rename_rc=$?
        renamed=yes
        if backend_get_probe "$relative/$b" "$work/readback"; then
            if cmp -s -- "$work/a" "$work/readback"; then
                result=4
            elif cmp -s -- "$work/b" "$work/readback" && [ "$rename_rc" -le 1 ] &&
                [[ "$output" =~ ^NT_STATUS_OBJECT_NAME_COLLISION\ renaming\ files\  ]] &&
                backend_get_probe "$relative/$a" "$work/readback" &&
                cmp -s -- "$work/a" "$work/readback"; then
                result=0
            fi
        fi
    fi
    if [ "$result" -eq 1 ] && [ -n "$renamed" ]; then
        output=${output//$'\r'/}
        output=${output//$'\n'/ | }
        printf 'backend: smb rename probe (exit %s): %s\n' "$rename_rc" "${output:-<no rename output>}" >&2
    elif [ "$result" -eq 1 ]; then
        printf 'backend: smb rename probe: not reached, a probe upload to %s failed\n' "$relative" >&2
    fi
    for name in "$a" "$b"; do
        # After a replacing or failed rename a probe name can be absent, so a
        # failed delete is reported only when it is what turns 0 into 1.
        _smb_silent_success "$relative" "del \"$name\"" || [ "$result" -ne 0 ] || {
            printf 'backend: smb rename probe: could not confirm the deletion of %s/%s\n' "$relative" "$name" >&2
            result=1
        }
    done
    return "$result"
)

# Prove create-only publication works in <remote-dir> before a caller reserves
# anything there: 0 it works, 4 the destination supports neither primitive,
# 1 it could not be established. The SMB probe keeps its local files in the
# caller-owned <scratch> directory. Neither probe leaves an entry behind.
backend_check_atomic_new() {
    local relative="$1" scratch="${2:-}" stage rc=0
    _backend_generated_path_ok "$relative" || return 1
    case "$_BACKEND" in
        local)
            _local_generated_entry "$relative" directory || return 1
            stage=$(_t_ctl mktemp -p "$_BACKEND_LOCAL_ROOT/$relative" .partial.XXXXXXXXXX) || return 1
            _local_publish_new "$stage" "$stage.probe" || rc=$?
            _t_ctl rm -f -- "$stage" "$stage.probe" || { [ "$rc" -ne 0 ] || rc=1; }
            return "$rc"
            ;;
        smb) _smb_check_atomic_new "$relative" "$scratch" ;;
        *) return 1 ;;
    esac
}

backend_fence_file() {
    local relative="$1"
    _backend_generated_path_ok "$relative" || return 1
    case "$_BACKEND" in
        smb) return 0 ;;  # Samba retains the verified transfer contract.
        local)
            _local_generated_entry "$relative" file || return 1
            local -a entries=("$_BACKEND_LOCAL_ROOT/$relative")
            while [[ "$relative" = */* ]]; do
                relative="${relative%/*}"
                entries+=("$_BACKEND_LOCAL_ROOT/$relative")
            done
            _t_xfer sync -- "${entries[@]}" "$_BACKEND_LOCAL_ROOT"
            ;;
        *) return 1 ;;
    esac
}

# Stage in the same directory. SMB PUT can replace files, so the caller must
# hold the shared writer lock in the private namespace. Also require affirmative
# absence at the randomly generated stage name before ever writing to it.
backend_put_atomic_new() {
    local source="$1" target="$2" scratch="$3" parent stage readback nonce rc=1 probe_rc=0
    _backend_generated_path_ok "$target" && _t_ctl test -f "$source" || return 1
    parent=$(dirname -- "$target") || return 1
    case "$_BACKEND" in
        local)
            if _local_generated_entry "$parent" directory &&
                stage=$(_t_ctl mktemp -p "$_BACKEND_LOCAL_ROOT/$parent" .partial.XXXXXXXXXX); then
                if _t_xfer cp -T -- "$source" "$stage" &&
                    _t_xfer cmp -s -- "$source" "$stage" &&
                    _t_xfer sync -- "$stage" &&
                    _local_publish_new "$stage" "$_BACKEND_LOCAL_ROOT/$target" &&
                    backend_fence_file "$target"; then
                    rc=0
                fi
                _t_ctl rm -f -- "$stage" || true
            fi
            ;;
        smb)
            [ "$source" != - ] && _smb_paths_ok "$source" "$scratch" || return 1
            nonce=$(LC_ALL=C od -An -N16 -tx1 /dev/urandom) || nonce=""
            nonce=${nonce// /}
            [[ "$nonce" =~ ^[0-9a-f]{32}$ ]] || return 1
            stage=".partial-$nonce"
            if [ "$parent" != . ]; then stage="$parent/$stage"; fi
            readback=$(mktemp -p "$scratch" .backend-readback.XXXXXXXXXX) || return 1
            backend_get_probe "$stage" "$readback" || probe_rc=$?
            if [ "$probe_rc" -eq 3 ]; then
                if _SMB_OP_TIMEOUT="$_BACKEND_XFER_TIMEOUT" _smb_silent_success "$parent" "put \"$source\" \"${stage##*/}\"" &&
                    backend_get_probe "$stage" "$readback" && _t_xfer cmp -s -- "$source" "$readback" &&
                    _smb_silent_success "$parent" "rename \"${stage##*/}\" \"${target##*/}\""; then
                    rc=0
                else
                    _smb_silent_success "$parent" "del \"${stage##*/}\"" || true
                fi
            fi
            rm -f -- "$readback" || true
            ;;
    esac
    return "$rc"
}

# Never publish a partly copied pooled object or manifest under its final name.
backend_put_atomic() {
    [ "$#" -eq 2 ] || [ "$#" -eq 3 ] || return 1
    local source="$1" target="$2" stage rc=0
    stage="$(dirname "$target")/.partial-$(date +%s)-${BASHPID:-$$}-${RANDOM}-${RANDOM}"
    backend_put "$source" "$stage" || rc=$?
    if [ "$rc" -ne 0 ]; then backend_delete "$stage" || true; return 1; fi
    # An authority marker must be checked before its final name becomes visible.
    # Pool callers separately verify every referenced final object and metadata.
    if [ "$#" -eq 3 ] && ! backend_verify_remote "$source" "$stage" "$3"; then
        backend_delete "$stage" || true
        return 1
    fi
    case "$_BACKEND" in
        local) _t_ctl mv -f -- "$_BACKEND_LOCAL_ROOT/$stage" "$_BACKEND_LOCAL_ROOT/$target" || rc=$? ;;
        smb)
            _smb_run -D "$(dirname "$target")" -c "rename \"$(basename "$stage")\" \"$(basename "$target")\" -f" >/dev/null 2>&1 || rc=$? ;;
        *) rc=1 ;;
    esac
    if [ "$rc" -ne 0 ]; then backend_delete "$stage" || true; return 1; fi
}

backend_list_dirs_strict() {
    local output rc=0
    case "$_BACKEND" in
        local) _t_ctl test -d "$_BACKEND_LOCAL_ROOT/$1" && _t_ctl find "$_BACKEND_LOCAL_ROOT/$1" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' ;;
        smb)
            output=$(_smb_run -D "$1" -c ls 2>&1) || rc=$?
            if [ "$rc" -ne 0 ]; then return 1; fi
            awk '$1!="." && $1!=".." && $2 ~ /D/ {print $1}' <<<"$output" ;;
        *) return 1 ;;
    esac
}

backend_list() {
    case "$_BACKEND" in
        smb)   _smb_list "$1" ;;
        local) _local_list "$1" ;;
        *)     return 0 ;;
    esac
}
backend_list_dirs() {
    case "$_BACKEND" in
        smb)   _smb_list_dirs "$1" ;;
        local) _local_list_dirs "$1" ;;
        *)     return 0 ;;
    esac
}
backend_exists() {
    case "$_BACKEND" in
        smb)   _smb_exists "$1" ;;
        local) _local_exists "$1" ;;
        *)     return 1 ;;
    esac
}
backend_delete() {
    case "$_BACKEND" in
        smb)   _smb_delete "$1" ;;
        local) _local_delete "$1" ;;
        *)     return 0 ;;
    esac
}
