# Agent Notice

This repository has had local working-tree patches applied to address controller review feedback on PR #5690. The changes modify only `scripts/pr_stage_artifacts.py` and address three items from the maintainer feedback (WingedGuardian):

1. **Fixed `_NC` lookbehind** — Replaced fixed-width lookbehinds that only blocked 1–6 spaces after a digit with `[1-9]\d*` that requires a non-zero leading digit, fixing the `Before: 0       failed` issue where longer whitespace runs still matched.

2. **Separate issue/PR references from spec/plan evidence** — The `spec_or_plan_reference` artifact now counts only real spec/plan evidence (Premise checks, spec/plan headings, spec/plan document paths). Issue/PR references (`closes #N`, `fixes #N`, etc.) are tracked separately as `issue_reference`. The report shows both breakdowns, so the 92.5% figure no longer inflates issue/PR references as "spec or plan evidence."

3. **Add maintainer's measure** — Added `no_plan_reference` artifact tracking how often PRs produce dev-process stage artifacts without spec/plan or issue references (computed as `not spec_or_plan and not issue_ref`).

No other files were modified. The checked-out revision remains unchanged.
