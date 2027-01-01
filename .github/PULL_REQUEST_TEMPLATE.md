## Summary

<!-- What does this PR do? Keep it brief. -->

## Related issue

<!-- If this PR resolves a tracked issue, link it with a CLOSING KEYWORD so the
     issue closes automatically when this merges to the default branch. A bare
     "#123" only cross-links — "Closes #123" (or Fixes/Resolves #123) closes it.
     Delete this section if there's no linked issue. -->

Closes #

## Changes

<!-- Bullet the key changes. -->

## Premise checks

<!-- The Change block of the premise form (.claude/docs/premise-check.md, "At plan
     and issue time"); a plan's section can be copied here. `Problem: as #N`
     stands for items 1 to 5 when the linked issue answers them; otherwise write
     1 to 5 out too. A PR-shape `Shape:` reason, when one is owed, goes on its
     own line as well: item 9 does not count as that line. -->

1. Problem: as #
6. Mechanism:
7. Alternatives:
8. Evidence:
9. Shape:

## Known gaps

<!-- Each point of the linked issue or spec that this PR does not build as written, with the reason. Write "None." when there is none. -->

## Testing

<!-- How did you verify this works? -->

- [ ] This branch has not been rebased, amended or force-pushed since it was first pushed (update it by merging `main`)
- [ ] `ruff check .` passes
- [ ] `pytest -v` passes
- [ ] `docs/architecture/CURRENT.md` updated (entry prose + `verified:` stamp) if subsystem capabilities changed

<!-- OPTIONAL but worth 10 seconds: declare the POST-MERGE end-to-end
     verification this change needs. Replace the line below with one of:

       E2E: <one-line plan for the post-merge verification>
       E2E: none — <reason there is no runtime surface to verify>

     `none` is a legitimate answer for a docs/prose PR. Leaving the line empty
     does not block the merge — but nothing else records the decision yet either:
     the per-merge verification row that will carry this automatically is not
     built (issue #1718), so today this line is the only record. Once it exists,
     declaring here pre-fills that row with what YOU know instead of leaving a
     validator to reverse-engineer it from the diff days later. (This guidance
     lives inside a comment on purpose: comments are stripped before the line is
     read, so the template can never fill itself in.)

     The marker is NOT pre-printed below. A bare `E2E:` parses as *present but
     empty*, which is reported as undeclared — so shipping one in the template
     would fire the advisory, with its full remedy block, on every PR whose
     author simply left the template alone. An advisory that fires on everything
     is one nobody reads. Type the whole line, or type nothing. -->
