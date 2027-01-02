# Shared Serena for the main checkout

Serena 2.1.0 can serve multiple MCP clients through native Streamable HTTP.
This integration is opt-in and shares only the canonical main checkout.
The loopback services trust local users and processes. Profile separation is
configuration separation, not authentication or a cross-user security boundary. It
maintains separate Claude and Codex profiles; linked worktrees use native stdio
against their nearest project boundary. Editing a shared checkout changes the
same files for all its clients, as it does without sharing.

Shared services explicitly select the classic tool interface. Startup uses the
provider's MCP 2.2 HTTP client and refuses REPL, project switching or mode
switching in the actual exposed tools, including a project-level REPL override.
Native stdio keeps upstream configuration behavior; Serena 2.x defaults new
configurations to REPL while migrating an absent interface setting to tools.

## Enable

Install Serena 2.1.0 and Terse, then run from the main checkout:

```bash
python3 scripts/serena_shared.py configure --main "$PWD" --enable
```

This snapshots native global settings and each effective context into
`~/.genesis/serena-shared/`, installs and enables two systemd user services,
and records opt-in settings in `~/.genesis/config/serena-shared.json`.
Native custom modes, prompt templates and global memories remain linked to
their original provider home so customizations and memory edits are preserved.
An existing resource containing data is never silently replaced.
`GENESIS_HOME` relocates the settings/provider-home root and must expand to an
absolute path; relative overrides are refused to prevent configuration and launch
from selecting different markers in different working directories. Both profiles use
native single-project mode; the Codex context retains its native name for
OpenAI tool schemas. Dashboard and GUI surfaces are disabled. Ports 9165 and
9166 must be free. Checkout paths ending in whitespace or a backslash are
rejected before configuration changes. Startup also checks the actual native exposed tools and
refuses any configuration that reintroduces project or mode switching.
Enable/disable transitions take one per-user process lock, including preflight
and final publication. Shared launchers hold a shared lock from settings read
through the lifetime of the selected relay and check the running provider’s
checkout before attaching. A stale marker in another configuration root refuses.
Configure refuses while shared clients or another configuration are active;
close shared MCP connections before enabling, disabling or changing snapshots.
Native stdio/worktree clients release this lock before starting their provider.
Revalidate inherited lock ownership when upgrading either transport. Version
2.1.0 is checked before changing configuration and again at service startup;
Automatic upgrades skip immediately if that lock is busy; otherwise they take it and require both managed services to be
stopped and disabled (or persistently masked), regardless of `GENESIS_HOME`.
Unreadable user-manager state skips the optional upgrade with a warning; it
does not stop installation of Genesis. Native upgrades remain available when
no shared services are installed.
An occupied port refuses configuration. Stop the two owned
services before deliberately refreshing snapshots with another configure run.

Configure clients to execute `.claude/mcp/run-serena --context claude-code`
or `.claude/mcp/run-serena --context codex`. Bootstrap and install register the
Claude launcher. Codex registration remains an install-local choice.
Existing sessions keep their transport until they reconnect.

### Claude transport and rollback

On a verified shared main checkout Claude uses the Serena provider's SDK
by default. Codex uses Terse. Linked worktrees and installations without
sharing continue to use native stdio.

To roll back for new shared Claude connections, launch with
`GENESIS_SERENA_SDK_STDIO=0 claude`. Only the literal `0` selects Terse.
Remove the setting and reconnect to restore the SDK. The previous explicit
`1` still selects the SDK. Neither change requires a provider restart.
Check the environment passed to the launcher if the client filters variables.

For shared Claude, the launcher uses the interpreter of the active systemd
service. It checks the provider arguments, executable, shebang and main PID
through Linux procfs. The client still needs `systemctl` on PATH. It can
omit Serena or have a different Serena installed. Native launches still
need Serena and the Terse route still needs Terse. The service interpreter
needs MCP 2.2.0. If the provider changed or its identity cannot be checked,
verify the service before reconnecting or using the explicit rollback.
The relay runs in the provider's isolated interpreter.
It forwards the SDK's stdio and HTTP streams without Terse transformations.
The relay tracks the response to the client's initialization request. It
sends the server-selected handshake version on subsequent HTTP requests,
including the standing GET and session DELETE. Start a fresh relay for a new
handshake. Unsupported handshake versions close the connection.
An open GET suspends this server's 30-minute idle timer. The SDK also
correlates a session-lost HTTP error with the pending request, forwards
cancellation alongside pending requests and requests cleanup on EOF, a
broken output pipe or SIGTERM. The relay stops forwarding even if stdin stays open.
The two-second cleanup budget starts at the first disconnect, SIGTERM or end of
forwarding. Further termination signals do not reset it. A blocked notification
can exhaust that budget before the relay can send DELETE. An input frame over 128 MiB
closes the relay connection without forwarding a partial message.
Cancellation delivery does not establish that a running language-server
operation stopped. On a service restart, reconnect the client and verify
any pending edit against source before retrying. The relay never replays it.
An incompatible SDK fails startup. Do not install a second provider as fallback.

Use Serena's Python to run `scripts/ci/serena_expiry_smoke.py` for a disposable
loopback test of version negotiation, cancellation, expiry, request IDs,
backpressure and cleanup, including repeated termination during DELETE. Run
`scripts/ci/serena_native_smoke.py --root "$PWD" --provider "$(readlink -f "$(command -v serena)")" --proxy "$(command -v terse)"`
with the same interpreter for the disposable two-profile provider test.

## Upgrade from 1.7.0

Coordinate the upgrade before deploying this version: a code-only deploy does
not replace an installed provider, and shared startup now requires 2.1.0.
Back up native global/project settings and both private profile snapshots, then
close Serena MCP connections and disable sharing with the command in Rollback.
Run the approved full update, whose guarded installer installs exactly 2.1.0
when the provider is absent or older. An already pinned version is a no-op;
newer or unreadable versions are preserved with a warning. Live clients,
enabled services or unreadable service state still prevent automatic upgrades.
Verify `serena --version`, enable sharing to refresh native context snapshots,
and reconnect the affected MCP clients. Conversations and terminals need not
restart. Do not expose authentication secrets generated by the native loader.

If qualification fails, keep sharing disabled while restoring the prior native
provider and saved configuration. The disabled launcher can use native stdio;
restoring the old shared service also requires the prior approved code with its
1.7.0 startup check. Do not restore an enabled marker before its service is ready.

## Verify and operate

```bash
systemctl --user status genesis-serena-claude-code genesis-serena-codex
journalctl --user -u genesis-serena-claude-code -u genesis-serena-codex
```

Each service has a 4 GiB hard limit, zero swap, two CPU quota, cgroup-owned
children, and at most three starts within five minutes after failures. Manual starts, including configure retries, also count toward that limit;
after repeated failures, fix the cause and wait for the five-minute interval
before retrying. Configure does not implicitly reset the failure counter. These
limits are based on the measured main-checkout experiment, not a guarantee for
arbitrary repository growth. Measure again before provider upgrades; service
startup refuses versions other than 2.1.0. Shared queries serialize through
Serena's native task executor.
The default Terse HTTP forwarding waits for each response before forwarding the
next message from that client. Cancellation therefore does not promptly
interrupt an outstanding provider call; this integration preserves that stock
behavior. Another client's connection remains usable.

A missing/failed shared service produces an MCP startup error without starting
another stdio server. Restore that service, then reconnect the affected MCP
client. Terminals and conversations are not killed. A service restart invalidates
its previous HTTP sessions; reconnect clients afterward. Worktree processes
retain their existing native stdio lifecycle and resource behavior.

## Rollback

```bash
python3 scripts/serena_shared.py configure --main "$PWD"
```

Close shared MCP connections first. This disables sharing in settings and then disables/stops the two owned
services. It does not require a working provider or proxy. Reconnect clients;
the same launcher now uses native stdio. Preserve provider snapshots for
inspection; they live under the existing backed-up `.genesis` directory.
Codebase MCP enablement and GitNexus indexing are independent of this change.

Relative `SERENA_HOME` overrides are resolved from the canonical main checkout, including when configure is invoked elsewhere. Native context discovery uses that same working directory; literal `~` is not expanded.
