- **The file viewer's `secrets.env` setting is hardened, and file-viewer writes
  handle bad text cleanly.** An edit that would leave `secrets.env` empty or with no
  `KEY=value` line is refused (HTTP 422) and the file is left untouched. While
  `file_viewer_secrets` is on, the owner has one open critical alert, paged once per
  on period with no reminders while it stays on, server outages included: the server checks the setting's
  effective state every few minutes and keeps that one alert open, so the alert
  follows a change made by any route, including a direct edit of the YAML, and
  resolves once it is off again. Closing the alert once it has paged silences it
  until the setting is seen off; a close before it pages does not. An enable while
  `GENESIS_FILE_VIEWER_SECRETS_DISABLED` keeps the viewer off raises no alert, and
  turning it back on from Settings after an off no check had seen yet still pages once. Turning it on is also refused for an unsupervised background
  session and, on the dashboard, for any caller without a signed-in session; that
  refusal is best-effort (a session that can edit files can still change the YAML),
  and the effective-state alert is the backstop. Turning it off is always allowed.
  The dashboard's config editor no longer edits `file_viewer_secrets.yaml`, its
  `.local.yaml` overlay or a symlink to either, and now also refuses
  `autonomy_rules.yaml`, which the settings registry already marks read-only. Saving the file
  keeps its extended attributes and POSIX ACL, and refuses the save rather than
  drop an ACL it cannot copy. It also refuses to replace a read-only `secrets.env`
  (HTTP 403, and the viewer shows it as not writable) or one with another hard
  link (HTTP 409, since the other name would keep the old contents). Leftover temp
  files from an interrupted save are also cleared when the server starts, whether
  or not the setting is on. The setting applies only when the configured file is
  named exactly `secrets.env`. Writing or creating any file with text that has no
  UTF-8 form (such as a lone surrogate) returns HTTP 400 instead of a server error,
  and a refused create leaves no empty file behind.
