### Fixed

- The VNC move/click subprocesses are now killed AND reaped on timeout and on cancellation, closing the zombie/leak path issue #1890 reported at both `vncdo` waits; cancellation still propagates after cleanup.
