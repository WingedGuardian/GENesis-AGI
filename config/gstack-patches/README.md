# GStack Patches

Genesis-specific customizations applied on top of gstack upstream.

**GStack updates wipe ALL local changes** (`git reset --hard origin/main`).
After any gstack upgrade, run `scripts/apply_gstack_patches.sh` to reapply.

## Patches

### Full File Overlays

| File | Target | What It Does |
|------|--------|-------------|
| `review-checklist.md` | `review/checklist.md` | Adds verification taxonomy section (4-level: exists -> substantive -> wired -> data-flow verified). |

Genesis no longer ships a `codex` overlay: the upstream gstack `codex` skill is
used as-is. The old overlay was a whole-file copy captured at the v0.13 baseline
below, so re-applying it replaced the current upstream skill with an outdated
one. An install that customises its `codex` skill maintains that customisation
locally.

### Inline Safety Frontmatter Step

The `disable-model-invocation: true` frontmatter entry is injected inline into
`SKILL.md` files during patch application via `scripts/apply_gstack_patches.sh`.
This is not a patch file — the `apply_safety_frontmatter` function inserts the
directive at skill registration time. No `safety-frontmatter.patch` file exists
in this directory.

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
