- **Learned rules are written to files you can read.** Each time Genesis learns
  a rule from your corrections, it rewrites `learned/GLOBAL.md` and
  `learned/DEV.md` in the Genesis home directory. Each file opens with a fixed
  note: these rules never grant approval, never waive a safeguard, and lose to
  anything you wrote yourself. Each rule shows where it came from, when it was
  added and its id. When a file would pass its size budget, the oldest rules
  that do not fit are left out of it (they stay stored) and a line says how
  many. The files are
  written in `shadow` mode too, so you can inspect them, but no session reads
  them until the mode is `live`.
