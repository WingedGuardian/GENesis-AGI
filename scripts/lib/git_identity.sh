#!/usr/bin/env bash
# git_identity.sh — the git identity a fresh install commits under.
#
# genesis_default_git_identity prints "<name>\t<email>". When the GitHub CLI is
# signed in, that is the account's own name and its noreply address
# (<id>+<login>@users.noreply.github.com). A squash merge then has no commit
# author other than the merging account, so GitHub adds no Co-authored-by
# trailer, and no personal address or machine name reaches a public commit.
# Without a signed-in gh (or when GitHub does not answer within 15 s) it falls
# back to "Genesis <genesis@localhost>", which never names the host.

genesis_default_git_identity() {
    local account id login name
    # The fields are joined by hand, not with jq's @tsv, which would turn a
    # backslash or tab in the display name into a literal escape sequence.
    if command -v gh >/dev/null 2>&1 \
        && account=$(timeout 15 gh api user \
            --jq '"\(.id)\t\(.login)\t\(.name // "")"' 2>/dev/null) \
        && [ -n "$account" ]; then
        IFS=$'\t' read -r id login name <<<"$account"
        # A tab or control character inside the name would split or corrupt it.
        name=${name//[$'\t\r\n']/ }
        if [[ "$id" =~ ^[0-9]+$ ]] && [[ "$login" =~ ^[A-Za-z0-9-]+$ ]]; then
            printf '%s\t%s\n' "${name:-$login}" "${id}+${login}@users.noreply.github.com"
            return 0
        fi
    fi
    printf '%s\t%s\n' "Genesis" "genesis@localhost"
}
