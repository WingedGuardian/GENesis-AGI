"""Standalone hosting adapter — Genesis running without a host framework.

Creates its own Flask app, registers dashboard blueprints, serves static
assets, and optionally starts Telegram.  Modeled on the bridge process
(``genesis.channels.bridge``) which already bootstraps the full runtime.

Usage:
    python -m genesis serve
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from flask import Flask, send_from_directory

if TYPE_CHECKING:
    from genesis.runtime import GenesisRuntime

logger = logging.getLogger("genesis.hosting.standalone")

_WEBUI_DIR = Path(__file__).resolve().parent.parent / "dashboard" / "webui"
_TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "dashboard" / "templates"


def v1_token_warning(broad: str, desk: str) -> str | None:
    """The boot warning for the /v1 bearer tokens, or ``None`` when all is enabled.

    Takes the already-read values (``genesis.env.bearer_token``) so it is a pure
    function a test can drive — the warning used to be untestable, buried in
    blueprint registration (#2110).

    It names EVERY surface that is actually disabled, no more and no fewer. A
    warning that lists some of them is worse than one that lists none: an
    operator who configured the desk endpoint and sees only voice and OpenClaw
    named concludes their own surface is fine and goes looking elsewhere for the
    503. And naming the desk route when ``GENESIS_DESK_TOKEN`` alone enables it
    sends them hunting for a fault that does not exist. Anything added to these
    tokens' consumers belongs here and in ``secrets.env.example``.
    """
    if broad and desk and broad == desk:
        # The scope is a property of the VALUE, not the variable name: with the
        # same value in both, a client holding the "desk" token holds the broad
        # one, and every /v1 route accepts it.
        return (
            "GENESIS_DESK_TOKEN has the same value as GENESIS_MCP_HTTP_TOKEN, so it "
            "is not scoped: it opens every /v1 route. Give it its own value."
        )
    if broad:
        return None
    if desk:
        return (
            "GENESIS_MCP_HTTP_TOKEN not configured — all /v1/voice/* routes and "
            "/v1/chat/completions (OpenClaw) answer 503 (fail-closed). The desk "
            "route is enabled by GENESIS_DESK_TOKEN."
        )
    return (
        "GENESIS_MCP_HTTP_TOKEN not configured — all /v1/voice/* routes, "
        "/v1/chat/completions (OpenClaw) AND /v1/desk/chat/completions (desk "
        "brain) answer 503 (fail-closed; set the token in secrets.env to enable "
        "them; GENESIS_DESK_TOKEN alone enables only the desk route)"
    )


class StandaloneAdapter:
    """Genesis running itself — no host framework needed.

    Bootstrap order:
    1. ``GenesisRuntime.bootstrap(mode="full")``
    2. Create Flask app with vendored static assets
    3. Register dashboard, health, and outreach blueprints
    4. Start Flask in daemon thread, asyncio in main thread
    5. Optionally start Telegram adapter
    """

    name = "Standalone"

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 5000,
        no_telegram: bool = False,
    ) -> None:
        self._host = host
        self._port = port
        self._no_telegram = no_telegram
        self._app: Flask | None = None
        self._runtime: GenesisRuntime | None = None
        self._shutdown_event = asyncio.Event()
        self._telegram_adapter = None
        self._loop: asyncio.AbstractEventLoop | None = None

    async def bootstrap(self) -> None:
        """Initialize GenesisRuntime and create the Flask app."""
        from genesis.runtime import GenesisRuntime

        self._runtime = GenesisRuntime.instance()
        await self._runtime.bootstrap(mode="full")

        if not self._runtime.is_bootstrapped:
            logger.error("GenesisRuntime bootstrap failed")
            return

        self._app = self._create_flask_app()
        self._register_blueprints()
        try:
            from genesis.peers.readiness import evaluate

            self._runtime._agent_api_readiness = lambda: evaluate(self._app)
            readiness = await self._runtime._agent_api_readiness()
            status = readiness["status"]
            self._runtime._bootstrap_manifest["agent_api"] = {
                "healthy": "ok", "disabled": "disabled",
            }.get(status, "degraded")
            if status in {"degraded", "unknown"}:
                logger.warning("Peer API unavailable: %s", readiness["reasons"])
        except Exception:
            self._runtime._bootstrap_manifest["agent_api"] = "degraded"
            logger.warning("Peer API unavailable: check migrated peer registry")
        from genesis.runtime._capabilities import write_capabilities_file

        write_capabilities_file(self._runtime)
        logger.info("Standalone adapter bootstrapped")

    async def serve(self) -> None:
        """Start Flask + optional Telegram.  Blocks until shutdown."""
        if self._app is None:
            logger.error("Cannot serve — bootstrap failed or not called")
            return

        # Capture the running asyncio loop so Flask threads can submit
        # coroutines via asyncio.run_coroutine_threadsafe().
        self._loop = asyncio.get_running_loop()

        # Expose the runtime loop to Flask threads so _async_route (and any
        # code using run_coroutine_threadsafe) can bridge sync→async safely.
        # Must be set unconditionally — OpenClaw init may fail, but every
        # dashboard route still needs the loop reference.
        self._app.config["GENESIS_EVENT_LOOP"] = self._loop

        # Event-loop lag sampler — names the hog behind recall 503s. Dashboard
        # routes bridge sync→async onto THIS loop and enforce their budget
        # thread-side (dashboard/_blueprint.py), so when background cognition
        # (awareness tick, reflection/session-observer dispatch, repo-bundle
        # publish) blocks the loop, the recall coroutine can't progress and the
        # route 503s even though recall itself is fast. This samples scheduling
        # drift so a lag spike is timestamp-correlatable with those log lines.
        # Cheap (wakes 2×/s, one subtraction); threshold + on/off are env levers.
        from genesis.util.tasks import tracked_task

        lag_sampler_task = None
        if os.environ.get("GENESIS_LOOP_LAG_SAMPLER", "1").lower() not in (
            "0",
            "false",
            "off",
        ):
            lag_sampler_task = tracked_task(
                self._loop_lag_sampler(), name="loop-lag-sampler",
            )

        # Off-loop stall-stack sampler: the on-loop lag sampler above can only
        # MEASURE a stall after it clears, so it never captures the synchronous
        # frame that blocked the loop. This daemon thread reads the loop-health
        # heartbeat and, when it goes stale (loop wedged NOW), snapshots the loop
        # thread's stack. The stack shows where the loop WAS when sampled; it is
        # evidence, not a verdict on the cause. Diagnostic-only.
        stall_stop_event = None
        if os.environ.get("GENESIS_LOOP_STALL_SAMPLER", "1").lower() not in (
            "0",
            "false",
            "off",
        ):
            # The sampler is diagnostic-only: any failure to start it (import
            # error, thread-limit RuntimeError from Thread.start under resource
            # pressure) must disable only the sampler, never abort serve() before
            # Flask/Telegram come up.
            try:
                if lag_sampler_task is None:
                    logger.warning(
                        "loop-stall sampler enabled but its heartbeat publisher "
                        "(the loop-lag sampler, GENESIS_LOOP_LAG_SAMPLER) is "
                        "disabled — the stall sampler will no-op until it runs",
                    )
                from genesis.util.loop_stall import (
                    _MIN_STALL_MS,
                    run_loop_stall_sampler,
                )

                try:
                    stall_ms = float(os.environ.get("GENESIS_LOOP_STALL_MS", "1000"))
                except ValueError:
                    stall_ms = _MIN_STALL_MS
                # float() accepts nan/inf/negatives, and a value below the ~500ms
                # heartbeat cadence flags normal gaps as wedged — surface a
                # misconfig (the sampler's __init__ also clamps as a backstop).
                # `not (x > 0)` catches NaN (NaN>0 is False), 0, and negatives.
                if (
                    not (stall_ms > 0)
                    or stall_ms == float("inf")
                    or stall_ms < _MIN_STALL_MS
                ):
                    logger.warning(
                        "GENESIS_LOOP_STALL_MS=%r invalid or below the %.0fms "
                        "floor (heartbeat cadence); using %.0fms",
                        stall_ms,
                        _MIN_STALL_MS,
                        _MIN_STALL_MS,
                    )
                    stall_ms = _MIN_STALL_MS
                stall_stop_event = threading.Event()
                # serve() runs on the event-loop thread, so this ident IS the loop's.
                loop_thread_id = threading.get_ident()
                threading.Thread(
                    target=run_loop_stall_sampler,
                    kwargs={
                        "loop_thread_id": loop_thread_id,
                        "stop_event": stall_stop_event,
                        "stall_ms": stall_ms,
                    },
                    daemon=True,
                    name="loop-stall-sampler",
                ).start()
            except Exception:
                logger.warning(
                    "loop-stall sampler failed to start; continuing without it",
                    exc_info=True,
                )
                stall_stop_event = None

        # Create shared ConversationLoop for the OpenClaw endpoint.
        # Same pattern as _start_telegram() but without channel-specific
        # wiring (TTS, reply waiter, etc.).
        self._init_openclaw_conversation_loop()

        # Voice conversation handler — lightweight path for HA voice (Phase 1 fallback)
        self._init_voice_handler()

        # Wyoming STT+TTS servers for S2S voice pipeline (Phase 2)
        await self._init_wyoming_servers()

        # Payment card vault service + card-release approval registry (payments/approval.py)
        from genesis.payments.approval import start_payment_services

        self._payment_approvals, self._vault_service = await start_payment_services(self._runtime)

        # Flask in daemon thread
        flask_thread = threading.Thread(
            target=self._run_flask,
            daemon=True,
            name="genesis-flask",
        )
        flask_thread.start()
        logger.info(
            "Dashboard at http://%s:%d/genesis", self._host, self._port,
        )

        # Telegram if configured
        if not self._no_telegram:
            await self._start_telegram()

        # Periodic heartbeat
        start_time = time.monotonic()

        async def _heartbeat():
            while not self._shutdown_event.is_set():
                # Update status_writer so dashboard health panel has fresh data
                if self._runtime and self._runtime.status_writer:
                    self._runtime.status_writer.set_extra_data("standalone", {
                        "flask_running": self._app is not None,
                        "telegram_active": self._telegram_adapter is not None,
                        "uptime_h": round(
                            (time.monotonic() - start_time) / 3600, 2,
                        ),
                    })
                try:
                    await asyncio.wait_for(
                        self._shutdown_event.wait(), timeout=1800,
                    )
                    break
                except TimeoutError:
                    uptime_h = (time.monotonic() - start_time) / 3600
                    logger.info("Standalone heartbeat: uptime=%.1fh", uptime_h)

        heartbeat_task = tracked_task(_heartbeat(), name="standalone-heartbeat")

        # Block until shutdown
        await self._shutdown_event.wait()
        heartbeat_task.cancel()
        if lag_sampler_task is not None:
            lag_sampler_task.cancel()
        if stall_stop_event is not None:
            stall_stop_event.set()  # daemon thread exits its next wait()

    async def _loop_lag_sampler(self) -> None:
        """Sample event-loop scheduling drift; WARN when the loop stalls.

        Sleeps a fixed interval and measures how much longer than the interval
        the wake-up actually took — that excess is time the loop spent unable to
        schedule ready callbacks. Drift alone does NOT say why: a synchronous
        frame, a VM pause, a SIGSTOP and cgroup CPU starvation all delay
        ``asyncio.sleep`` identically. When drift exceeds the threshold we log at
        WARNING so the stall is timestamp-correlatable with awareness-tick /
        dispatch / bundle log lines; establishing the CAUSE is the off-loop stack
        sampler's job (util/loop_stall.py). This docstring previously claimed the
        warning names what starves the recall coroutine behind route 503s — it
        cannot, and that claim misdirected a real investigation.

        The WARN also carries ``executor=`` — the default-executor pending depth
        (PR-2c). Read ``pending`` and ONLY ``pending``: a sustained non-zero value
        means ``to_thread`` work is backing up. ``workers`` is NOT an occupancy
        gauge (see util/loop_diag.py) and says nothing about saturation.

        Debounced per stall EPISODE: one WARNING when drift first crosses the
        threshold, one INFO with the peak drift when it clears. A sustained
        multi-minute stall (the worst case, and exactly when log noise competes
        with other diagnostics) would otherwise emit a line every interval.

        Env levers (no restart of the feature's *logic* required to retune):
        ``GENESIS_LOOP_LAG_WARN_MS`` (default 250) — drift threshold to warn at;
        ``GENESIS_LOOP_LAG_SAMPLER`` (0/false/off) — disables the sampler at
        startup. Best-effort: any error ends the sampler without touching serve.
        """
        from genesis.util import loop_health
        from genesis.util.loop_diag import default_executor_pending

        interval = 0.5
        try:
            threshold_ms = float(os.environ.get("GENESIS_LOOP_LAG_WARN_MS", "250"))
        except ValueError:
            threshold_ms = 250.0
        loop = asyncio.get_running_loop()
        lagging = False
        peak_ms = 0.0
        try:
            while not self._shutdown_event.is_set():
                t0 = loop.time()
                await asyncio.sleep(interval)
                drift_ms = (loop.time() - t0 - interval) * 1000
                executor = default_executor_pending()
                if drift_ms > threshold_ms:
                    peak_ms = max(peak_ms, drift_ms)
                    if not lagging:
                        # Entering a stall episode — warn once, then suppress
                        # per-sample noise until it clears.
                        lagging = True
                        # Report the MEASUREMENT ONLY. This line used to assert
                        # "background work is starving the loop; recall 503s
                        # correlate here" on every episode. Nothing measured that
                        # correlation, and it fires at a 250ms default threshold —
                        # an order of magnitude under the 4.5s recall budget — so
                        # it named a cause it could not have observed. It cost a
                        # real investigation: the claim was taken as evidence, and
                        # recall timeouts turned out to be read-pool checkout
                        # contention, unrelated to loop lag.
                        #
                        # Drift measures only that callbacks could not be
                        # scheduled. It does NOT establish that a synchronous
                        # frame was responsible: a VM pause, SIGSTOP, cgroup CPU
                        # starvation or plain descheduling delay asyncio.sleep()
                        # identically. MEASURED — of 40 wedge dumps on one host, 5
                        # caught the loop idle in `selectors.select`, i.e. not
                        # blocked at all. Establishing a blocking frame is the
                        # off-loop stack sampler's job (util/loop_stall.py), which
                        # prints the actual stack; this line must not pre-empt it
                        # with a guess, which is the very error above.
                        #
                        # `workers` is len(executor._threads) — threads ever
                        # CREATED, which never shrinks. It is NOT an occupancy
                        # gauge, and once the pool has touched its cap it reads
                        # cap-forever, identically at rest and under load.
                        # `pending` is the only saturation signal, so label it
                        # rather than dumping a dict a reader will misread.
                        pending = (executor or {}).get("pending")
                        logger.warning(
                            "event-loop lag %.0fms (interval %.0fms) — the loop "
                            "could not schedule callbacks (cause NOT established "
                            "here; see the loop-stall stack dump); executor "
                            "queue-depth(pending)=%s of max_workers=%s "
                            "[pending>0 means to_thread work is backing up; "
                            "workers= is threads-ever-created, not busy count] "
                            "%s (further lag suppressed until it clears)",
                            drift_ms,
                            interval * 1000,
                            "unknown" if pending is None else pending,
                            (executor or {}).get("max_workers", "unknown"),
                            executor,
                        )
                elif lagging:
                    # Episode cleared — report the peak so the stall's severity is
                    # in the journal without the per-sample flood.
                    logger.info(
                        "event-loop lag cleared (peak %.0fms, drift back under %.0fms)",
                        peak_ms,
                        threshold_ms,
                    )
                    lagging = False
                    peak_ms = 0.0
                # Publish the reading OFF-loop every iteration so a sync Flask
                # worker (and the watchdog via the HTTP probe) can read loop
                # health during starvation — exactly when every @_async_route
                # endpoint hangs on this same loop. If starvation is severe
                # enough that asyncio.sleep stops returning, publishes cease and
                # the sample's age grows: that growing age is the WEDGED signal.
                loop_health.publish(
                    loop_health.LoopHealthSample(
                        drift_ms=drift_ms,
                        peak_ms=peak_ms,
                        lagging=lagging,
                        threshold_ms=threshold_ms,
                        executor=executor,
                        sampled_monotonic=time.monotonic(),
                    )
                )
        except asyncio.CancelledError:
            pass

    async def _voice_last_breath(self) -> None:
        """Best-effort spoken shutdown notice via the held VoiceChannelAdapter.

        Uses the adapter's media_player.play_media + tts.speak path (which
        actually plays on the device); assist_satellite.announce silently
        no-ops when the satellite entity is 'unavailable'. No-op when no
        voice adapter is configured. 4s drain lets playback finish.
        """
        voice_adapter = self._app.config.get("VOICE_ADAPTER") if self._app else None
        if voice_adapter is None:
            return
        try:
            await voice_adapter.send_message("", "Genesis going offline.")
            await asyncio.sleep(4)
        except Exception:
            logger.debug("Shutdown chime failed", exc_info=True)

    async def shutdown(self) -> None:
        """Graceful shutdown.

        Speaks a brief shutdown notice via HA TTS (the held voice adapter)
        before stopping services. If HA is unreachable, the call may block
        up to ~15s (httpx timeout) before shutdown continues — within
        systemd's default TimeoutStopSec=90s.
        """
        logger.info("Shutdown requested")
        self._shutdown_event.set()

        from genesis.payments.vault_service import stop_vault_service

        await stop_vault_service(getattr(self, "_vault_service", None))  # drop the key first
        await self._voice_last_breath()

        if self._runtime and self._runtime.awareness_loop is not None:
            self._runtime.awareness_loop.request_stop()

        # Stop Wyoming servers
        await self._shutdown_wyoming_servers()

        # Stop background senders (outreach recovery worker) BEFORE closing the
        # Telegram client below, so no late retry fires through a torn-down
        # client and exhausts into a permanent discard — the failure that
        # silently dropped two Sentinel approval requests on 2026-07-15.
        if self._runtime is not None:
            await self._runtime.stop_outbound_senders()

        if self._telegram_adapter is not None:
            try:
                await self._telegram_adapter.stop()
            except Exception:
                logger.warning("Telegram adapter stop failed", exc_info=True)

        if self._runtime:
            await self._runtime.shutdown()

        logger.info("Standalone adapter stopped")

    def get_flask_app(self) -> Flask | None:
        """Return the Flask app for external use."""
        return self._app

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _init_openclaw_conversation_loop(self) -> None:
        """Create a ConversationLoop for the OpenClaw completions endpoint.

        Stored in Flask app config so the completions blueprint can access
        it from request context.
        """
        if self._app is None or self._runtime is None:
            return

        rt = self._runtime
        if rt.cc_invoker is None or rt.db is None:
            logger.warning("CC invoker or DB unavailable — OpenClaw ConversationLoop skipped")
            return

        try:
            from genesis.cc.conversation import ConversationLoop
            from genesis.cc.system_prompt import SystemPromptAssembler

            assembler = SystemPromptAssembler()

            failure_detector = None
            try:
                from genesis.learning.failure_detector import FailureDetector

                failure_detector = FailureDetector()
            except Exception:
                logger.warning("Failed to init failure detector for OpenClaw", exc_info=True)

            # OpenClaw callers set model/effort per-request via the completions API.
            # Channel-level defaults (channels.yaml) are intentionally not applied here.
            conversation_loop = ConversationLoop(
                db=rt.db,
                invoker=rt.cc_invoker,
                assembler=assembler,
                triage_pipeline=rt.triage_pipeline,
                context_injector=rt.context_injector,
                session_manager=rt.session_manager,
                contingency=rt.contingency_dispatcher,
                failure_detector=failure_detector,
            )

            self._app.config["OPENCLAW_CONVERSATION_LOOP"] = conversation_loop
            logger.info("OpenClaw ConversationLoop initialized")
        except Exception:
            logger.exception("Failed to initialize OpenClaw ConversationLoop")

    def _init_voice_handler(self) -> None:
        """Create VoiceConversationHandler for the voice API endpoint.

        Stored in Flask app config so the voice_api blueprint can access
        it from request context.  Does NOT register with outreach pipeline
        (Finding 5 from architecture review — avoids 3am TTS side effects).
        """
        if self._app is None or self._runtime is None:
            return

        rt = self._runtime
        if rt.hybrid_retriever is None or rt.router is None:
            logger.warning("Memory retriever or router unavailable — voice handler skipped")
            return

        try:
            from genesis.channels.voice.adapter import VoiceChannelAdapter
            from genesis.channels.voice.handler import VoiceConversationHandler
            from genesis.channels.voice.sessions import VoiceSessionManager

            session_manager = VoiceSessionManager()
            handler = VoiceConversationHandler(
                retriever=rt.hybrid_retriever,
                router=rt.router,
                session_manager=session_manager,
            )

            self._app.config["VOICE_HANDLER"] = handler
            logger.info("Voice conversation handler initialized")

            # Outbound voice adapter — Genesis speaking through HA speakers
            ha_url = os.environ.get("HA_URL", "")
            ha_token = os.environ.get("HA_LONG_LIVED_TOKEN", "")
            if ha_url and ha_token:
                voice_adapter = VoiceChannelAdapter(
                    ha_url=ha_url, ha_token=ha_token,
                )
                self._app.config["VOICE_ADAPTER"] = voice_adapter
                logger.info("Voice adapter initialized (outbound TTS via HA)")
            else:
                logger.info("Voice adapter skipped — HA_URL or HA_LONG_LIVED_TOKEN not set")
        except Exception:
            logger.exception("Failed to initialize voice handler")

    async def _init_wyoming_servers(self) -> None:
        """Start Wyoming STT+TTS servers for the S2S voice pipeline.

        The STT server receives raw audio from HA's Assist pipeline and
        routes it to the S2S model (GPT-Realtime) or falls back to Groq
        Whisper.  The TTS server sends response audio back to HA.

        Both run as asyncio tasks on the main event loop.
        """
        from genesis.channels.voice import config as voice_config

        if not voice_config.s2s_enabled():
            logger.info(
                "S2S voice disabled — no API key for provider '%s'. "
                "Wyoming servers not started.",
                voice_config.s2s_provider(),
            )
            return

        try:
            from genesis.channels.voice.genesis_bridge import GenesisBridge
            from genesis.channels.voice.s2s_session import S2SSessionManager
            from genesis.channels.voice.transcript_writer import get_shared_writer
            from genesis.channels.voice.wyoming_stt import WyomingSTTServer
            from genesis.channels.voice.wyoming_tts import WyomingTTSServer

            # Genesis bridge for tool calls — delegates ask_genesis to
            # the existing VoiceConversationHandler (no DRY violation)
            voice_handler = self._app.config.get("VOICE_HANDLER") if self._app else None
            approval_gate = (
                self._runtime.autonomous_cli_approval_gate
                if self._runtime else None
            )
            bridge = GenesisBridge(
                voice_handler=voice_handler,
                approval_gate=approval_gate,
                runtime=self._runtime,
            )

            # S2S session manager — conversations land as per-turn transcript
            # files that the extraction job mines (W0.5 parity), not as
            # one-blob memories at close.
            transcript_writer = (
                await get_shared_writer(self._runtime.db)
                if self._runtime and self._runtime.db is not None
                else None
            )
            s2s_manager = S2SSessionManager(
                bridge=bridge,
                transcript_writer=transcript_writer,
            )
            await s2s_manager.start_reaper()
            logger.info(
                "S2S session manager created (provider=%s, model=%s)",
                voice_config.s2s_provider(),
                voice_config.s2s_model(),
            )

            # Wyoming TTS server (must start before STT since STT references it)
            self._wyoming_tts = WyomingTTSServer()
            await self._wyoming_tts.start()

            # Wyoming STT server
            self._wyoming_stt = WyomingSTTServer(
                s2s_manager=s2s_manager,
                tts_server=self._wyoming_tts,
            )
            await self._wyoming_stt.start()

            self._s2s_manager = s2s_manager
            if self._app:
                self._app.config["GENESIS_BRIDGE"] = bridge

            # Pre-warm: open WebSocket to GPT-Realtime so the first wake
            # word doesn't pay the 1.75s connection + config cost.
            try:
                session = await s2s_manager.get_or_create("ha-voice-default")
                await s2s_manager.connect(session)
                logger.info("S2S session pre-warmed for ha-voice-default")
            except Exception:
                logger.warning("S2S pre-warm failed (will connect on first request)")

        except Exception:
            logger.exception("Failed to initialize Wyoming voice servers")

    async def _shutdown_wyoming_servers(self) -> None:
        """Stop Wyoming servers and close S2S sessions."""
        if hasattr(self, "_s2s_manager") and self._s2s_manager:
            await self._s2s_manager.close_all()
        if hasattr(self, "_wyoming_stt"):
            await self._wyoming_stt.stop()
        if hasattr(self, "_wyoming_tts"):
            await self._wyoming_tts.stop()

    def _create_flask_app(self) -> Flask:
        """Create Flask app with vendored static assets."""
        webui_dir = _WEBUI_DIR if _WEBUI_DIR.exists() else None

        if webui_dir is None:
            logger.warning(
                "Vendored webui not found at %s — static assets won't load. "
                "Run scripts/vendor_assets.sh to fix.",
                _WEBUI_DIR,
            )

        app = Flask(
            "genesis",
            static_folder=str(webui_dir) if webui_dir else None,
            static_url_path="/",
        )

        # ── Auth: secret key + session config ─────────────────────
        from datetime import timedelta

        from genesis.dashboard.auth import get_or_create_secret_key

        app.secret_key = get_or_create_secret_key()
        app.config["SESSION_COOKIE_HTTPONLY"] = True
        app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
        app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
        app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024  # 500 MB (knowledge uploads)

        # Internal API token + /api mutation gate. Mint the token once at boot
        # (mode 0600) so trusted loopback/host callers can authenticate to /api
        # mutations when a dashboard password is set. The gate is registered
        # APP-LEVEL (not blueprint-level) so it covers every blueprint uniformly —
        # the dashboard blueprint AND the separate outreach_api blueprint. The
        # Host-header gate (DNS-rebinding defence) is registered first.
        from genesis.dashboard.auth import apply_dashboard_gates

        apply_dashboard_gates(app)

        # Login page (on app, not blueprint — must be reachable before auth)
        @app.route("/genesis/login")
        def genesis_login_page():
            from genesis.dashboard.auth import (
                get_dashboard_password,
                login_page_html,
            )

            if not get_dashboard_password():
                from flask import redirect

                return redirect("/genesis")
            return login_page_html()

        # /genesis/monitor — standalone-only convenience alias.
        # /genesis, /genesis/logs, /genesis/errors are registered by the
        # dashboard blueprint (api.py, routes/events.py) — no duplication.
        @app.route("/genesis/monitor")
        def genesis_monitor_page():
            return send_from_directory(str(_TEMPLATE_DIR), "neural_monitor.html")

        # Root redirect to dashboard
        @app.route("/")
        def root_redirect():
            from flask import redirect

            return redirect("/genesis")

        return app

    def _register_blueprints(self) -> None:
        """Register all Genesis blueprints on the Flask app."""
        app = self._app
        if app is None:
            raise RuntimeError("Flask app not created — call bootstrap() first")

        # Dashboard blueprint (all /api/genesis/* routes, SSE stream, etc.)
        try:
            from genesis.dashboard.api import blueprint as dash_bp

            if "genesis_dashboard" not in app.blueprints:
                app.register_blueprint(dash_bp)
                logger.info("Dashboard blueprint registered")

                try:
                    from genesis.dashboard.heartbeat import DashboardHeartbeat

                    DashboardHeartbeat(interval_seconds=60).start()
                except Exception:
                    logger.exception("Failed to start dashboard heartbeat")
        except Exception:
            logger.exception("Failed to register dashboard blueprint")

        # Outreach liveness heartbeat — a dedicated daemon (NOT gated on dashboard
        # registration) so outreach is monitored independent of Telegram channel
        # registration. It self-gates to pulse only while the outreach scheduler is
        # running (see outreach/heartbeat.py), so it is a no-op until/unless outreach
        # actually runs; the cessation alert is enable-gated on Telegram being
        # configured, so a dashboard-only install stays benign.
        try:
            from genesis.outreach.heartbeat import OutreachHeartbeat

            OutreachHeartbeat(interval_seconds=60).start()
        except Exception:
            logger.exception("Failed to start outreach heartbeat")

        # Terminal WebSocket
        try:
            from genesis.dashboard.routes.terminal import register_terminal_ws

            register_terminal_ws(app)
        except Exception:
            logger.exception("Failed to register terminal WebSocket")

        # Outreach API blueprint
        try:
            from genesis.outreach.api import init_outreach_api, outreach_api
            from genesis.runtime import GenesisRuntime

            rt = GenesisRuntime.instance()
            if rt.db:
                init_outreach_api(db=rt.db)

            if "outreach_api" not in app.blueprints:
                app.register_blueprint(outreach_api)
                logger.info("Outreach API blueprint registered")
        except Exception:
            logger.exception("Failed to register outreach blueprint")

        try:
            from genesis.hosting.openclaw.adapter import OpenClawAdapter

            OpenClawAdapter().register_blueprints(app)
        except Exception:
            logger.exception("OpenClaw adapter registration failed")

        # Voice API blueprint
        try:
            from genesis.dashboard.routes.voice_api import voice_api_bp

            if "voice_api" not in app.blueprints:
                app.register_blueprint(voice_api_bp)
                logger.info("Voice API blueprint registered")
            from genesis.env import bearer_token

            warning = v1_token_warning(
                bearer_token("GENESIS_MCP_HTTP_TOKEN"),
                bearer_token("GENESIS_DESK_TOKEN"),
            )
            if warning:
                logger.warning(warning)
        except Exception:
            logger.exception("Failed to register voice API blueprint")

        # Desk brain API — a desktop assistant's router-backed brain.
        try:
            from genesis.dashboard.routes.desk_api import desk_api_bp

            if "desk_api" not in app.blueprints:
                app.register_blueprint(desk_api_bp)
                logger.info("Desk brain API blueprint registered")
        except Exception:
            logger.exception("Failed to register desk brain API blueprint")

        try:
            from genesis.dashboard.routes.agent_api import agent_api_bp

            if "agent_api" not in app.blueprints:
                app.register_blueprint(agent_api_bp)
                logger.info("Peer API blueprint registered; access defaults disabled")
        except Exception:
            logger.exception("Failed to register peer API blueprint")

    def _run_flask(self) -> None:
        """Run Flask in a thread (called from daemon thread)."""
        from genesis.hosting.request_input import PeerRequestHandler

        self._app.run(
            host=self._host,
            port=self._port,
            threaded=True,
            use_reloader=False,
            request_handler=PeerRequestHandler,
        )

    async def _start_telegram(self) -> None:
        """Load and start Telegram adapter if configured.

        Reuses the loading logic from bridge.py, including TopicManager
        wiring for forum topic routing (reflection, outreach, awareness).
        """
        try:
            from genesis.channels.bridge import _load_bridge_config
            from genesis.channels.config import load_channel_defaults

            # Belt for the bridge-side yield guard: a legacy bridge that
            # predates the guard (or was started in the probe→bootstrap race
            # window) would silently fight this adapter for getUpdates.
            # The server is the owner — start anyway, but loudly.
            try:
                from genesis.util.process_lock import ProcessLock

                if ProcessLock.is_locked("bridge"):
                    logger.critical(
                        "genesis-bridge is running alongside the server — "
                        "dual getUpdates pollers will conflict (dropped "
                        "updates, broken approval buttons). Stop it: "
                        "systemctl --user stop genesis-bridge"
                    )
            except Exception:
                logger.debug("Bridge-lock probe failed", exc_info=True)

            config = _load_bridge_config()
            if config is None:
                logger.info("No Telegram token — running dashboard-only")
                return

            from genesis.cc.conversation import ConversationLoop
            from genesis.cc.system_prompt import SystemPromptAssembler

            assembler = SystemPromptAssembler()

            failure_detector = None
            try:
                from genesis.learning.failure_detector import FailureDetector

                failure_detector = FailureDetector()
            except Exception:
                logger.warning("Failed to init failure detector", exc_info=True)

            rt = self._runtime
            default_model, default_effort = load_channel_defaults()

            conversation_loop = ConversationLoop(
                db=rt.db,
                invoker=rt.cc_invoker,
                assembler=assembler,
                day_boundary_hour=config["day_boundary_hour"],
                triage_pipeline=rt.triage_pipeline,
                context_injector=rt.context_injector,
                session_manager=rt.session_manager,
                contingency=rt.contingency_dispatcher,
                failure_detector=failure_detector,
                default_model=default_model,
                default_effort=default_effort,
            )

            # TTS
            import os

            tts_config_loader = None
            tts_ordered_providers: list | None = None
            tts_enabled = os.environ.get(
                "TTS_ENABLED", "true",
            ).lower() not in ("false", "0", "no")
            if tts_enabled and rt.provider_registry:
                from genesis.channels.tts_config import TTSConfigLoader
                from genesis.providers.types import ProviderCategory

                tts_config_loader = TTSConfigLoader()
                tts_config = tts_config_loader.load()
                tts_providers = rt.provider_registry.list_by_category(
                    ProviderCategory.TTS,
                )
                # Build ordered list: configured provider first, then remaining available
                configured_name = tts_config.provider
                # Map config short name (e.g. "elevenlabs") to registry name (e.g. "elevenlabs_tts")
                registry_name = configured_name + "_tts" if configured_name else ""
                preferred: list = []
                remaining: list = []
                for p in tts_providers:
                    if p.name == registry_name or p.name == configured_name:
                        preferred.append(p)
                    else:
                        remaining.append(p)
                ordered = preferred + remaining
                if ordered:
                    tts_ordered_providers = ordered
                    logger.info(
                        "TTS provider (config=%s): %s",
                        configured_name or "first-available",
                        ordered[0].name,
                    )

            if tts_config_loader is None and tts_enabled and rt.provider_registry:
                tts_config_loader = TTSConfigLoader()

            # Reply waiter
            from genesis.outreach.reply_waiter import ReplyWaiter

            reply_waiter = ReplyWaiter()
            if rt.outreach_pipeline:
                rt.outreach_pipeline.set_reply_waiter(reply_waiter)

            # Create adapter via shared factory (prevents parameter divergence
            # between bridge.py and standalone.py — see PR #471).
            from genesis.channels.bridge import create_telegram_adapter

            adapter = create_telegram_adapter(
                config=config,
                conversation_loop=conversation_loop,
                runtime=rt,
                tts_ordered_providers=tts_ordered_providers,
                config_loader=tts_config_loader,
                reply_waiter=reply_waiter,
            )
            self._telegram_adapter = adapter

            # Register channel
            recipient = (
                str(next(iter(config["allowed_users"]), ""))
                if config["allowed_users"]
                else ""
            )
            rt.register_channel("telegram", adapter, recipient=recipient)

            from genesis.payments.approval import attach_telegram

            adapter.payment_approvals = getattr(self, "_payment_approvals", None)
            await adapter.start()
            logger.info("Telegram adapter started")
            attach_telegram(adapter.payment_approvals, adapter, config)

            # TopicManager wiring — forum topic routing for reflections,
            # outreach, and awareness.  Ported from channels/bridge.py.
            if config.get("forum_chat_id") and adapter._app:
                from genesis.channels.telegram.topics import TopicManager

                topic_manager = TopicManager(
                    adapter._app.bot,
                    config["forum_chat_id"],
                    db=rt.db,
                    stopping=lambda: adapter._stopping,
                )
                await topic_manager.load_persisted()

                # Pre-create persistent category topics (including Approvals
                # so bare-text approval resolution in that topic works from
                # startup, not just after the first approval is delivered).
                # Mirrors channels/bridge.py:236-241.
                for cat in (
                    "conversation", "morning_report", "alert",
                    "reflection_micro", "reflection_light",
                    "reflection_deep", "reflection_strategic",
                    "surplus", "recon", "approvals",
                    "ego_proposals",
                ):
                    await topic_manager.get_or_create_persistent(cat)

                if rt.cc_reflection_bridge:
                    rt.cc_reflection_bridge.set_topic_manager(topic_manager)
                if rt.outreach_pipeline:
                    rt.outreach_pipeline.set_topic_manager(topic_manager)
                    rt.outreach_pipeline.set_forum_chat_id(config["forum_chat_id"])
                if rt.awareness_loop:
                    rt.awareness_loop.set_topic_manager(topic_manager)
                if rt.surplus_scheduler:
                    rt.surplus_scheduler.set_topic_manager(topic_manager)
                if rt._ego_proposal_workflow is not None:
                    rt._ego_proposal_workflow.set_topic_manager(topic_manager)
                    logger.info("Ego proposal workflow wired with TopicManager")

                logger.info(
                    "Forum topics enabled (chat_id=%s) — %d categories",
                    config["forum_chat_id"],
                    len(topic_manager._persistent_topics),
                )

        except Exception:
            logger.exception("Failed to start Telegram adapter")
