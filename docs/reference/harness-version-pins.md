# Genesis harness version pins

On Linux x86-64, the fresh installer, standalone bootstrap and full update
reconcile managed Codex. Antigravity alignment is optional. An existing
`agy` or a managed release makes it eligible. Use
`GENESIS_INSTALL_ANTIGRAVITY=1` to opt in on a fresh install. Other platforms
keep their existing harness installations.

| CLI | Repository pin | Managed launch |
| --- | --- | --- |
| Codex | [Contained qualification package](../../scripts/ci/codex_qualification_pin.toml) | Selects a local process with `--no-daemon` and disables startup update checks. |
| Antigravity | [Linux x64 package](../../scripts/lib/antigravity_pin.toml) | Supplies `AGY_CLI_DISABLE_AUTO_UPDATE=true` to the process it starts. |

The aligner verifies the archive and each executable, then publishes the
complete release under `~/.local/share/genesis/harnesses`. A failed download
or verification leaves the previous selector intact. Older releases remain
available. Repair verifies the replacement and swaps both directories in
one Linux `renameat2(RENAME_EXCHANGE)` operation. The damaged copy remains
under `.damaged-*/<version>` next to the repaired release. If the system
cannot exchange directories, the existing release stays in place and the
repair reports a warning. Reverting a pin in a reviewed change and running the full updater
selects the prior verified release again.

Run `python3 -I -S scripts/lib/harness_align.py --status` to compare the pin,
managed version and command on PATH. A different managed selection is reported
by its release directory. The current pin is verified against its recorded checksums.
Automated alignment reports an unmanaged
PATH command without running its version probe. Genesis creates a `~/.local/bin` alias
only when the command has no existing owner. Use the command under
`~/.local/share/genesis/harnesses/bin` when a user launcher takes precedence.
Unmanaged commands keep their own updater settings. Existing sessions and
shared servers remain on the binaries they started with.

Full update finishes deployment bookkeeping before aligning the CLIs.
It allows five minutes total for both packages, including time waiting
for the aligner lock. After that it requests termination and allows ten
seconds for cleanup before a forced stop. The next healthy update retries.
On a same-commit retry it acknowledges the verified restart first.
An unhealthy or operator-stopped server leaves the previous selection in
place. Package work alone never writes a deployment success or clears a
deployment failure.

On supported hosts the updater creates the empty directory
`~/.genesis/harness_pins_pending` before alignment or when a full upgrade
defers it for a stopped server. A failed or interrupted check leaves the
marker in place. The status command above reports it separately from the
installed versions. Run the full updater again with a healthy server, even
at the same commit. A successful check removes the marker. A standalone
installation does not clear the full updater's pending check.

When this feature
first arrives through a full update, bootstrap defers alignment because the
previous updater still owns the health check. Run the updater again after
that first update succeeds. A code-only deploy leaves packages alone. See the
[validator launcher](codex-validator-launcher.md) for its binary checks and
one-launch owner override.

## Unattended Codex reviews

On Linux x86-64 the executor and contribution reviewer use the selected
managed release, independent of the interactive command on PATH. The child
requires the dispatched marker, checks that the selection matches the
repository pin and verifies both executable hashes before running Codex
locally with startup updates disabled. No download or repair runs during a
review. The validator override does not apply to unattended reviews.

Each review starts a new helper that reads the Codex pin from disk.
Changing the helper or pin invalidates the deployment check. Neither
change alone requires a server restart. Run the full updater to align
the installed pair after changing the pin.

Until alignment completes, or if verification fails, the Codex review is
unavailable. Autonomy tries its remaining reviewers. The contribution flow
keeps its consent step and reports an unavailable review if the chain is
exhausted. Run a healthy full update to reconcile the release. Other
platforms retain PATH selection.

## Bumping a pin

1. Select an exact vendor Linux x64 archive. Check the version and publisher
   digest, then record the digests of the verified native files.
2. For Codex, update the shared reference and run both contained native
   workflows and independent readbacks on the proposed commit. Recheck
   instruction delivery and managed validator selection.
3. Before moving the Antigravity pin, verify launch-time updater suppression
   and rerun the opt-in native probes in a disposable trusted workspace with
   synthetic data. Record the CLI version and results for each check.
   - Check instruction delivery and workspace MCP startup from the root,
     a nested directory and a linked worktree. Check the working directory,
     hook counts, trust behavior and duplicate server starts.
   - Check the parent process and dispatch marker for hook and MCP children.
     Verify lazy MCP routing with the server name, tool name and arguments.
   - Check startup and per-turn context delivery, truncation, split messages
     and resume behavior. Check hook timeouts, subagent events and actual
     write denial under always-proceed and request-review.
   - Test attached sessions separately against a signed-in server. Record
     attended approval results separately from headless probes. Keep any
     missing result open when preparing a candidate.
4. In disposable homes, exercise clean install, upgrade, same-pin rerun,
   failure recovery, rollback and PATH collisions. After an authorized full
   update, compare the managed and effective launch versions.

[Codex startup configuration](https://learn.chatgpt.com/docs/config-file/config-reference) ·
[Antigravity updater controls](https://antigravity.google/docs/cli/troubleshooting/)

### Antigravity 1.6.2

Use the exact Linux x64 release asset and its recorded archive and executable
digests. A newer updater manifest does not change this selection. Rehearse
the upgrade and rollback in an isolated home before adopting a managed command.
For an existing installation, record the original executable and preserve it
for rollback. Confirm that a fresh shell resolves the managed launcher and
that the child receives the updater setting without help from shell startup.

The CLI can overlap read calls. Check tool attribution and results for each
call separately. In always-proceed mode a saved ask rule alone did not stop
fixture writes. Require Genesis to deny protected calls before execution.
Test both owner and dispatched paths and record attached-server checks
separately from local CLI results.
