- **Corrections you send Genesis in chat feed learned rules, and Genesis no
  longer edits your steering file.** Every message you send on Telegram (typed,
  a voice transcript, or a file's caption) now goes through the same correction
  check as your Claude Code sessions, not only messages after a turn judged a
  failure, and even when the reply itself fails. Terminal turns do too, except
  a session's first turn and the first after a restart, when Genesis has no
  earlier reply to check your quote against.
  Only your own messages count: not other allowed Telegram users, not forwarded
  messages, and on a quote-reply only your reply, never the message you quoted.
  Words quoted from Genesis's own recent replies in the conversation (the last
  200 messages) are not taken as yours. Genesis no longer appends rules to
  `STEERING.local.md` on its own: that file is now only what you write in it.
  With the `learned_rules` mode set to `off`, nothing is captured.
