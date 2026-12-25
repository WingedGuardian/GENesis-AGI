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
available. A damaged managed release is quarantined after its replacement has
been verified. Reverting a pin in a reviewed change and running the full updater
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

Full update aligns the CLIs after its rollback-capable stages and server
health verification. An unhealthy or operator-stopped server leaves the
previous selection in place, including on a same-commit retry. A failure is
reported as `harness_pins` degradation. A later update retries at the same
commit and records recovery when the server is healthy. When this feature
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
3. For Antigravity, rerun the native instruction and guard probes and verify
   launch-time updater suppression. Qualify attached-server behavior
   separately where needed.
4. In disposable homes, exercise clean install, upgrade, same-pin rerun,
   failure recovery, rollback and PATH collisions. After an authorized full
   update, compare the managed and effective launch versions.

[Codex startup configuration](https://learn.chatgpt.com/docs/config-file/config-reference) ·
[Antigravity updater controls](https://antigravity.google/docs/cli/troubleshooting/)
