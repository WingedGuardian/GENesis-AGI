# Dev-process stage artifacts on merged PRs: baseline measurement (#4735)

Read-only measurement, no enforcement. Question: how often do merged PRs
already carry each stage artifact without a gate forcing it, before anyone
chooses between hooks for interactive sessions and routing builds through
the orchestrator? Rerun with:

```
python3 scripts/pr_stage_artifacts.py --limit 200 --out report.json
```

## Run recorded here

Window: the 200 most recently merged PRs into `main`
(WingedGuardian/GENesis-AGI), merged 2026-11-23T22:55:10Z to
2026-12-12T19:55:30Z (PR numbers in the 4983 to 5540 range, as fetched).

| artifact | count | denominator | rate |
|---|---:|---:|---:|
| spec_or_plan_reference | 185 | 200 | 92.5% |
| failing_then_passing_test | 18 | 200 | 9.0% |
| failing_then_passing_test (code-changing PRs only) | 17 | 175 | 9.7% |
| red_cause | 0 | 200 | 0.0% |
| independent_review | 134 | 200 | 67.0% |
| verification_line | 189 | 200 | 94.5% |

Evidence sub-counts (a PR can carry several):

- spec_or_plan_reference: `Premise checks` heading 151, issue/PR reference
  133, spec/plan/design heading 6, spec/plan document path 0. Without the
  premise heading the count is the 133 with an issue/PR reference.
- failing_then_passing_test: fail-before phrasing 49, pass-after phrasing
  52, explicit assert-changed/red-green phrase 0, test-file change 186.
  The artifact needs both sides (or the explicit phrase), so 65 PRs with
  exactly one side recorded do not count.
- red_cause: explicit `red_cause`/cause-label 0; broader "root cause"
  mention 4, reported as evidence only.
- independent_review: human reviewer 17, bot reviewer 132. Almost all
  recorded independent review on merged PRs is bot review; human
  independent review is 17 of 200.
- verification_line: explicit result line (for example `N passed`) 129,
  testing/verification heading with a result in its section 183.

## How to read it

- Detectors are conservative text/structure rules over the PR title, body,
  author comments, reviews, and changed paths (see the script docstring
  for the exact rules). They count recorded evidence in the PR, not a
  re-run of the suite on the base commit, so assert-changed is a lower
  bound: loose phrasings that record only one side are missed.
- `gh` returns at most 100 file paths per PR, which bounds the
  code-changing and test-change flags.
- The stage-machine terms really are absent from `main` before this
  change: `git grep` on main for `red_cause`, `assert-changed`,
  `stage_gate`, `_UNCALIBRATED`, `review_independence` returns 0 hits.
  After this change the only hits are this script, its tests, and this
  report, which name the terms as detectors.

The decision the numbers feed (the maintainer's, following #3618) is not
made here. What they say: spec/plan references and verification lines are
already near-universal on merged PRs, independent review usually means a
bot, recorded red causes do not exist yet, and explicit
fail-then-pass evidence is rare (under 10% even where a test could have
gone red).
