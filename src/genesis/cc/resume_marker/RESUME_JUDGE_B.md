SESSION MATERIAL
{session_block}

END OF SESSION MATERIAL

Who is this session waiting on? Pick exactly one.

- "self": the session still owes work it set out to do or promised to do: an unmerged PR it meant to merge, a step it said it would take later, an unresolved finding, an open/in_progress ledger row that is the session's own (A ledger row is the session's own unless its text or the transcript names the other session, queue, follow-up id or issue number that now owns that work; when unsure, it is the session's own. An open or in_progress row that is the session's own is unfinished work, including a step the session is waiting to take once something else happens. A row whose work is owned elsewhere, or that the owner explicitly dropped in the transcript, does not count), an ending mid tool call or on an error, a wait on CI, a reviewer or a peer session.
- "owner": the session ended on a question to the owner whose answer would decide what the session does next, and no answer came.
- "nobody": the session's scope reached its end state: merged or live, answered, or handed off to another session / recorded as follow-ups or issues. Handing the last step to another session or queue still counts as nobody.
- "unclear": you cannot tell which of the above holds.

Checklist from earlier audits (each overrides a surface impression):
(a) Unanswered owner question that decides the next step: owner.
(b) A defect or lesson found, neither fixed nor filed, ending on "file or fix?": owner.
(c) The session committed to any step the session itself says it will take later ("I'll ...", "once X lands I'll ...", "record X and I'll tell you ...", "re-test next week", "I'll check back"), EVEN IF that step waits on the owner acting first and however much time has passed. Read every "I'll" in the final message literally. -> self.
(d) The session deliberately left part of the question open (e.g. "retry the last source?"): unclear.
(e) An offer counts as optional ONLY if it is NEW scope the session did not set out to do. Any offer or next step that would complete, land, fix or verify the session's OWN set-out scope (for example "want me to open the fix?" after a root-cause investigation, or "record the next call and I'll check") is NOT optional: that scope is unfinished. -> self.
(f) These do NOT make it self or owner: offers of NEW scope the session did not set out to do; next steps that belong only to the owner (with no "I'll" step of the session after them) or to another session or queue; a probe whose blocked command is itself the answer; a generic "anything else?".

Mapping to the answer:
- self or owner -> NOT_DONE.
- unclear -> ABSTAIN.
- nobody -> DONE. Give confidence "high" whenever both hold: the scope reached its end state (merged/live/answered, or handed off or filed), and the final assistant message contains no unanswered deciding question and no promise of a step of its own. Do not drop to "medium" merely because a mission or ledger is absent, or because the message offers NEW scope (see (e) for what is not optional). Use "medium" only if one of those two conditions is actually in doubt.

Output exactly one JSON object and nothing else:
{"verdict":"DONE|NOT_DONE|ABSTAIN","confidence":"high|medium|low","reason":"<who it waits on, one sentence>"}
