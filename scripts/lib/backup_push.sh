# shellcheck shell=bash
# Push the backups repo, retrying a transient failure (sourced by scripts/backup.sh).
#
# A single `git push` used to decide the run: one TLS or connect timeout to the
# remote marked the whole backup failed and left the commit local until a LATER
# run had changes of its own to push. Each attempt here is bounded like the
# script's other network git (`timeout -k 10`, GENESIS_BACKUP_GIT_TIMEOUT,
# default 300 s), because the run holds the backup-restore lock throughout.
#
#   GENESIS_BACKUP_PUSH_ATTEMPTS   tries in all (default 3, at most 5)
#   GENESIS_BACKUP_PUSH_BACKOFF_S  wait before the 2nd try, doubled after (default 30);
#                                  no single wait is longer than 120 s
#
# Both are capped because the run holds the backup-restore lock throughout: at
# most 5 tries and 4 waits of up to 120 s, so a misconfigured value cannot keep
# a restore waiting for hours.
#
# backup_push_with_retry LOG_FN
#   Runs in the backups repo (the caller's cwd). Returns 0 once a push succeeds,
#   1 when every attempt failed. LOG_FN is called with one message per retry.

# shellcheck source=scripts/lib/gnu_timeout.sh
. "$(dirname "${BASH_SOURCE[0]}")/gnu_timeout.sh"

backup_push_with_retry() {
    local log_fn="$1"
    local attempts="${GENESIS_BACKUP_PUSH_ATTEMPTS:-3}"
    local delay="${GENESIS_BACKUP_PUSH_BACKOFF_S:-30}"
    local timeout_s="${GENESIS_BACKUP_GIT_TIMEOUT:-300}"
    # Positive decimal only: a leading zero would read as octal in $(( )).
    [[ "$attempts" =~ ^[1-5]$ ]] || attempts=3
    [[ "$delay" =~ ^(0|[1-9][0-9]{0,2})$ ]] || delay=30
    [ "$delay" -le 120 ] || delay=120
    local i=1
    while :; do
        if timeout -k 10 "$timeout_s" git push --quiet 2>&1; then
            return 0
        fi
        if [ "$i" -ge "$attempts" ]; then
            return 1
        fi
        "$log_fn" "WARNING: git push attempt $i of $attempts failed; retrying in ${delay}s"
        sleep "$delay"
        delay=$(( delay * 2 > 120 ? 120 : delay * 2 ))
        i=$(( i + 1 ))
    done
}

# backup_unpushed_count — commits on HEAD the upstream does not have; empty when
# it cannot be told (no upstream, broken repo). Always exits 0: backup.sh runs
# under `set -e`, and an assignment from a failing $(...) would end the run.
backup_unpushed_count() {
    git rev-list --count '@{u}..HEAD' 2>/dev/null || true
}
