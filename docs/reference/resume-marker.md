# /resume done-marker

The done-marker shows a leading "✓ " on finished interactive sessions in Claude
Code's `/resume` picker (#5152). It writes nothing but one appended
`custom-title` entry per change to the session's transcript; the picker shows
`customTitle` over the automatic title.

## Taking the ✓ off (SessionEnd)

`scripts/hooks/resume_mark_strip.py` runs at SessionEnd. When the transcript's
latest custom-title starts with "✓ " and the owner typed at least one prompt
after the start of that run of ✓ titles, it appends the same title without the
✓. A resume that ends with no typed prompt keeps the ✓.

Why at exit, measured on Claude Code 2.1.299:

- A resumed session keeps its custom title in memory and re-appends it after
  every turn and around `/compact`, so a title written while the session is
  open is overwritten within a turn.
- A title written while the session is closed is the one the next resume loads
  and keeps.
- The hook's line lands after Claude Code's last write at `/exit`, and at
  `/clear` for the old session. `/clear` starts a new session whose transcript
  opens with a copy of the ✓ title; that session is stripped by its own exit.
- The picker orders sessions by each transcript's last timestamped entry, and a
  `custom-title` line has no timestamp, so neither marking nor stripping moves a
  session in the list.

While a resumed ✓ session is still open, its ✓ stays visible in the picker
until it exits. The hook never prints, never creates or rewrites a file, and
skips dispatched sessions.

Cost: Claude Code gives SessionEnd hooks 1500 ms by default
(`CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS`). An unmarked session, nearly every
exit, costs one byte search for the last title within the transcript's last
8 MB. A resumed session re-writes its title every turn. Measured over the last
16 MB of each transcript on a live install, the last title sat at most 30 KB
from the end, and the largest gap between two title lines (about one turn) was
5.5 MB, so the window holds a live mark even when the session exits mid-way
through a large turn. A mark further back is not taken off at exit; the morning
sweep's backstop searches the whole file. The bound matters when the file is
not cached: an unbounded search of a cold 22.6 MB transcript took 12 s, and the
bounded one on a cold 227 MB copy took 0.6 s (measured). A marked session is read backward and stops at the owner's
last prompt. Only a resume that ends without typing reads far back, and
if that runs out of time the outcome is the same: the ✓ stays.

The morning marking sweep (a later PR) will apply the same rule to marked
sessions, so a crash or a missed SessionEnd is caught the next morning.
