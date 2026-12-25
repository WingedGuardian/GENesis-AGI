- **The dashboard file viewer can show and edit the install's `secrets.env`, off by
  default.** A new `file_viewer_secrets` setting (`mode: off|on`), switched from the
  dashboard's Settings tab by a signed-in session (it asks for confirmation before
  saving it on), lets the Files tab
  list, read and edit the file the install's secrets resolver names, when that file
  lies inside the viewer's allowed roots; when the resolver names a file outside
  them (such as a home-config location), the setting has no effect. While it is
  on, every credential in that file is visible and editable to a signed-in
  operator; an install with no dashboard password cannot prove an operator, so the
  setting has no effect there either. Other credential files (`.env`,
  `credentials.json`, `service-account.json`, any `*secret*` path), any other
  `secrets.env`, and download, rename and delete of the file itself stay refused.
  The write is atomic, keeps the file's mode and owner, and uses a git-ignored temp
  name. File-viewer reads are sent with `Cache-Control: no-store`. Each read and
  write logs a warning with the path and the caller's address, never the contents.
  Invalid values fall back to off, a config layer that cannot be read or parsed
  (a dangling symlink included), or a base config that is empty or not a mapping,
  means off, and
  `GENESIS_FILE_VIEWER_SECRETS_DISABLED` set to any value except empty, `0`,
  `false`, `no` or `off` forces it off. A save whose temp file cannot be given the
  original's owner and group is refused, leaving the file unchanged.
