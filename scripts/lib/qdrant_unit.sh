# shellcheck shell=bash
# (sourced fragment, not an executable script — no shebang)
#
# genesis_qdrant_unit_migrate <unit-file> — migrate ONLY the exact legacy
# defaults in an installed qdrant.service, in place:
#
#   MemoryMax=4G          -> MemoryMax=25%        (portable, scales with the box)
#   OOMScoreAdjust=-500   -> OOMScoreAdjust=100   (the -500 never applied: a
#     systemd USER manager cannot lower oom_score_adj below the inherited 0
#     without CAP_SYS_RESOURCE, and the write fails silently)
#
# Qdrant is written inline by install.sh (its ExecStart names the detected
# binary) and has no template in scripts/systemd/, so bootstrap.sh's
# template-sync loop can never heal it the way it heals genesis-server and
# agent-zero. This lib is the ONE implementation of that migration, shared by
# install.sh (Step 11) and bootstrap.sh's systemd sync (which update.sh
# reaches on every normal update) — issue #4109. Callers own the service
# actions: on a migration they daemon-reload and try-restart, because
# OOMScoreAdjust is an EXEC-time property and daemon-reload alone does not
# re-apply it to the running process.
#
# Only the exact old-default lines are touched, so a custom value is never
# clobbered, and a second run finds nothing to change (idempotent).
#
# Inputs from the environment, all optional:
#   GENESIS_QDRANT_UNIT_PREFIX  leading whitespace for the report lines
#                               (install.sh indents deeper than bootstrap.sh)
# Outputs: GENESIS_QDRANT_MIGRATED is 1 when a line was rewritten, else 0.
# Returns: 0 migrated, 1 unchanged (missing, symlink, or non-regular file —
# a masked unit is a symlink to /dev/null and is never written through),
# 2 when a rewrite failed (a WARNING is printed; a directive migrated before
# the failure still counts in GENESIS_QDRANT_MIGRATED).

GENESIS_QDRANT_MIGRATED=0

genesis_qdrant_unit_migrate() {
    local _unit="$1" _prefix="${GENESIS_QDRANT_UNIT_PREFIX:-  }"
    GENESIS_QDRANT_MIGRATED=0
    [ -L "$_unit" ] && return 1
    [ -f "$_unit" ] || return 1
    if grep -q '^MemoryMax=4G$' "$_unit"; then
        if ! sed -i 's/^MemoryMax=4G$/MemoryMax=25%/' "$_unit"; then
            echo "${_prefix}WARNING: could not migrate qdrant.service MemoryMax 4G -> 25%; left unchanged"
            return 2
        fi
        echo "${_prefix}~ qdrant.service MemoryMax 4G -> 25% (portable)"
        GENESIS_QDRANT_MIGRATED=1
    fi
    if grep -q '^OOMScoreAdjust=-500$' "$_unit"; then
        if ! sed -i 's/^OOMScoreAdjust=-500$/OOMScoreAdjust=100/' "$_unit"; then
            echo "${_prefix}WARNING: could not migrate qdrant.service OOMScoreAdjust -500 -> 100; left unchanged"
            return 2
        fi
        echo "${_prefix}~ qdrant.service OOMScoreAdjust -500 -> 100 (the -500 never applied)"
        GENESIS_QDRANT_MIGRATED=1
    fi
    [ "$GENESIS_QDRANT_MIGRATED" = "1" ]
}
