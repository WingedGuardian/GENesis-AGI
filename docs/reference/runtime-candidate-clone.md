# Runtime candidate verification in a cloned container (blocked)

Status: design recorded, blocked on host capacity. Tracked by #4786.

## Problem

Runtime changes (server, services, migrations) cannot be verified by running a
branch in the live runtime on this install. Today a build session's supported
options are tests and the worktree-safe checks listed in
`.claude/skills/genesis-development/references/worktrees.md`. For a change that
needs end-to-end runtime verification before merge, there is no session route
today. The local `live` integration branch, rebuilt from unmerged candidates
with `scripts/deploy_candidates`, is run by the owner for that, and by a session
only on the session router's dependent-work route, which is for building the
next item, not for verifying this one
(`.claude/skills/genesis-development/SKILL.md`, "When a session is finished";
see also `AGENTS.md`).

## Proposed design

For a change that touches the runtime:

1. Measure container copy and start-up cost on the host first (outside
   behaviour is unmeasured).
2. Copy the container to a short-lived clone on the host.
3. Run the candidate in that clone and verify it end to end there.
4. Discard the clone after verification.

Until this exists, the integration branch stays the path for runtime
candidates, under the router's rules for `scripts/deploy_candidates`.

## Blockers and limits

- Blocked on host RAM and disk headroom. A live install does not have that
  headroom today; capacity work comes first.
- Install-level tooling is required (container copy/start/teardown on the host),
  plus build-session doctrine describing when to use it.
- This does not change deploy safety rules: never mutate the main checkout in
  place, never run a candidate against the live runtime from a worktree, and
  run `scripts/deploy_candidates` only as the session router allows.

## Premise checks (from #4786)

1. Outside behaviour: container copy and start-up cost on the host is
   unmeasured; measure it first.
2. Repo search: 0 hits on main for "container fork" or "incus copy"
   (2026-11-15).
3. Scope limits: an install-level tool plus the build-session doctrine.
4. Caller: build sessions with runtime changes.
5. Numbers: none.
6. Shape: not sized; blocked.
