- **Genesis starts learning rules from your corrections (stored only).** After
  each memory-extraction cycle, the turns you typed in foreground Claude Code
  sessions are checked by one model call for corrections. A correction that
  applies everywhere or to development work is stored as a learned rule, with
  your exact words as evidence; repeating a rule it already holds is recorded
  against that rule. Anything quoting Genesis's own replies is dropped, and a
  correction that would relax an approval or safety step, rests on pasted or
  quoted text, does not carry the rule in your own words, or is about one
  specific PR, issue or date is kept as a memory instead of a rule. The shipped
  `learned_rules` mode is `shadow`, so no session sees these rules yet; set
  `mode: off` to stop capture.
