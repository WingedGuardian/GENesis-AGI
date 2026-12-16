---
type: added
---
An `area:gates` issue label marks review-gate work (the review, merge, push, commit and PR-open gates and the review tooling), which is maintainers-only. The issue filer defaults it to `maintainers-only` and refuses an invitation label beside it, as do the runtime filing lanes. The premise gate strips an invitation from it, including when `design-decided` is present. The issue-filing hook adds a non-blocking note when an issue names an enforcement-hook file but is filed under another area.
