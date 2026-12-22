#!/bin/sh
# The config wrapper owns the timeout and emits a denial if this script fails.
set -eu

git_checkout() {
    env -u GIT_DIR -u GIT_WORK_TREE -u GIT_COMMON_DIR -u GIT_CEILING_DIRECTORIES \
        -u GIT_DISCOVERY_ACROSS_FILESYSTEM git --no-optional-locks "$@"
}

source_root=$(git_checkout rev-parse --show-toplevel)
common=$(git_checkout rev-parse --path-format=absolute --git-common-dir)
case "$common" in
    */.git) primary=${common%/.git} ;;
    *) exit 1 ;;
esac

output=$("$primary/.venv/bin/python" -E -B "$source_root/scripts/hooks/antigravity_guard.py" "$primary")
printf '%s\n' "$output" | jq -ces '
    if length == 1 then .[0] else error("Expected a single decision") end
    | if . == {"decision":"allow"} or
        (keys == ["decision", "reason"] and .decision == "deny"
         and (.reason | type == "string" and length > 0))
      then . else error("Invalid safety decision") end
'
