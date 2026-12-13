# GStack Patches

Genesis-specific customizations applied on top of gstack upstream.

**GStack updates wipe ALL local changes** (`git reset --hard origin/main`).
After any gstack upgrade, run `scripts/apply_gstack_patches.sh` to reapply.

## Patches

| Patch | Target | What It Does |
|-------|--------|-------------|
| `review-checklist.md` (full-file overlay) | `review/checklist.md` | Adds verification taxonomy section (4-level: exists -> substantive -> wired -> data-flow verified). |
| Inline step in `scripts/apply_gstack_patches.sh` (`apply_safety_frontmatter`) — no patch file | `ship/SKILL.md`, `land-and-deploy/SKILL.md` | Injected inline during patch application: adds `disable-model-invocation: true` after the `name:` line in each skill's frontmatter. |

Genesis no longer ships a `codex` overlay: the upstream gstack `codex` skill is
used as-is. The old overlay was a whole-file copy captured at the v0.13 baseline
below, so re-applying it replaced the current upstream skill with an outdated
one. An install that customises its `codex` skill maintains that customisation
locally.

The safety-frontmatter row above is not a file in this directory: there is no
`safety-frontmatter.patch`, and no description-trim patch — the
`apply_safety_frontmatter` function in `scripts/apply_gstack_patches.sh` inserts
the directive inline at patch-application time.

## Baseline

These patches were captured against gstack commit:
```
cd66fc2f890982351e3178925be563681d0ab2c5
fix: 6 critical fixes + community PR guardrails (v0.13.2.0) (#602)
```

## Updating Patches

When gstack updates cause conflicts:
1. Run `scripts/apply_gstack_patches.sh` — it will report conflicts
2. Resolve manually in gstack dir
3. Copy updated files back: `cp ~/.claude/skills/gstack/<path> config/gstack-patches/<name>`
4. Update this README with the new baseline commit
