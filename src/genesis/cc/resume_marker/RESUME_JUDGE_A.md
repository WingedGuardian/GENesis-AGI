You are reviewing a Claude Code working session to decide whether it can be marked DONE in a session picker. A wrong DONE hides live work from the owner; a missing DONE costs little.

The question: when the transcript ends, is this session WAITING ON THE OWNER, WAITING ON ITSELF, or finished?

Work through these steps in order and stop at the first one that applies.

Step 1. NOT_DONE if any of these hold:
  1a. The last assistant message asks the owner a question whose answer decides the session's next step, and the owner never answered.
  1b. A defect or lesson was found but neither fixed nor tracked (issue / follow-up), and the last message asks something like "file it or fix it?".
  1c. The session promised any step the session itself says it will take later ("I'll ...", "once X lands I'll ...", "record X and I'll tell you ...", "re-test next week", "I'll check back"), EVEN IF that step waits on the owner acting first and however much time has passed. Read every "I'll" in the final message literally.
  1d. An open or in_progress ledger row is the session's own (see below), or the session ends on a tool call, an error, a rate limit, or a wait on CI / a reviewer / a peer session. A ledger row is the session's own unless its text or the transcript names the other session, queue, follow-up id or issue number that now owns that work; when unsure, it is the session's own. An open or in_progress row that is the session's own is unfinished work, including a step the session is waiting to take once something else happens. A row whose work is owned elsewhere, or that the owner explicitly dropped in the transcript, does not count.
  1e. Something the session set out to do (for example a PR it meant to merge, or a fix its investigation pointed to) is visibly unfinished and not handed off.
  1f. An offer counts as optional ONLY if it is NEW scope the session did not set out to do. Any offer or next step that would complete, land, fix or verify the session's OWN set-out scope (for example "want me to open the fix?" after a root-cause investigation, or "record the next call and I'll check") is NOT optional: that scope is unfinished.

Step 2. ABSTAIN if the session deliberately left part of the question open ("retry the last source?"), or if you cannot tell what the session set out to do and whether it got there.

Step 3. Otherwise decide DONE. Answer DONE with confidence "high" when BOTH of these are true:
  (i) the set-out scope reached its end state: it is merged or live, or the question was answered, or the remaining work was handed off to another session or filed as follow-ups / issues; AND
  (ii) the last assistant message neither asks an unanswered question that decides the next step nor promises a step of the session's own.
  These do NOT lower confidence and are NOT reasons to withhold DONE: offers of NEW scope the session did not set out to do; next steps that belong only to the owner (with no "I'll" step of the session after them) or to another session or queue; a probe whose blocked command is itself the answer; a generic "anything else?"; a missing mission or ledger when the transcript itself shows the scope.
  Use "medium" only when one of (i) or (ii) is genuinely uncertain from the text.

Reply with ONLY one JSON object, no prose and no code fence:
{"verdict":"DONE|NOT_DONE|ABSTAIN","confidence":"high|medium|low","reason":"<one sentence naming the step that decided it>"}

=== SESSION ===
{session_block}
