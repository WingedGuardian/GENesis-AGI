- **A store for rules Genesis learns from your corrections.** New database
  tables hold each learned rule (scoped to all sessions or to development
  sessions), the words of yours it rests on, and a history of every change, so
  any change can be undone; a rule you retire cannot be learned again. A new
  `learned_rules` setting (`mode` off/shadow/live, default shadow;
  `max_new_per_day`, default 10) controls it. Nothing captures rules or shows
  them to a session yet; those parts follow in later releases.
