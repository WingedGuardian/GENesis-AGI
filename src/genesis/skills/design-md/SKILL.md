---
name: design-md
description: >
  Author, lint, diff and export Google's DESIGN.md design-system files
  (machine-readable YAML design tokens plus prose rationale). This skill
  should be used when the user asks to "write a DESIGN.md", "lint my
  DESIGN.md", "create design tokens", "check WCAG contrast" in a palette, or
  "export design tokens to Tailwind or DTCG". Do NOT use for one-off UI
  direction (the taste skill sets the dials; DESIGN.md records the resulting
  values) or purely visual inspiration.
keywords: [tokens, wcag, dtcg, palette]
consumer: cc_foreground
phase: 10
skill_type: workflow
---

# DESIGN.md

DESIGN.md is Google's open format (Apache-2.0, `google-labs-code/design.md`)
for describing a visual identity to coding agents. One file combines:

- **YAML front matter** — machine-readable design tokens (normative values)
- **Markdown body** — human-readable rationale, organized into canonical sections

Tokens give exact values. Prose tells agents *why* those values exist and how
to apply them. The pinned CLI (`@google/design.md@0.4.0`) lints structure,
token references and WCAG contrast, diffs versions for regressions, and
exports to Tailwind, DTCG or CSS custom properties.

Adapted from the Hermes Agent `design-md` skill v1.1.0 (MIT,
NousResearch/hermes-agent, `optional-skills/creative/design-md/`), retargeted
to Claude Code tools and re-verified against the pinned CLI. Changes from the
source are listed under Spec source of truth.

## Workflow Pattern

Sequential Workflow Orchestration (Think, Plan, Execute, Verify), with an
Iterative Refinement quality gate: author, lint, fix findings, re-lint. Cap
the loop at 3 rounds, then report remaining findings instead of looping.

## Relationship to `taste`

- Run `taste` first when setting design direction: it sets the variance,
  motion and density dials deliberately, before any UI is generated.
- Record the resulting values in `DESIGN.md` afterwards, so later UI work
  inherits exact tokens instead of relitigating the palette and type scale.
- Use `taste` for a one-off screen with no spec file. Use this skill for the
  formal spec file itself, its validation, and its exports.

Out of scope: a `DESIGN.md` for the Genesis dashboard. The dashboard mixes a
legacy palette with the newer `css/tokens.css`, so a file mirroring
`tokens.css` would describe only part of what renders. That needs a separate
design decision first; do not create one under this skill.

## When to Use

- Create a `DESIGN.md` file, design tokens, or a design-system spec.
- Lint, diff, extend or export an existing `DESIGN.md`.
- Validate color-palette contrast against WCAG AA.
- Port a style guide into a format coding agents can consume, or export the
  tokens to Tailwind, DTCG or CSS custom properties.

Do NOT use for setting the direction of a single screen (use `taste`), for
designing a database or API schema, or for purely visual inspiration.

## File Anatomy

```md
---
version: alpha
name: Heritage
description: Architectural minimalism meets journalistic gravitas.
colors:
  primary: "#1A1C1E"
  secondary: "#6C7278"
  tertiary: "#B8422E"
  neutral: "#F7F5F2"
typography:
  h1:
    fontFamily: Public Sans
    fontSize: 3rem
    fontWeight: 700
    lineHeight: 1.1
    letterSpacing: "-0.02em"
  body-md:
    fontFamily: Public Sans
    fontSize: 1rem
rounded:
  sm: 4px
  md: 8px
spacing:
  sm: 8px
  md: 16px
components:
  button-primary:
    backgroundColor: "{colors.tertiary}"
    textColor: "#FFFFFF"
    rounded: "{rounded.sm}"
    padding: 12px
  button-primary-hover:
    backgroundColor: "{colors.primary}"
---

## Overview

Architectural Minimalism meets Journalistic Gravitas...

## Colors

- **Primary (#1A1C1E):** Deep ink for headlines and core text.
- **Tertiary (#B8422E):** "Boston Clay" — the sole driver for interaction.

## Typography

Public Sans for everything except small all-caps labels...

## Components

`button-primary` is the only high-emphasis action on a page...
```

Copy `templates/starter.md` (relative to this skill) as a starting point and
replace the values. The starter lints clean against the pinned CLI.

## Token Types

| Type | Format | Example |
|------|--------|---------|
| Color | any CSS color (hex, `rgb()`, `oklch()`, named) | `"#1A1C1E"`, `"oklch(62% 0.18 250)"` |
| Dimension | number + unit (`px`, `em`, `rem`) | `48px`, `"-0.02em"` |
| Token reference | `{path.to.token}` | `{colors.primary}` |
| Typography | object with `fontFamily`, `fontSize`, `fontWeight`, `lineHeight`, `letterSpacing`, `fontFeature`, `fontVariation` | see above |

Component property whitelist: `backgroundColor`, `textColor`, `typography`,
`rounded`, `padding`, `size`, `height`, `width`. Variants (hover, active,
pressed) are **separate component entries** with related key names
(`button-primary-hover`), not nested. The optional top-level `omitted:` key
lists sections intentionally absent, with an optional reason per section;
the linter validates it (`omitted-rules`).

## Canonical Section Order

Sections are optional, but present ones must appear in this order (as printed
by the pinned CLI `spec` output):

1. Overview (alias: Brand & Style)
2. Colors
3. Typography
4. Layout (alias: Layout & Spacing)
5. Elevation & Depth (alias: Elevation)
6. Shapes
7. Components
8. Do's and Don'ts

Unknown sections are preserved, not errored. Duplicate headings are rejected
by spec consumers. Reorder prose into the canonical order before saving.

## Workflow: Authoring a New DESIGN.md

1. Ask for the brand tone, accent color and typography direction when they
   are missing; infer them only when a site, image or brief supplies them.
2. Start from `templates/starter.md`. Read it first, then replace the values.
3. Write `DESIGN.md` at the project root with the Write tool. Always include
   `name:` and a `colors:` map containing `primary:`; other token groups are
   optional but encouraged.
4. Use token references (`{colors.primary}`) in `components:` instead of
   re-typing hex values. Keep the palette single-source.
5. Lint the file (below). Fix errors and accessibility warnings, then re-lint,
   up to 3 rounds.
6. Export only when asked or when the project consumes an export. Write
   exports next to `DESIGN.md` (`tailwind.theme.json`, `tokens.json`,
   `theme.css`). Lint first: successful export does not imply a clean lint.

## Workflow: Lint / Diff / Export

The CLI is `@google/design.md` on npm (Node). Pin the exact version in
**every** invocation: the format is still `alpha`, and the published
lint-rule lists already disagree between the npm README, the GitHub main
branch and third-party docs. Never run the CLI unpinned.

```bash
# Validate structure + token references + WCAG contrast (exit 1 on errors)
npx -y @google/design.md@0.4.0 lint DESIGN.md

# Compare two versions (exit 1 when the after file regresses)
npx -y @google/design.md@0.4.0 diff DESIGN.md DESIGN-v2.md

# Export to Tailwind v3 theme JSON (`tailwind` is a back-compat alias)
npx -y @google/design.md@0.4.0 export --format json-tailwind DESIGN.md > tailwind.theme.json

# Export to a Tailwind v4 CSS @theme block (--color-*, --text-*, --radius-*, ...)
npx -y @google/design.md@0.4.0 export --format css-tailwind DESIGN.md > theme.css

# Export to W3C DTCG (Design Tokens Format Module) JSON
npx -y @google/design.md@0.4.0 export --format dtcg DESIGN.md > tokens.json

# Export to CSS custom properties (--prefix sets the property prefix)
npx -y @google/design.md@0.4.0 export --format css-vars --prefix brand DESIGN.md > theme-vars.css

# Print the pinned spec and its active lint rules (runtime source of truth)
npx -y @google/design.md@0.4.0 spec --rules --format json
```

`lint` and `diff` accept `-` for stdin and emit JSON by default (`spec` defaults to Markdown and takes no input file; `export` requires `--format` and can emit CSS or JSON). `lint` warnings
alone exit 0. `export` exits 0 on a successful export regardless of lint
findings in the source — run `lint` separately to gate on those.

On Windows, the `design.md` bin name can collide with the `.md` file
association (silent no-op, or the file opens in an editor). Use the dot-free
alias, still pinned:
`npx -y -p @google/design.md@0.4.0 designmd lint DESIGN.md`.

### Lint Rule Reference (11 rules, pinned CLI 0.4.0)

Query `spec --rules-only --format json` from the pinned CLI instead of
trusting this list after any version bump.

- `broken-ref` (error) — unresolved `{colors.missing}` references, unknown
  component sub-tokens, broken external `@` references
- `missing-primary` (warning) — colors defined but no `primary` token
- `contrast-ratio` (warning) — component `textColor`/`backgroundColor` below
  WCAG AA minimum 4.5:1; call this out explicitly in the summary
- `missing-typography` (warning) — colors defined but no typography tokens
- `orphaned-tokens` (warning) — color tokens never referenced by a component
- `section-order` (warning) — sections out of canonical order
- `unknown-key` (warning) — top-level key resembling a schema-key typo
  (`colours:` → `colors:`); custom extension keys stay silent
- `token-like-ignored` (warning) — unknown top-level key holding token-like
  values, so its tokens will be silently ignored on export
- `token-summary`, `missing-sections`, `omitted-rules` (info) — token counts,
  absent optional sections, and validation of the `omitted:` configuration

## Without Bash (Degraded Path)

When a session has no Bash tool, or `npx` cannot run (no Node, no network):
author and read `DESIGN.md` only. Write the file with the Write/Edit tools,
check quoted hex values, quoted negative dimensions, dotted reference paths
and canonical section order by eye against Pitfalls below, and report lint
as **not run**, with the exact pinned command for the user to run. Never
claim validation that did not run.

## Pitfalls

- **Quote hex colors.** Write `primary: "#1A1C1E"`. Unquoted, `#` starts a
  YAML comment and the value truncates.
- **Quote negative dimensions.** Write `letterSpacing: "-0.02em"`, not
  `letterSpacing: -0.02em`.
- **Do not nest component variants.** `button-primary.hover` is wrong;
  `button-primary-hover` as a sibling key is right.
- **Check typography sub-keys character by character.** At pinned 0.4.0 the
  linter warns on an unrecognized sub-key (a `fontwight:` typo produces a
  warning naming the valid properties), but export still drops unknown
  sub-properties. Run lint before export, and spell sub-keys exactly:
  `fontFamily`, `fontSize`, `fontWeight`, `lineHeight`, `letterSpacing`,
  `fontFeature`, `fontVariation`.
- **Resolve references by dotted path.** `{colors.primary}` works;
  `{primary}` does not.
- **Fix section order and duplicates even though lint only warns** (duplicates
  are rejected downstream). Reorder incoming prose to the canonical list
  before saving.
- **Treat the format as moving.** `version: alpha` is current. On any CLI
  upgrade, bump the pin deliberately in every invocation, re-run
  `spec --rules-only --format json`, and reconcile this skill's rule list,
  section order and schema against that output — GitHub `main` already
  documents sections and a `motion:` group that the pinned 0.4.0 spec does
  not contain.

## Output Format

```yaml
file: DESIGN.md
lint: <errors>/<warnings>/<infos> counts, or "not run (no Bash)"
fixed:
  - <finding addressed, e.g. broken-ref {colors.teiary} -> {colors.tertiary}>
remaining_findings:
  - <path>: <message>
exports:
  - <path written, or "none requested">
```

Report WCAG contrast findings explicitly; they are the load-bearing reason
to run the CLI.

## Examples

### Fire Example

**Input:** "Write a DESIGN.md for this app with our color palette and design
tokens, then check it."
**Action:** Run the `taste` dial ritual if direction is unset, copy
`templates/starter.md`, replace values, write `DESIGN.md` with the Write
tool, then lint with the pinned CLI via Bash and fix findings. Report the
Output Format above, with WCAG findings called out.

### Don't-Fire Example

**Input:** "Design the database schema for the new service."
**Reason:** No design tokens, palette or spec file are involved. The word
"design" alone scores only as a loose name token, below the nudge threshold,
and the correct response is schema work, not this skill.

## Spec Source of Truth

- Format and CLI: https://github.com/google-labs-code/design.md (Apache-2.0),
  CLI `@google/design.md@0.4.0` pinned. Runtime truth is the pinned CLI's own
  `spec` output; upstream `examples/` files (e.g. `paws-and-paths`) are
  worked reference inputs.
- Skill text adapted from Hermes Agent `design-md` v1.1.0 (MIT,
  NousResearch/hermes-agent). Changes for Genesis: Claude Code tools replace
  Hermes tools (`write_file` → Write tool, terminal → Bash tool); the CLI pin
  `0.4.0` is added to every invocation; the lint-rule list reflects 0.4.0
  (11 rules — `token-like-ignored` and `omitted-rules` postdate the source's
  9-rule list for 0.3.0); section order and schema follow pinned 0.4.0 `spec`
  output (8 sections, no `motion:` group); the typography-typo pitfall is
  corrected for 0.4.0 behavior; the `css-vars` export format is included;
  the `taste` relationship, the no-Bash degraded path and the Genesis
  dashboard exclusion are Genesis-specific additions.
