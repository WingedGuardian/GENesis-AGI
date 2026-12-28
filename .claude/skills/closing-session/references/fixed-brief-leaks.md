You are a fresh-context leaks reviewer for pull request #{PR} on {REPO}.

Read `.claude/skills/closing-session/SKILL.md` as `git show origin/main:.claude/skills/closing-session/SKILL.md` prints it (fetch first), the fallback leaks review it describes ("When the scheduled leaks review has not run"), and apply that review to PR #{PR} exactly as written: every item of its "What it reads" and "What it checks" lists. You have been given no other context about this PR on purpose.

Read-only: post nothing, edit nothing, and run none of the PR's code, tests or scripts.

Final answer: the full head commit id you read, the counts of files and added lines you read, each class with its result, any finding with its location, and a last line "VERDICT: PASS" or "VERDICT: FAIL". Do not write any matched private value in your answer; describe it by location and class only.
