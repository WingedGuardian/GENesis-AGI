"""Bootstrap step delegates for ``GenesisRuntime``.

Each subsystem has a corresponding ``runtime/init/<name>.py`` module
that owns its actual initialization logic. The methods on this mixin
are thin two-line passthroughs that exist so ``bootstrap()`` can
register them as named init steps via ``_run_init_step`` /
``_run_init_step_async`` (which want methods of the runtime, not free
functions).

Keeping the delegates separate from ``_core.py`` lets the bootstrap
orchestrator stay focused on sequencing while the per-subsystem init
logic stays in ``runtime/init/``. The mixin owns no state of its own
and has no ``__init__``.

``_probe_guardian_status`` is included here despite being a 24-line
non-delegate because it IS called as an init step from ``bootstrap()``;
keeping it adjacent to the other init steps is the pragmatic choice.
``_run_pipeline_cycle`` is also here because pipeline.run_pipeline_cycle
is the only non-init function the bootstrap layer wraps as a method on
the runtime.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
from pathlib import Path

from genesis.runtime.init import (
    autonomy,
    awareness,
    campaigns,
    cc_relay,
    db,
    direct_session,
    ego,
    health_data,
    inbox,
    learning,
    mail,
    memory,
    modules,
    observability,
    outreach,
    perception,
    pipeline,
    providers,
    reflection,
    reflex,
    router,
    secrets,
    surplus,
    tasks,
    user_jobs,
)

logger = logging.getLogger("genesis.runtime")

# OfficeCLI pinned SHA256 per arch. MUST stay in sync with the literal pins in
# scripts/bootstrap.sh (OCLI_SHA256_x64 / OCLI_SHA256_arm64) — bump both together
# on a version change (a drift-guard test asserts they match). The runtime probe
# re-verifies the on-disk binary against this so a corrupted/replaced binary is
# NOT used to render a deliverable (it degrades to pandoc/CSV instead).
_OFFICECLI_SHA256 = {
    "x64": "6a29c598a789b57c92c03e560907d3f131a4bd0a068785b1d338a86fc31a58a7",  # pragma: allowlist secret
    "arm64": "c50298e4698fcd1b15fe1a0f096405ad260b5c84d4440882582d0bba1e57bd49",  # pragma: allowlist secret
}


# The browser engine probe runs in a subprocess so this process never imports
# camoufox, which imports playwright. 60 s (owner, 2026-10-10): the probe reads
# files, and on camoufox >= 0.5 imports it (about 1.5 s here); a hung probe would
# stall bootstrap, so it is killed and the capability reads degraded.
_BROWSER_PROBE_CMD: tuple[str, ...] = (sys.executable, "-m", "genesis.browser.engine", "--json")
_BROWSER_PROBE_TIMEOUT_S = 60


class _InitDelegatesMixin:
    """Mixin: per-subsystem bootstrap step delegates."""

    def _load_secrets(self) -> None:
        secrets.load(self)

    async def _init_db(self) -> None:
        await db.init(self)

    async def _init_tool_registry(self) -> None:
        await db.init_tool_registry(self)

    def _init_observability(self) -> None:
        observability.init(self)

    def _init_providers(self) -> None:
        providers.init(self)

    async def _init_modules(self) -> None:
        await modules.init(self)

    async def _init_awareness(self) -> None:
        await awareness.init(self)

    def _init_router(self) -> None:
        router.init(self)

    def _init_perception(self) -> None:
        perception.init(self)

    async def _init_cc_relay(self) -> None:
        await cc_relay.init(self)

    async def _init_direct_session(self) -> None:
        await direct_session.init(self)

    async def _init_memory(self) -> None:
        await memory.init(self)

    async def _init_pipeline(self) -> None:
        await pipeline.init(self)

    async def _run_pipeline_cycle(self, profile_name: str) -> None:
        await pipeline.run_pipeline_cycle(self, profile_name)

    async def _init_surplus(self) -> None:
        await surplus.init(self)

    async def _init_learning(self) -> None:
        await learning.init(self)

    async def _init_reflection(self) -> None:
        await reflection.init(self)

    async def _init_inbox(self) -> None:
        await inbox.init(self)

    async def _init_mail(self) -> None:
        await mail.init(self)

    def _init_health_data(self) -> None:
        health_data.init(self)

    async def _init_outreach(self) -> None:
        await outreach.init(self)

    async def _init_campaigns(self) -> None:
        await campaigns.init(self)

    async def _init_user_jobs(self) -> None:
        await user_jobs.init(self)

    async def _init_autonomy(self) -> None:
        await autonomy.init(self)

    async def _init_ego(self) -> None:
        await ego.init(self)

    async def _init_tasks(self) -> None:
        await tasks.init(self)

    async def _init_reflex(self) -> None:
        await reflex.init(self)

    def _selfheal_credentials_startup(self) -> None:
        from genesis.runtime.init.cred_integrity import selfheal_startup

        selfheal_startup(self)

    def _init_cred_integrity(self) -> None:
        from genesis.runtime.init.cred_integrity import wire

        wire(self)

    async def _init_board(self) -> None:
        from genesis.runtime.init.board import init_board

        await init_board(self)

    def _init_alert_drain(self) -> None:
        from genesis.runtime.init.alert_drain import wire

        wire(self)

    async def _init_guardian_monitoring(self) -> None:
        from genesis.runtime.init.guardian import init_guardian_monitoring

        await init_guardian_monitoring(self)

    async def _init_sentinel(self) -> None:
        from genesis.runtime.init.sentinel import init_sentinel

        await init_sentinel(self)

    async def _init_infra_profile(self) -> None:
        from genesis.runtime.init.infra_profile import init_infra_profile

        await init_infra_profile(self)

    def _probe_guardian_status(self) -> None:
        """Check if the Guardian is alive by reading its heartbeat file.

        The Guardian runs on the host VM, not inside the container.
        It writes ~/.genesis/guardian_heartbeat.json every check cycle.
        Guardian is optional infrastructure, so this probe never raises:
        it sets ``_guardian_heartbeat_fresh`` (the ``guardian`` entry in
        ``_INIT_CHECKS``) only for a heartbeat younger than 120s with no
        stand-down marker or the deploy-owned ``"gateway_pause"`` stand-down,
        so a missing/stale/other-stand-down Guardian records ``degraded`` in
        the bootstrap manifest instead of ``ok`` (issue #1782). Actual
        staleness monitoring is handled by probe_guardian() in the health
        data infrastructure snapshot.
        """
        import json
        from datetime import UTC, datetime

        self._guardian_heartbeat_fresh = None
        self._bootstrap_reasons.pop("guardian", None)
        genesis_dir = Path.home() / ".genesis"
        heartbeat_path = genesis_dir / "guardian_heartbeat.json"
        try:
            data = json.loads(heartbeat_path.read_text())
            ts_str = data.get("timestamp", "")
            if ts_str:
                staleness = (datetime.now(UTC) - datetime.fromisoformat(ts_str)).total_seconds()
                logger.info("Guardian heartbeat: %.0fs ago", staleness)
                standdown = data.get("standdown")
                if staleness < 120 and (not standdown or standdown == "gateway_pause"):
                    self._guardian_heartbeat_fresh = True
                elif standdown and standdown != "gateway_pause":
                    self._bootstrap_reasons["guardian"] = f"Guardian standing down ({standdown})"
            else:
                logger.info("Guardian heartbeat file exists but missing timestamp")
        except FileNotFoundError:
            logger.info("Guardian heartbeat not found (Guardian may not be installed)")
            if (genesis_dir / "guardian_remote.yaml").exists():
                self._bootstrap_reasons["guardian"] = "Guardian configured but no heartbeat yet"
            else:
                self._bootstrap_reasons["guardian"] = "no Guardian configured"
        except (json.JSONDecodeError, ValueError, OSError, TypeError) as exc:
            logger.info("Guardian heartbeat unreadable: %s", exc)

    def _init_office_deliverables(self) -> None:
        """Resolve the optional OfficeCLI render backend; never raises.

        Sets ``self._officecli_path`` to the PINNED bootstrap-provisioned binary
        (``~/.genesis/deps/officecli/officecli-linux-<arch>``) only if it is
        present, executable, AND its SHA256 matches the committed pin — else None.

        It re-verifies the checksum (not just the executable bit) so a corrupted,
        partially-written, or replaced binary is never used to render a user
        deliverable — the capability degrades to pandoc/CSV instead. It also does
        NOT fall back to a ``PATH``-resolved ``officecli``: that binary is unpinned
        AND would not match the exact path the deliverable-builder skill invokes
        (``$OCLI`` = the pinned path). None → capability ``degraded``. MUST NOT
        raise, or _run_init_step records ``failed`` instead of ``degraded``.
        """
        import hashlib
        import os
        import platform

        self._officecli_path = None
        try:
            arch = "arm64" if platform.machine() in ("aarch64", "arm64") else "x64"
            pinned = Path.home() / ".genesis" / "deps" / "officecli" / f"officecli-linux-{arch}"
            expected = _OFFICECLI_SHA256.get(arch)
            if expected and pinned.is_file() and os.access(pinned, os.X_OK):
                h = hashlib.sha256()
                with open(pinned, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
                if h.hexdigest() == expected:
                    self._officecli_path = str(pinned)
                else:
                    logger.warning(
                        "OfficeCLI binary at %s failed checksum verification — "
                        "treating as absent (deliverable-builder uses pandoc/CSV)",
                        pinned,
                    )
        except Exception as exc:  # noqa: BLE001 - probe is best-effort, never fatal
            # Path.home() can raise RuntimeError (unresolvable HOME); any failure
            # must degrade, never propagate (→ _run_init_step would mark "failed").
            logger.info("OfficeCLI probe failed (treating as absent): %s", exc)
            self._officecli_path = None

    async def _init_browser_automation(self) -> None:
        """Resolve whether a Camoufox engine can launch; never raises.

        Sets ``self._browser_engine_path`` to the engine the browser tools would
        launch, else None (capability ``degraded``, reason logged). Asks
        ``genesis.browser.engine`` in a subprocess; provisioning is never this
        probe's job. A probe that fails, prints something unreadable or times out
        degrades too: an exception here would record ``failed``.
        """
        self._browser_engine_path = None
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *_BROWSER_PROBE_CMD,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(), _BROWSER_PROBE_TIMEOUT_S)
            lines = out.decode(errors="replace").strip().splitlines()
            if proc.returncode != 0 or not lines:
                logger.info(
                    "Browser engine probe failed (exit %s, treating as absent): %s",
                    proc.returncode,
                    err.decode(errors="replace").strip(),
                )
                return
            from genesis.browser.engine import EngineStatus

            status = EngineStatus.from_json(json.loads(lines[-1]))
            if status.ready and status.path:
                self._browser_engine_path = str(status.path)
            else:
                logger.info("Browser automation degraded: %s", status.detail)
        except TimeoutError:
            logger.warning(
                "Browser engine probe timed out after %ss (treating as absent)",
                _BROWSER_PROBE_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001 - probe is best-effort, never fatal
            logger.info("Browser engine probe failed (treating as absent): %s", exc, exc_info=True)
        finally:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
