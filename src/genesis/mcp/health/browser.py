"""Browser automation tools for genesis-health MCP.

Provides lightweight, on-demand browser tools with lazy initialization.
A browser launches only when the first navigation/interaction tool needs it and
stays warm while used. Each layer (Camoufox, Chromium, remote CDP, TinyFish) has
its own lifecycle: it is reclaimed after an hour without a tool call on it,
a stale page restarts only its own layer, and everything shuts down when the
MCP server exits.

Primary browser: Camoufox (anti-detection Firefox). Persistent profile at
~/.genesis/camoufox-profile/ so cookies, localStorage, and login sessions
survive across MCP restarts. Chromium is the fallback for compatibility.

Token-efficient: returns accessibility tree snapshots (YAML-like text) instead
of raw DOM or screenshots by default.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import math
import os
import random
import re
import signal
import time
import uuid
import weakref
from datetime import UTC, datetime
from pathlib import Path

from fastmcp import Context

from genesis.browser import chromium, engine, packages, profile_backup
from genesis.browser.types import CAMOUFOX_PROFILE_DIR, BrowserLayer
from genesis.caller_context import caller_context
from genesis.mcp.health import mcp, payment_context
from genesis.payments import card_fill, release_client
from genesis.security.card_redaction import CARD_FILTER, contains_card_text, redact_text
from genesis.security.card_redaction import redacted as _redacted
from genesis.security.card_shapes import contains_card_number
from genesis.util.mcp_logging import configure_mcp_logging

logger = logging.getLogger(__name__)

# Fixed texts: a refusal never echoes the value it refused.
_REFUSE_CARD_VALUE = (
    "Refused: the value looks like a payment card number. Card numbers are never "
    "typed with the general browser tools; hand card entry to the user (see the "
    "browser-automation skill, Safety gates)."
)
_REFUSE_CARD_RUN_JS = (
    "Refused: the script contains what looks like a payment card number. Card "
    "numbers never go through browser_run_js; hand card entry to the user (see the "
    "browser-automation skill, Safety gates)."
)

# Read the environment once, at import; optional logging cannot abort startup.
# The shared selector also gives daily rotation the same fixed absolute path.
_mcp_log_dir = configure_mcp_logging(CARD_FILTER)

# Direct file-write debug log for Turnstile — bypasses logging framework
# entirely to guarantee output is visible. The logging.FileHandler approach
# produced empty files despite correct setup (likely a process/import issue).
_TS_LOG_PATH = _mcp_log_dir / "turnstile_debug.log" if _mcp_log_dir is not None else None


def _ts_log_write(msg: str) -> None:
    """Write a timestamped line directly to the Turnstile debug log."""
    if _TS_LOG_PATH is None:
        return
    try:
        # Deliberate LOCAL import despite the module-level one: it keeps this
        # writer out of reach of patch.object(browser, "datetime"), which the
        # clock-controlled screenshot tests use. Deleting it as "redundant"
        # would let this function consume an injected side_effect entry and
        # write a MagicMock repr into the log — silently, since this block
        # swallows exceptions.
        from datetime import UTC, datetime

        ts = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        with open(_TS_LOG_PATH, "a") as f:
            f.write(f"{ts} {redact_text(msg)}\n")
            f.flush()
    except Exception:
        pass  # debug logging must never crash the tool


class _TsLog:
    """Minimal logger-like interface that writes directly to file."""

    @staticmethod
    def info(msg: str, *args: object) -> None:
        _ts_log_write(msg % args if args else msg)

    debug = info
    warning = info


_ts_log = _TsLog()


# ---------------------------------------------------------------------------
# Card-number redaction of tool output and logs
# ---------------------------------------------------------------------------
# A page can show a card number. Every _impl_browser_* result passes through
# @_redacted, and CARD_FILTER (security/card_redaction.py) sits on the loggers
# below and on the mcp_health.log handler. A logger filter sees only records
# created on that logger, so each emitting logger is named: this module, the
# genesis.browser modules it calls, FastMCP's tool and server loggers
# (server logs tool failures, base logs serialization failures) and the MCP
# SDK's lowlevel/runner/dispatcher loggers. Logger-level,
# because FastMCP's configure_logging replaces the fastmcp handlers.
_REDACTED_LOGGERS = (
    __name__,
    "genesis.browser.engine",
    "genesis.browser.profile",
    "genesis.browser.profile_backup",
    "genesis.browser.provision",
    "genesis.mcp.health.payment_context",
    "genesis.payments.card_fill",
    "genesis.payments.release_client",
    "fastmcp.tools.base",
    "fastmcp.server.server",
    "mcp.server.lowlevel.server",
    "mcp.server.runner",
    "mcp.shared.jsonrpc_dispatcher",
)
for _name in _REDACTED_LOGGERS:
    logging.getLogger(_name).addFilter(CARD_FILTER)

# Prevents concurrent browser init/cleanup races across tool calls.
_browser_lock = asyncio.Lock()

_PROFILE_DIR = CAMOUFOX_PROFILE_DIR
_CHROMIUM_PROFILE_DIR = Path.home() / ".genesis" / "browser-profile"

# Module-level browser state — persists across tool calls within a session.
# Layer numbers match genesis.browser.types.BrowserLayer.
# Layer 2: Chromium fallback
_playwright = None
_context = None
_page = None
# Layer 1: Camoufox (default)
_stealth_cm = None  # Camoufox context manager (for proper __aexit__)
_stealth_browser = None
_stealth_page = None
_active_page = None  # Tracks whichever page was last navigated (standard or stealth)
_last_snapshot_token: dict = {"url_hash": "", "element_count": 0}  # for stale-ref detection

# Layer 3: CDP remote browser (user's real Chrome over Tailscale)
_remote_pw = None  # Separate Playwright instance (independent lifecycle from _playwright)
_remote_browser = None  # CDP Browser connection
_remote_page = None  # Active page on user's remote Chrome
_remote_cdp_url: str | None = None  # e.g. "http://100.x.y.z:9222"
_remote_last_url: str | None = None  # URL at last Genesis action (drift detection)
# CDP target id of the tab Genesis opened in each Chrome, keyed by CDP URL (a
# switch between endpoints must not lose the other's tab). Survives a
# disconnect and cleanup on purpose: the tab is never closed (owner ruling), so
# a reconnect finds it again and reuses it instead of opening another one.
_remote_target_ids: dict[str, str] = {}
# Target ids of the tabs that opened the current Genesis tab when a click
# followed a new tab (_follow_new_page), nearest last, keyed like
# _remote_target_ids and kept as long: a reconnect replaces every page object,
# so this is how it finds its way back to the opener once that tab has closed.
_remote_openers: dict[str, list[str]] = {}
# Opens and closes run under asyncio.shield, kept until they end: asyncio
# holds only a weak reference to a task, so one whose caller was cancelled
# could be garbage-collected midway. async_cleanup drains what still runs.
_remote_inflight: set[asyncio.Future] = set()
# How long a cancelled connect waits for an unidentified tab's close before
# returning; the close itself keeps running (retained) past this bound.
# 10 s, the bound every other local and remote close here already uses.
_UNIDENTIFIED_TAB_CLOSE_BOUND_S = 10.0

# Layer 4: TinyFish cloud browser (on-demand CDP, paid credits)
_tinyfish_pw = None  # Playwright instance for TinyFish session
_tinyfish_browser = None  # CDP Browser connection to TinyFish
_tinyfish_page = None  # Active page
_tinyfish_session_id: str | None = None  # For cleanup via DELETE

# Collaborative mode — when True, browser launches headed on virtual display :99.
# User watches/interacts via noVNC at http://<tailscale-ip>:6080/vnc.html
_collaborate_mode = False

# Idle timeout — each layer is reclaimed after 1 hour with no tool call ON THAT
# LAYER. User-approved value (2026-04-21). Background asyncio task polls every
# 60s. One timestamp per layer: with a single shared one, any call on any layer
# kept every other layer alive, so a browser left behind on a layer switch
# (Camoufox → remote CDP) never idled out, and a paid TinyFish session billed on
# (#2874). Keyed by BrowserLayer; a layer is absent until first used.
_layer_last_used: dict[BrowserLayer, float] = {}
_idle_task: asyncio.Task | None = None
_IDLE_TIMEOUT_S = 3600  # 1 hour

# For _input_stall_diagnostics: when each local layer was launched (monotonic),
# and the last JS dialog each page raised (_on_dialog).
_layer_launched: dict[BrowserLayer, float] = {}
_last_dialog: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_dialog_tasks: set[asyncio.Task] = set()

_SCREENSHOT_DIR = Path.home() / "tmp"
_VNC_DISPLAY = ":99"
#: Pointer readback tolerance. VNC positioning is not exact to the pixel, so a
#: small delta is normal; a large one means the move was not DELIVERED as
#: asked — clamped, dropped, or the pointer grabbed — rather than jitter.
_POINTER_DRIFT_TOLERANCE_PX = 3
#: Pointer readback probe timeout. Generous — xdotool answers in
#: milliseconds against a healthy X server, so exceeding this means the
#: server is wedged, not that the probe was slow.
_POINTER_PROBE_TIMEOUT_S = 5
_VNC_PASSWORD = os.environ.get("GENESIS_VNC_PASSWORD", "genesis")
# vncdotool server format: display-number notation (display 99 = port 5999).
# "localhost::5999" causes Connection Lost due to IPv6 resolution.
_VNC_SERVER = "127.0.0.1:99"

# VNC infrastructure state — verified once per session
_vnc_verified = False

# Cloudflare challenge detection constants (FlareSolverr-proven)
_CHALLENGE_TITLES = ["just a moment", "ddos-guard"]
# Interstitial (blocking full-page challenge) markers. A Cloudflare interstitial
# INTERCEPTS the request and replaces the page; these appear only on the challenge
# chrome, never on an embedded widget. The strongest signal is the cf-mitigated
# response header (checked in _detect_interstitial).
# NOTE: .ray_id excluded — appears on non-challenge CF error pages (403/502/520).
_INTERSTITIAL_SELECTORS = [
    "#cf-challenge-running",
    "#challenge-spinner",
    "#cf-please-wait",
]
# Embedded Turnstile widget markers. These appear on ordinary, already-loaded
# pages (login/signup forms) that merely EMBED a widget — NOT a blocking
# challenge. Detected separately (short-grace path), never escalated to VNC/alert.
_WIDGET_SELECTORS = [
    'iframe[src*="challenges.cloudflare.com"]',
    'input[name="cf-turnstile-response"]',
    "#turnstile-wrapper",
    ".cf-turnstile",
]


def _is_page_alive(page) -> bool:
    """Check if a Playwright page reference is still usable.

    Synchronous fast-path check.  Catches the most common failure modes
    (closed pages, disposed objects).  Some stale-page scenarios where the
    browser process died but the page object has cached state may slip
    through — those are caught by try/except in the tool implementations.
    """
    try:
        if page.is_closed():
            return False
        _ = page.url  # raises on disposed objects
        return True
    except Exception:
        return False


def _layer_page(layer: BrowserLayer):
    """The page a layer currently drives (None when the layer is closed)."""
    return {
        BrowserLayer.CAMOUFOX: _stealth_page,
        BrowserLayer.CHROMIUM: _page,
        BrowserLayer.REMOTE_CDP: _remote_page,
        BrowserLayer.TINYFISH: _tinyfish_page,
    }[layer]


def _layer_of(page) -> BrowserLayer | None:
    """Which layer drives ``page`` (by identity), or None."""
    if page is None:
        return None
    for layer in BrowserLayer:
        if _layer_page(layer) is page:
            return layer
    return None


def _layer_open(layer: BrowserLayer) -> bool:
    """True while a layer holds anything its cleanup must release.

    Wider than "has a live page" on purpose: a dropped CDP connection leaves its
    Playwright driver, and a dropped TinyFish connection leaves a session that
    still bills until it is DELETEd.
    """
    if layer is BrowserLayer.CAMOUFOX:
        return _stealth_cm is not None
    if layer is BrowserLayer.CHROMIUM:
        return _context is not None or _playwright is not None
    if layer is BrowserLayer.REMOTE_CDP:
        return _remote_browser is not None or _remote_pw is not None
    return (
        _tinyfish_browser is not None
        or _tinyfish_pw is not None
        or _tinyfish_session_id is not None
    )


def _forget_layer(layer: BrowserLayer, page) -> None:
    """Bookkeeping shared by every layer's cleanup: drop its idle clock, and
    stop the tools pointing at its page."""
    global _active_page
    _layer_last_used.pop(layer, None)
    _layer_launched.pop(layer, None)
    for tab in [t for t, entry in _opened_by.items() if entry[3] is layer]:
        _opened_by.pop(tab, None)
    if page is not None and _active_page is page:
        _active_page = None


# Closes of detached local layers still running (see _run_close), and the
# window-closed reaps (_on_local_context_closed). Held here because the event
# loop keeps only a weak reference to a task; async_cleanup waits for them, so
# the MCP exit cannot end the process mid-close.
_pending_closes: set[asyncio.Task] = set()


async def _run_close(coro) -> None:
    """Run a close that nothing else can find again, to completion.

    Its caller has already detached the layer's globals (or never assigned
    them), so if the caller is cancelled (the MCP exit cancelling an idle
    reclaim, a tool timeout) no later cleanup could reach the resource. The
    close therefore runs as one task, held in _pending_closes (the event loop
    keeps only a weak reference to a task), which the caller awaits shielded;
    a cancelled caller leaves it running and async_cleanup awaits it.
    """
    task = asyncio.ensure_future(coro)
    _pending_closes.add(task)
    task.add_done_callback(_pending_closes.discard)
    await asyncio.shield(task)


async def _close_step(aw, what: str) -> None:
    """Await one close step with the user-approved 10 s cap; log, never raise."""
    try:
        await asyncio.wait_for(aw, timeout=10.0)
    except TimeoutError:
        logger.warning("%s timed out (10s) — it may be orphaned", what)
    except Exception:
        logger.debug("%s failed", what, exc_info=True)


async def _close_camoufox(cm) -> None:
    await _close_step(cm.__aexit__(None, None, None), "Camoufox cleanup")


async def _close_chromium(ctx, pw) -> None:
    # One task for both steps: the driver is stopped even when the caller is
    # cancelled during the context close.
    if ctx is not None:
        await _close_step(ctx.close(), "Browser context close")
    if pw is not None:
        await _close_step(pw.stop(), "Playwright stop")


async def _cleanup_camoufox() -> None:
    """Close Camoufox (layer 1) and its Playwright driver. Touches no other layer.

    The globals are detached BEFORE the close, so the context's own "close"
    event (see _on_local_context_closed) finds nothing to do.
    """
    global _stealth_cm, _stealth_browser, _stealth_page

    cm, page = _stealth_cm, _stealth_page
    _stealth_cm = None
    _stealth_browser = None
    _stealth_page = None
    _forget_layer(BrowserLayer.CAMOUFOX, page)
    if cm is not None:
        await _run_close(_close_camoufox(cm))
    await _cancel_open_relay_asks()


async def _cleanup_chromium() -> None:
    """Close the Chromium fallback (layer 2) and stop its driver. Touches no
    other layer. Globals detached first, as in _cleanup_camoufox."""
    global _playwright, _context, _page

    pw, ctx, page = _playwright, _context, _page
    _playwright = None
    _context = None
    _page = None
    _forget_layer(BrowserLayer.CHROMIUM, page)
    if ctx is not None or pw is not None:
        await _run_close(_close_chromium(ctx, pw))
    await _cancel_open_relay_asks()


_LAYER_CLEANUP = {
    BrowserLayer.CAMOUFOX: lambda: _cleanup_camoufox(),
    BrowserLayer.CHROMIUM: lambda: _cleanup_chromium(),
    BrowserLayer.REMOTE_CDP: lambda: _cleanup_remote_cdp(),
    BrowserLayer.TINYFISH: lambda: _cleanup_tinyfish(),
}


def _on_local_context_closed(layer: BrowserLayer, ctx) -> None:
    """A local browser's context closed on its own (its window was closed, or
    the browser exited). Run that layer's cleanup, which stops the Playwright
    driver: without this the driver stayed alive until the next cleanup.

    A close event from a context this module no longer holds (an old launch,
    or our own cleanup, which detaches first) is ignored.
    """
    current = _stealth_browser if layer is BrowserLayer.CAMOUFOX else _context
    if current is None or current is not ctx:
        return
    logger.warning("%s window closed — stopping its driver", layer.value)

    async def _reap():
        if layer is BrowserLayer.CAMOUFOX:  # its payment context closed with it
            await payment_context.abort("browser_closed")  # outside the lock: it can wait
        async with _browser_lock:
            now = _stealth_browser if layer is BrowserLayer.CAMOUFOX else _context
            if now is ctx:
                await _LAYER_CLEANUP[layer]()

    from genesis.util.tasks import tracked_task

    task = tracked_task(_reap(), name=f"browser-{layer.value}-closed")
    _pending_closes.add(task)  # retained, and drained by async_cleanup
    task.add_done_callback(_pending_closes.discard)


async def async_cleanup():
    """Shut down EVERY browser layer. Called from the MCP lifespan end.

    Idle reclaim and stale-page recovery use the per-layer cleanups instead
    (_cleanup_camoufox, _cleanup_chromium, _cleanup_remote_cdp,
    _cleanup_tinyfish), so they never disconnect remote CDP or end a paid
    TinyFish session that is still in use.

    Safe to call when the browser is already dead — all steps are
    individually guarded so a crashed Camoufox won't hang cleanup.
    Each cleanup step has a 10s timeout (user-approved) to prevent hanging
    if the Playwright Node.js driver or browser process is stuck. Orphaned
    processes that survive timeout are only observed by the process reaper
    (hourly at :15), which reports them and does not kill them.
    """
    global _active_page, _idle_task

    _active_page = None
    # First: a release not yet claimed is cancelled, the payment context closed.
    await payment_context.abort("mcp_exit")

    # Cancel the idle watcher first, so it cannot reclaim a layer concurrently.
    if _idle_task is not None:
        _idle_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await _idle_task
        _idle_task = None

    # Remote CDP: disconnect (does NOT close user's Chrome), then let shielded
    # closes that outlived their caller finish, within the same 10s bound.
    await _cleanup_remote_cdp()
    if _remote_inflight:
        await asyncio.wait(set(_remote_inflight), timeout=10.0)

    # TinyFish: terminate cloud session (stops credit burn)
    await _cleanup_tinyfish()
    await _cleanup_chromium()
    await _cleanup_camoufox()
    # Closes a cancelled reclaim or launch left running: each step is capped
    # at 10 s, so this wait is bounded.
    # asyncio.wait, not gather: a cancelled gather cancels what it waits for.
    if _pending_closes:
        await asyncio.wait(set(_pending_closes))
    _layer_last_used.clear()
    _opened_by.clear()


async def _ensure_browser():
    """Lazily initialize Camoufox (primary browser) with persistent profile.

    Returns the active page. Raises engine.CamoufoxNotReady when there is no
    launchable engine, and packages.BrowserPackagesChanged when the browser
    packages changed under this process.
    In collaborate mode, launches headed on virtual display :99 for VNC sharing.
    Uses anti-detection Firefox by default for all browsing.

    Detects stale pages (e.g. browser killed by a concurrent session) and
    restarts Camoufox alone: remote CDP and TinyFish are left as they are.
    """
    global _stealth_cm, _stealth_browser, _stealth_page

    async with _browser_lock:
        if _stealth_page is not None and _is_page_alive(_stealth_page):
            return _stealth_page
        if payment_context.past_claim():  # a restart would close a claimed card's window
            raise payment_context.PaymentInFlight(card_fill.TEXTS["payment_in_flight"])
        if _layer_open(BrowserLayer.CAMOUFOX):
            logger.warning("Camoufox page is stale — restarting Camoufox")
            await _cleanup_camoufox()

        packages.check_loaded_browser_modules(_layer_dists(BrowserLayer.CAMOUFOX))
        # Launch an explicit engine: without one camoufox resolves it itself, and
        # from 0.5 on that deletes a pre-0.5 engine and downloads the pinned one
        # inside this call. With it, camoufox still may fetch an add-on or its
        # fingerprint model and write its config, but never touches an engine.
        status = engine.resolve_camoufox_engine()
        if not status.ready:
            raise engine.CamoufoxNotReady(status.detail)
        # A different engine upgrades the profile on first open; keep the way back.
        await asyncio.to_thread(profile_backup.backup_camoufox_profile, _PROFILE_DIR, status.path)

        from camoufox.async_api import AsyncCamoufox
        # Again past the import: an upgrade that began after the first check
        # would have mixed old loaded modules with new files.
        packages.check_loaded_browser_modules(_layer_dists(BrowserLayer.CAMOUFOX))

        _PROFILE_DIR.mkdir(parents=True, exist_ok=True)

        # Always headed — Xvfb :99 is always running.
        os.environ["DISPLAY"] = _VNC_DISPLAY

        prefs = {
            # Camoufox disables session history (max_entries=0) for
            # anti-detection.  Re-enable it so back/forward navigation
            # works in collaborate mode.
            "browser.sessionhistory.max_entries": 10,
            "browser.sessionhistory.max_total_viewers": -1,
        }
        # Read once per launch: prefs cannot change under a running browser.
        pinned = card_fill.card_fill_enabled()
        if pinned:
            prefs.update(card_fill.CARD_FILL_PREFS)
        cm = AsyncCamoufox(
            executable_path=str(status.path),
            headless=False,
            persistent_context=True,
            user_data_dir=str(_PROFILE_DIR),
            humanize=2.5,  # Native Camoufox cursor humanization (Bézier curves, max 2.5s)
            window=(1920, 1080),  # Fill VNC display (Xvfb :99 is 1920x1080x24)
            firefox_user_prefs=prefs,
        )
        # Nothing is assigned until __aenter__ succeeds, so a failed launch
        # leaves no half-open layer behind. __aenter__ starts the Playwright
        # driver before launching the browser (camoufox AsyncCamoufox), so a
        # failed launch stops that driver here or it would be orphaned.
        try:
            ctx = await cm.__aenter__()
        except BaseException:
            await _run_close(_close_camoufox(cm))
            raise
        # With persistent_context, browser IS the context
        _stealth_cm, _stealth_browser = cm, ctx
        payment_context.set_prefs_pinned(pinned)
        _layer_launched[BrowserLayer.CAMOUFOX] = time.monotonic()
        ctx.on("close", lambda c: _on_local_context_closed(BrowserLayer.CAMOUFOX, c))
        ctx.on("dialog", _on_dialog)
        _stealth_page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        mode_str = "headed (collaborate)" if _collaborate_mode else "headed"
        logger.info("Camoufox browser launched %s with persistent profile at %s", mode_str, _PROFILE_DIR)
        return _stealth_page


def _patchright_installed() -> bool:
    # Package metadata, not an import: a half-removed patchright whose metadata
    # remains still counts as installed, so its import failure is reported.
    return packages.installed_versions().get("patchright") is not None


_warned_no_patchright = False
# The browser extra carries patchright, pinned beside the playwright it pairs with.
_PATCHRIGHT_STEP = engine.PACKAGE_HINT


class PatchrightBroken(ImportError):
    """patchright is installed but cannot be imported; the message is the repair."""


def _chromium_package() -> str:
    """The package the Chromium fallback runs through: patchright, which hides the
    automation signals plain Playwright leaves, whenever it is installed."""
    global _warned_no_patchright
    if _patchright_installed():
        return "patchright"
    if not _warned_no_patchright:
        _warned_no_patchright = True
        logger.warning(
            "patchright is not installed; the Chromium fallback uses plain Playwright, "
            "which sites can detect. Operator step: %s",
            _PATCHRIGHT_STEP,
        )
    return "playwright"


def _chromium_async_playwright(package: str):
    """``async_playwright`` from ``package``. An installed patchright whose import
    fails is re-raised: switching silently to the detectable Chromium would hide
    the broken install."""
    if package == "patchright":
        try:
            from patchright.async_api import async_playwright
        except ImportError as exc:
            raise PatchrightBroken(
                f"patchright is installed but cannot be imported ({exc}); tell the user; "
                f"operator step: reinstall it ({_PATCHRIGHT_STEP})"
            ) from exc
    else:
        from playwright.async_api import async_playwright
    return async_playwright


async def _ensure_chromium_fallback():
    """Lazily initialize the Chromium fallback browser (patchright when installed).

    Use only when Camoufox fails on a specific site. Persistent profile at
    ~/.genesis/browser-profile/ (separate from Camoufox profile).

    Detects stale pages and restarts Chromium alone (other layers untouched).
    """
    global _playwright, _context, _page

    async with _browser_lock:
        if _page is not None and _is_page_alive(_page):
            return _page
        if _layer_open(BrowserLayer.CHROMIUM):
            logger.warning("Chromium page is stale — restarting Chromium")
            await _cleanup_chromium()

        package = _chromium_package()
        # Selected once: every check below guards the package this launch imports,
        # even if one is installed or removed meanwhile.
        dists = (package,)
        packages.check_loaded_browser_modules(dists)
        async_playwright = _chromium_async_playwright(package)
        # Again past the import: an upgrade that began after the first check
        # would have mixed old loaded modules with new files.
        packages.check_loaded_browser_modules(dists)
        # Always headed — Xvfb :99 is always running. Set before the driver starts:
        # it copies the environment then, and the browser inherits the driver's.
        os.environ["DISPLAY"] = _VNC_DISPLAY
        pw = await async_playwright().start()
        try:
            # An upgrade while the driver started can remove the revision this
            # loaded driver launches: that needs a restart, not provisioning.
            packages.check_loaded_browser_modules(dists)
            # Before the profile copy and the launch: Playwright's own error for a
            # missing browser tells the reader to run `<package> install`, a download
            # no session may start. Judged where the driver itself will launch from.
            missing = chromium.not_ready_at(package, "chromium", pw.chromium.executable_path)
            if missing:
                raise chromium.ChromiumNotReady(missing)

            await asyncio.to_thread(
                profile_backup.backup_chromium_profile, _CHROMIUM_PROFILE_DIR, package
            )
            # And after the copy, which can wait minutes for another session's: an
            # upgrade in that window must not reach the launch.
            packages.check_loaded_browser_modules(dists)
            _CHROMIUM_PROFILE_DIR.mkdir(parents=True, exist_ok=True)

            ctx = await pw.chromium.launch_persistent_context(
                user_data_dir=str(_CHROMIUM_PROFILE_DIR),
                headless=False,
                args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                      "--start-maximized"],
                # patchright's guidance: a fixed viewport is a fingerprint; the
                # page follows the (maximized) window instead.
                no_viewport=True,
            )
        except BaseException:
            # Stop the driver this launch started; left running, the next
            # launch would start another and orphan this one.
            await _run_close(_close_chromium(None, pw))
            raise
        _playwright, _context = pw, ctx
        _layer_launched[BrowserLayer.CHROMIUM] = time.monotonic()
        ctx.on("close", lambda c: _on_local_context_closed(BrowserLayer.CHROMIUM, c))
        ctx.on("dialog", _on_dialog)
        _page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        mode_str = "headed (collaborate)" if _collaborate_mode else "headed"
        logger.info("Chromium fallback launched %s with profile at %s", mode_str, _CHROMIUM_PROFILE_DIR)
        return _page


def _on_remote_disconnected(remote_browser) -> None:
    """Callback when CDP connection drops (Chrome closed, machine asleep).

    Bound to one connection. An event from a browser that is no longer the
    current one (a stale or failed attempt, or one cleanup is closing) is
    ignored, so it cannot clear the connection that replaced it.
    """
    global _remote_browser, _remote_page, _active_page
    if remote_browser is not _remote_browser:
        return
    logger.warning("Remote CDP disconnected (Chrome closed or network lost)")
    _remote_browser = None
    if _active_page is _remote_page:
        _active_page = None
    _remote_page = None
    # Preserve _remote_cdp_url so reconnection works on next call


def _retain(aw) -> asyncio.Future:
    """Run ``aw`` as a task held in _remote_inflight until it ends."""
    task = asyncio.ensure_future(aw)
    _remote_inflight.add(task)
    task.add_done_callback(_forget_close)
    return task


def _forget_close(task: asyncio.Future) -> None:
    _remote_inflight.discard(task)
    if not task.cancelled() and task.exception() is not None:
        # Warning: when the caller was cancelled, nobody else sees this.
        logger.warning("Remote CDP open/close failed", exc_info=task.exception())


async def _shielded(aw):
    """Await ``aw``; cancelling the caller does not cut it short."""
    return await asyncio.shield(_retain(aw))


async def _open_or_close_late(aw, close, late: list | None = None):
    """Await ``aw``, a call that creates something to close later. If the
    caller is cancelled meanwhile, the call still completes (Playwright drops
    the reply, it does not withdraw the request), so ``close`` is applied to
    its result when it arrives instead of leaking it. That close task is
    added to ``late``: a disconnect must wait for it, or the reply never
    arrives and the tab stays open."""
    task = _retain(aw)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        closing = _retain(_close_late(task, close))
        if late is not None:
            late.append(closing)
        raise


async def _close_late(task: asyncio.Future, close) -> None:
    await close(await task)


async def _cleanup_remote_cdp() -> None:
    """Disconnect from remote Chrome. Does NOT close the user's browser.

    Playwright's browser.close() on a CDP connection is a disconnect only —
    it does NOT terminate the remote Chrome process, and it does not close the
    Genesis tab either (it lives in the user's own context). The tab is left
    open on purpose and ``_remote_target_ids`` is kept, so the next connect
    reuses it. Touches no other layer.

    The globals are cleared BEFORE the first await, and only the handles taken
    here are closed (shielded). A cleanup that outlives its caller (a second
    cancel releases the browser lock while it runs) therefore cannot clear or
    stop a connection made after it started.
    """
    global _remote_pw, _remote_browser, _remote_page, _remote_last_url, _active_page

    _forget_layer(BrowserLayer.REMOTE_CDP, _remote_page)
    remote_browser, remote_pw = _remote_browser, _remote_pw
    if _active_page is not None and _active_page is _remote_page:
        _active_page = None
    _remote_browser = _remote_page = _remote_pw = None
    _remote_last_url = None
    await _shielded(_close_remote_handles(remote_browser, remote_pw))
    await _cancel_open_relay_asks()


async def _close_remote_handles(remote_browser, remote_pw, late=()) -> None:
    """Disconnect one CDP connection and stop its driver (either may be None),
    once the late closes in ``late`` have run (the 10s bound used throughout)."""
    if late:
        await asyncio.wait(late, timeout=10.0)
    if remote_browser is not None:
        try:
            await asyncio.wait_for(remote_browser.close(), timeout=10.0)
        except TimeoutError:
            logger.warning("Remote CDP disconnect timed out (10s)")
        except Exception:
            logger.debug("Remote CDP cleanup failed", exc_info=True)

    if remote_pw is not None:
        try:
            await asyncio.wait_for(remote_pw.stop(), timeout=10.0)
        except TimeoutError:
            logger.warning("Remote Playwright stop timed out (10s)")
        except Exception:
            logger.debug("Remote Playwright cleanup failed", exc_info=True)


async def _ensure_remote_cdp(cdp_url: str | None = None):
    """Connect to the user's Chrome via CDP over Tailscale.

    Returns the active remote page. The user must have Chrome running with
    ``--remote-debugging-port=9222``. Connection is via Tailscale IP.

    Does NOT launch Chrome. Works in a tab of its own (see
    _genesis_remote_tab) and never navigates or closes the user's tabs.
    On disconnect, clears state — next call gets a clear error.
    """
    global _remote_pw, _remote_browser, _remote_page, _remote_cdp_url

    async with _browser_lock:
        # Already connected and alive — reuse
        if (
            _remote_page is not None
            and _remote_browser is not None
            and _remote_browser.is_connected()
            and _is_page_alive(_remote_page)
        ):
            return _remote_page
        # Any leftover handle (a disconnect event or _detach_dead_remote clears
        # only some of them) is closed now: the publish below would otherwise
        # overwrite it and leak its driver.
        if _remote_pw is not None or _remote_browser is not None:
            logger.warning("Remote CDP connection stale — cleaning up")
            await _cleanup_remote_cdp()

        # Resolve CDP URL: explicit > env > stored
        url = cdp_url or os.environ.get("GENESIS_CDP_URL") or _remote_cdp_url
        if not url:
            raise ConnectionError(
                "No CDP URL configured. Pass cdp_url parameter or set "
                "GENESIS_CDP_URL in secrets.env.\n\n"
                "User setup: Launch Chrome on your machine with:\n"
                "  chrome.exe --remote-debugging-port=9222 "
                "--user-data-dir=%USERPROFILE%\\chrome-genesis"
            )

        packages.check_loaded_browser_modules(_layer_dists(BrowserLayer.REMOTE_CDP))
        from playwright.async_api import async_playwright
        # Again past the import: an upgrade that began after the first check
        # would have mixed old loaded modules with new files.
        packages.check_loaded_browser_modules(_layer_dists(BrowserLayer.REMOTE_CDP))

        # The attempt is built in locals and published to the globals only once
        # it has a tab, so a failed or cancelled attempt is cleaned up through
        # its own handles and never touches another connection's state.
        pw = await _open_or_close_late(
            async_playwright().start(), lambda p: _close_remote_handles(None, p)
        )
        try:
            remote_browser = await asyncio.wait_for(
                pw.chromium.connect_over_cdp(url), timeout=30.0
            )
        except BaseException as e:
            # Failed or cancelled mid-connect (the tool timeout, a client
            # cancel): stop this driver, or the next call starts another and
            # this one leaks.
            await _shielded(_close_remote_handles(None, pw))
            if not isinstance(e, Exception):
                raise
            if not isinstance(e, TimeoutError):
                raise ConnectionError(
                    f"Cannot connect to Chrome at {url}. Error: {e}\n\n"
                    "Check:\n"
                    "  1. Chrome is running with --remote-debugging-port=9222\n"
                    "  2. Tailscale is connected on both machines\n"
                    "  3. Windows firewall allows port 9222 from Tailscale"
                ) from e
            raise ConnectionError(
                f"CDP connection to {url} timed out after 30s. "
                "The remote machine may be asleep or unreachable.\n\n"
                "Check:\n"
                "  1. The machine is awake and on Tailscale\n"
                "  2. Chrome is running with --remote-debugging-port=9222"
            ) from None

        _remote_cdp_url = url
        late: list = []
        remote_browser.on("disconnected", lambda: _on_remote_disconnected(remote_browser))
        try:
            page = await _genesis_remote_tab(remote_browser, url, late)
        except BaseException as e:
            # Connected but no usable tab (Chrome closed, the context refused a
            # page, or the tool timeout cancelled the call): disconnect and stop
            # this driver now, or the next attempt starts another and the first
            # leaks. _remote_target_ids is kept, so a retry still reuses the
            # Genesis tab if it exists. The cleanup is shielded so a cancellation
            # cannot cut it short.
            await _shielded(_close_remote_handles(remote_browser, pw, late))
            if not isinstance(e, Exception):
                raise  # cancellation / interpreter exit: propagate as is
            raise ConnectionError(
                f"Connected to Chrome at {url} but could not open the Genesis tab: {e}"
            ) from e
        # No await between the tab lookup returning and this publish.
        _remote_pw, _remote_browser, _remote_page = pw, remote_browser, page
        if _remote_openers.get(url):
            # A followed tab, reused: its close is handled as before the
            # reconnect, minus the opener's page object, which is gone.
            page.once("close", lambda _p: _on_followed_tab_closed(BrowserLayer.REMOTE_CDP, url, page))
            if page.is_closed():  # it closed during the lookup, before the handler
                _on_followed_tab_closed(BrowserLayer.REMOTE_CDP, url, page)
        return page


async def _cdp_target_id(page) -> str | None:
    """The CDP target id of a Chromium page, or None if it cannot be read."""
    try:
        session = await page.context.new_cdp_session(page)
        try:
            info = await session.send("Target.getTargetInfo")
        finally:
            with contextlib.suppress(Exception):
                await session.detach()
        return info["targetInfo"]["targetId"]
    except Exception:
        # Warning, not debug: on a reconnect probe a None means this tab cannot
        # be matched, which fails the connect if it was the Genesis tab.
        logger.warning("Could not read the CDP target id of a remote tab", exc_info=True)
        return None


async def _remote_target_exists(remote_browser, target_id: str) -> bool:
    """Whether Chrome still has the target ``target_id`` (one browser-level
    ``Target.getTargets``). Raises ConnectionError when that cannot be told:
    the caller must not open a second Genesis tab on a guess."""
    try:
        session = await remote_browser.new_browser_cdp_session()
        try:
            reply = await session.send("Target.getTargets")
        finally:
            with contextlib.suppress(Exception):
                await session.detach()
        return any(t["targetId"] == target_id for t in reply["targetInfos"])
    except Exception as e:
        raise ConnectionError(
            f"could not check whether the Genesis tab is still open, so no second one was opened: {e}"
        ) from e


async def _genesis_remote_tab(remote_browser, url: str, late: list | None = None):
    """Return Genesis's own tab in the Chrome at ``url``, opening it if needed.

    One Genesis tab per session and endpoint (owner ruling): the user's tabs
    are never navigated. A tab opened earlier is found again by its CDP target
    id (remembered per CDP URL) and reused; if Chrome no longer has it (the user closed it), a new one is
    opened. If whether it still exists cannot be told, or it exists but cannot
    be attached, the connect fails rather than open a duplicate. Genesis never
    closes it: the user may still be reading it. The one exception is a tab just
    opened whose target id cannot be read (or whose lookup is cancelled): it
    could never be found again, so each reconnect would open another, and it
    is still blank. It is closed and the connect fails. A tab whose open is
    cancelled is closed once it arrives (see _open_or_close_late).

    The tab opens in the context that already holds the user's tabs.
    ``browser.new_context()`` is the last resort only, because over CDP its
    pages render in an invisible off-screen window.
    """
    known_id = _remote_target_ids.get(url)
    contexts = list(remote_browser.contexts)
    exists = known_id is not None and await _remote_target_exists(remote_browser, known_id)
    # A Genesis tab a click followed has closed: go back to the nearest tab
    # that opened it which Chrome still has, as the tools do while connected.
    # An id is dropped only once Chrome has said it is gone.
    chain = _remote_openers.get(url, [])
    while known_id is not None and not exists and chain:
        exists = await _remote_target_exists(remote_browser, chain[-1])
        known_id = chain.pop()
        _remote_target_ids[url] = known_id
    if exists:
        for ctx in contexts:
            # Newest first: the Genesis tab was opened after the user's tabs,
            # so this usually finds it without probing every user tab.
            for pg in reversed(ctx.pages):
                if await _cdp_target_id(pg) == known_id:
                    logger.info("CDP remote connected, reusing the Genesis tab: %s", pg.url)
                    return pg
        # Chrome still has the tab, but no page probe matched it (a probe
        # failed, or Playwright does not list it): opening another would
        # leave two Genesis tabs.
        raise ConnectionError(
            "the Genesis tab is still open in Chrome but could not be attached; "
            "retry, or close that tab so a new one is opened"
        )

    def _rank(ctx) -> int:
        # A context showing an ordinary web or browser page first, then one
        # with tabs of any scheme (file://, extension pages), and only then an
        # empty one, which may be an off-screen window. min() keeps the first
        # of equal rank. Defensive: the pinned Playwright files every
        # pre-existing target under its default context, so at connect time
        # there is normally only one.
        if any(pg.url.startswith(("chrome://", "about:", "http://", "https://")) for pg in ctx.pages):
            return 0
        return 1 if ctx.pages else 2

    home = min(contexts, key=_rank, default=None)
    if home is None:
        logger.warning(
            "Remote Chrome exposes no browser context; opening one, whose tab "
            "may not be visible on the user's screen"
        )
        home = await remote_browser.new_context()
    page = await _open_or_close_late(home.new_page(), lambda pg: pg.close(), late)
    target_id = None
    try:
        target_id = await _cdp_target_id(page)
    finally:
        if target_id is None:
            # Shielded so a cancellation cannot cut the close short, and bounded
            # so a wedged CDP connection cannot hold the caller: in a finally
            # under cancellation nothing else interrupts this await, and
            # wait_for in the tool timeout waits for it. The retained close
            # keeps running past the bound (async_cleanup drains it).
            try:
                await asyncio.wait_for(
                    _shielded(page.close()), timeout=_UNIDENTIFIED_TAB_CLOSE_BOUND_S
                )
            except Exception:
                logger.warning("Could not close an unidentified remote tab", exc_info=True)
    if target_id is None:
        raise ConnectionError(
            "opened a tab but could not read its CDP target id, so it could not "
            "be found again; closed it"
        )
    _remote_target_ids[url] = target_id
    _remote_openers.pop(url, None)  # a new tab has no opener
    logger.info("CDP remote connected, opened a Genesis tab (target %s)", target_id)
    return page


async def _cleanup_tinyfish():
    """Clean up TinyFish browser session (terminate to stop credit burn).

    Timeouts match the existing user-approved 10s pattern in async_cleanup().
    Touches no other layer.
    """
    global _tinyfish_pw, _tinyfish_browser, _tinyfish_page, _tinyfish_session_id

    _forget_layer(BrowserLayer.TINYFISH, _tinyfish_page)
    if _tinyfish_browser is not None:
        try:
            await asyncio.wait_for(_tinyfish_browser.close(), timeout=10.0)
        except TimeoutError:
            logger.warning("TinyFish browser close timed out (10s)")
        except Exception:
            logger.debug("TinyFish browser cleanup failed", exc_info=True)
        _tinyfish_browser = None

    if _tinyfish_pw is not None:
        try:
            await asyncio.wait_for(_tinyfish_pw.stop(), timeout=10.0)
        except TimeoutError:
            logger.warning("TinyFish Playwright stop timed out (10s)")
        except Exception:
            logger.debug("TinyFish Playwright cleanup failed", exc_info=True)
        _tinyfish_pw = None

    _tinyfish_page = None

    # Terminate the remote session to stop credit consumption
    if _tinyfish_session_id is not None:
        try:
            from genesis.providers.tinyfish_client import browser_session_delete

            await asyncio.wait_for(
                browser_session_delete(_tinyfish_session_id), timeout=10.0,
            )
            logger.info("TinyFish session %s terminated", _tinyfish_session_id[:12])
        except TimeoutError:
            logger.warning(
                "TinyFish session %s DELETE timed out (10s)",
                _tinyfish_session_id[:12],
            )
        except Exception:
            logger.warning(
                "Failed to terminate TinyFish session %s",
                _tinyfish_session_id[:12],
                exc_info=True,
            )
        _tinyfish_session_id = None
    await _cancel_open_relay_asks()  # after the delete: a cancelled sweep cannot skip it


async def _ensure_tinyfish_browser(url: str | None = None) -> tuple:
    """Create a TinyFish cloud browser session and connect via CDP.

    Returns (page, is_new_session). When is_new_session is True and url was
    provided, the page has already navigated to the URL (skip goto).

    _cleanup_tinyfish() terminates the session and stops credit consumption:
    at idle reclaim, at async_cleanup, and here before a stale session is
    replaced. Switching to another layer does not end it.
    """
    global _tinyfish_pw, _tinyfish_browser, _tinyfish_page, _tinyfish_session_id

    async with _browser_lock:
        # Already connected and alive — reuse
        if (
            _tinyfish_page is not None
            and _tinyfish_browser is not None
            and _tinyfish_browser.is_connected()
            and _is_page_alive(_tinyfish_page)
        ):
            return _tinyfish_page, False
        # A dropped connection keeps its driver AND its session id, which bills
        # until DELETEd: end both before creating a new session over them.
        if _layer_open(BrowserLayer.TINYFISH):
            logger.warning("TinyFish session stale — cleaning up")
            await _cleanup_tinyfish()

        # Before the session: it is billed from the moment it is created.
        packages.check_loaded_browser_modules(_layer_dists(BrowserLayer.TINYFISH))
        from playwright.async_api import async_playwright
        # Again past the import: an upgrade that began after the first check
        # would have mixed old loaded modules with new files.
        packages.check_loaded_browser_modules(_layer_dists(BrowserLayer.TINYFISH))

        from genesis.providers.tinyfish_client import browser_session_create

        # Create remote browser session (takes 10-30s)
        logger.info("Creating TinyFish browser session...")
        session = await browser_session_create(url=url)
        _tinyfish_session_id = session["session_id"]
        cdp_url = session["cdp_url"]
        logger.info(
            "TinyFish session %s created — connecting via CDP",
            _tinyfish_session_id[:12],
        )

        _tinyfish_pw = await async_playwright().start()
        try:
            _tinyfish_browser = await _tinyfish_pw.chromium.connect_over_cdp(cdp_url)
        except Exception as e:
            await _tinyfish_pw.stop()
            _tinyfish_pw = None
            # Terminate the session we just created
            try:
                from genesis.providers.tinyfish_client import browser_session_delete

                await browser_session_delete(_tinyfish_session_id)
            except Exception:
                pass
            _tinyfish_session_id = None
            raise ConnectionError(
                f"TinyFish CDP connection failed: {e}"
            ) from e

        # Handle disconnection: clear state and terminate session
        _tinyfish_browser.on("disconnected", lambda: _on_tinyfish_disconnected())

        # TinyFish docs: sleep 2s after connect for startup nav to settle
        await asyncio.sleep(2)

        # Get the page (TinyFish starts with one context, one tab)
        _tinyfish_page = None
        for ctx in _tinyfish_browser.contexts:
            for pg in ctx.pages:
                _tinyfish_page = pg
                break
            if _tinyfish_page is not None:
                break

        if _tinyfish_page is None:
            contexts = _tinyfish_browser.contexts
            if contexts:
                _tinyfish_page = await contexts[0].new_page()
            else:
                ctx = await _tinyfish_browser.new_context()
                _tinyfish_page = await ctx.new_page()

        if url:
            await _tinyfish_page.wait_for_load_state("domcontentloaded")

        logger.info("TinyFish browser ready — session %s", _tinyfish_session_id[:12])
        return _tinyfish_page, True


def _on_tinyfish_disconnected():
    """Handle TinyFish CDP disconnection — clear state, log warning."""
    global _tinyfish_browser, _tinyfish_page, _tinyfish_session_id, _active_page
    sid = _tinyfish_session_id[:12] if _tinyfish_session_id else "unknown"
    logger.warning("TinyFish CDP disconnected (session %s)", sid)
    if _active_page is not None and _active_page is _tinyfish_page:
        _active_page = None  # the tools report "No page open" instead of a dead page's errors
    _tinyfish_browser = None
    _tinyfish_page = None
    # session_id is intentionally NOT cleared here: _cleanup_tinyfish (the
    # next _ensure_tinyfish_browser, idle reclaim or async_cleanup) still has
    # to DELETE it to stop the billing.


def _touch(layer: BrowserLayer | None = None) -> None:
    """Record activity on ONE layer for idle tracking: ``layer``, or the layer
    of the active page when None. Other layers' clocks keep running."""
    if layer is None:
        layer = _layer_of(_active_page)
    if layer is not None:
        _layer_last_used[layer] = time.monotonic()


async def _reclaim_idle_layers(now: float) -> None:
    """One idle pass: clean up each open layer unused for _IDLE_TIMEOUT_S.

    Each layer is judged on its own clock, so an abandoned Camoufox is reclaimed
    while remote CDP stays in use. An open layer with no clock yet (one launched
    outside _get_page, e.g. by medium.py's direct _ensure_browser, while the
    watcher was already running) starts its clock at this pass. The cleanup runs
    under _browser_lock and re-checks the clock there, so a tool call that
    touched the layer meanwhile keeps it.

    A layer in use is never reclaimed mid-call: every page-acting _impl_* tool
    (all but sessions, clear_domain and collaborate, which touch no page;
    the first two stamp the layer whose live cookie jar they use) stamps
    its layer when it starts, every one of them but browser_fill is capped by
    _with_tool_timeout at 300 s or less, far inside _IDLE_TIMEOUT_S, and
    browser_fill, which has no overall deadline, stamps the filled page's layer
    at every step (_no_stall).
    """
    for layer in BrowserLayer:
        if not _layer_open(layer):
            _layer_last_used.pop(layer, None)
            continue
        last = _layer_last_used.setdefault(layer, now)
        if now - last < _IDLE_TIMEOUT_S:
            continue
        if layer is BrowserLayer.CAMOUFOX and payment_context.in_flight():
            continue  # a payment holds it (the flow also keeps its clock fresh)
        async with _browser_lock:
            last = _layer_last_used.get(layer, now)
            if layer is BrowserLayer.CAMOUFOX and payment_context.in_flight():
                continue
            if _layer_open(layer) and now - last >= _IDLE_TIMEOUT_S:
                logger.info(
                    "Browser layer %s idle for %ds — reclaiming it", layer.value, _IDLE_TIMEOUT_S,
                )
                await _LAYER_CLEANUP[layer]()


async def _idle_watcher_loop():
    """Background task: reclaim each browser layer after 1 hour idle on it.

    Polls every 60s and exits once no layer is open (_get_page restarts it).
    CancelledError is the normal shutdown path (async_cleanup at MCP lifespan
    exit). Per-layer cleanups never cancel this task, so it may hold
    _browser_lock while reclaiming without deadlocking itself.
    """
    try:
        while True:
            await asyncio.sleep(60)
            try:
                await _reclaim_idle_layers(time.monotonic())
            except Exception:
                # One failed reclaim must not end idle tracking of the others.
                logger.warning("Browser idle reclaim failed", exc_info=True)
            if not any(_layer_open(layer) for layer in BrowserLayer):
                return
    except asyncio.CancelledError:
        return


def _start_idle_watcher():
    """Start the idle watcher task if not already running."""
    global _idle_task
    if _idle_task is None or _idle_task.done():
        from genesis.util.tasks import tracked_task

        _idle_task = tracked_task(
            _idle_watcher_loop(), name="browser-idle-watcher",
        )


def _parse_ss_listeners(ss_output):
    """Parse `ss -ltnpH` output into a deduped list of (pid, process_name).

    Each listener row ends with e.g. ``users:(("x11vnc",pid=509730,fd=8))``.
    A process listening on both IPv4 and IPv6 appears on two rows with the
    same pid, so dedup by pid (the names are identical).
    """
    holders = {}
    for name, pid_str in re.findall(r'\(\("([^"]+)",pid=(\d+),', ss_output):
        try:
            holders[int(pid_str)] = name
        except ValueError:
            continue
    return list(holders.items())


def _parse_fuser_pids(fuser_output):
    """Parse `fuser <port>/tcp` stdout (space-separated PIDs) into deduped ints."""
    pids = []
    seen = set()
    for tok in fuser_output.split():
        try:
            pid = int(tok)
        except ValueError:
            continue
        if pid not in seen:
            seen.add(pid)
            pids.append(pid)
    return pids


def _proc_comm(pid):
    """Return /proc/<pid>/comm (process name) or None if unreadable/gone."""
    try:
        with open(f"/proc/{pid}/comm") as fh:
            return fh.read().strip()
    except OSError:
        return None


def _reclaim_vnc_port(port=5999, unit="genesis-vnc"):
    """Safely reclaim a VNC port held by a stale x11vnc process.

    Only SIGKILLs a *foreign* x11vnc process (pid != the unit's MainPID) that
    holds the port while the systemd unit is genuinely down.  Never acts when
    the unit is active/activating (legitimate owner or mid-startup), never
    touches a non-x11vnc process, never blanket-kills the port, and never
    kills pid <= 1.  Prefers `ss` (atomic name+pid, no TOCTOU); falls back to
    `fuser` + /proc/<pid>/comm.  Best-effort: any failure leaves the port as-is.
    Sync (runs in an executor).
    """
    import subprocess as _sp

    # 1. Identify holders (pid + process name when ss is available).
    holders = None
    try:
        r = _sp.run(
            ["ss", "-ltnpH", f"sport = :{port}"],
            capture_output=True, text=True, timeout=3,
        )
        holders = _parse_ss_listeners(r.stdout)
    except FileNotFoundError:
        pass  # ss absent — fall back to fuser
    except Exception:
        logger.debug("ss VNC-port probe failed", exc_info=True)
        return
    if holders is None:
        try:
            r = _sp.run(
                ["fuser", f"{port}/tcp"],
                capture_output=True, text=True, timeout=3,
            )
            holders = [(pid, None) for pid in _parse_fuser_pids(r.stdout)]
        except FileNotFoundError:
            logger.warning(
                "Neither ss nor fuser available — cannot reclaim VNC port %d", port,
            )
            return
        except Exception:
            logger.debug("fuser VNC-port probe failed", exc_info=True)
            return
    if not holders:
        return  # nothing holds the port

    # 2. Never disturb a live or starting unit. Treat the state as UNVERIFIABLE
    #    — and fail SAFE (leave the port as-is) — if the probe raises OR returns
    #    nonzero/empty. The systemd bus being down is the key case: `systemctl`
    #    exits 1 with EMPTY stdout and does NOT raise, so an exception-only guard
    #    would sail past it. A genuinely-down unit returns rc=0 with a real state
    #    ("inactive"), so this never blocks a legitimate reclaim.
    try:
        probe = _sp.run(
            ["systemctl", "--user", "show", "-p", "ActiveState", "--value", unit],
            capture_output=True, text=True, timeout=3,
        )
    except Exception:
        logger.debug("VNC unit ActiveState probe raised — leaving port as-is", exc_info=True)
        return
    state = probe.stdout.strip()
    if probe.returncode != 0 or not state:
        logger.debug(
            "VNC unit ActiveState unverifiable (rc=%s) — leaving port as-is",
            probe.returncode,
        )
        return
    if state in ("active", "activating"):
        return

    # 3. Never kill the unit's own MainPID. Same fail-safe on raise/nonzero/empty.
    #    A down unit returns rc=0 stdout="0" (MainPID 0) — valid, so proceed.
    try:
        probe = _sp.run(
            ["systemctl", "--user", "show", "-p", "MainPID", "--value", unit],
            capture_output=True, text=True, timeout=3,
        )
    except Exception:
        logger.debug("VNC unit MainPID probe raised — leaving port as-is", exc_info=True)
        return
    mp_raw = probe.stdout.strip()
    if probe.returncode != 0 or not mp_raw:
        logger.debug(
            "VNC unit MainPID unverifiable (rc=%s) — leaving port as-is",
            probe.returncode,
        )
        return
    try:
        main_pid = int(mp_raw)
    except ValueError:
        logger.debug("VNC unit MainPID not an int (%r) — leaving port as-is", mp_raw)
        return

    killed = False
    for pid, name in holders:
        # pid > 1 guard: os.kill(1, ...)/(0, ...) would signal init / the whole
        # process group — catastrophic in a container.
        if pid <= 1 or pid == main_pid:
            continue
        proc_name = name if name is not None else _proc_comm(pid)
        if proc_name != "x11vnc":
            continue  # only reclaim from a stale x11vnc — never a bystander
        try:
            os.kill(pid, signal.SIGKILL)
            killed = True
            logger.info("Killed stale x11vnc pid %d holding VNC port %d", pid, port)
        except (ProcessLookupError, PermissionError):
            continue  # already gone or not ours to signal

    if killed:
        time.sleep(1)  # brief grace so systemd can rebind the freed port


async def _ensure_vnc():
    """Verify x11vnc + websockify are running for local browser VNC access.

    Uses systemd services (genesis-vnc, genesis-novnc) as primary mechanism.
    Falls back to raw subprocess if systemctl fails.  Only marks verified
    on confirmed success — retries on next call if setup failed.
    """
    global _vnc_verified
    if _vnc_verified:
        return

    started = False

    def _check_and_start():
        nonlocal started
        import subprocess as _sp

        # Reclaim a stale VNC port safely: only a foreign x11vnc holder when
        # the genesis-vnc unit is genuinely down — never the live unit, an
        # 'activating' (mid-startup) unit, or an unrelated process.
        _reclaim_vnc_port(5999, "genesis-vnc")

        try:
            r = _sp.run(
                ["systemctl", "--user", "is-active", "genesis-vnc"],
                capture_output=True, text=True, timeout=3,
            )
            if r.stdout.strip() == "active":
                started = True
                return
            _sp.run(
                ["systemctl", "--user", "start", "genesis-vnc", "genesis-novnc"],
                capture_output=True, timeout=5,
            )
            # Verify it actually started
            r2 = _sp.run(
                ["systemctl", "--user", "is-active", "genesis-vnc"],
                capture_output=True, text=True, timeout=3,
            )
            if r2.stdout.strip() == "active":
                started = True
                logger.info("Started genesis-vnc + genesis-novnc via systemctl")
        except Exception:
            # Fallback: start x11vnc directly if systemctl unavailable.
            # The fallback keeps password authentication, like the unit: with
            # no usable password file it starts nothing and says why. x11vnc
            # reads the first 8 bytes (what -storepasswd writes); given a
            # directory, a shorter or an unreadable file it still listens, but
            # no password can pass until the file is fixed.
            vnc_passwd = Path.home() / ".genesis" / "vnc_passwd"
            try:
                usable = (
                    vnc_passwd.is_file()
                    and vnc_passwd.stat().st_size >= 8
                    and os.access(vnc_passwd, os.R_OK)
                )
            except OSError:
                usable = False
            if not usable:
                logger.warning(
                    "VNC fallback not started: %s is missing or unusable (a "
                    "readable file of at least 8 bytes), and the fallback keeps "
                    "password authentication. Remove an unusable one and run "
                    "scripts/setup-vnc.sh to create it.",
                    vnc_passwd,
                )
                return
            try:
                import subprocess as _sp2

                _sp2.Popen(
                    ["x11vnc", "-display", _VNC_DISPLAY, "-forever", "-shared",
                     "-rfbport", "5999", "-bg", "-rfbauth", str(vnc_passwd)],
                    stdout=_sp2.DEVNULL, stderr=_sp2.DEVNULL,
                )
                started = True
                logger.info("Started x11vnc directly (systemctl fallback)")
            except FileNotFoundError:
                logger.debug("x11vnc not installed — VNC click unavailable")

    # Run blocking subprocess calls off the event loop
    await asyncio.get_running_loop().run_in_executor(None, _check_and_start)

    if started:
        _vnc_verified = True
    else:
        logger.warning("VNC setup failed — will retry on next browser launch")


async def _get_page(
    stealth: bool = True,
    remote: bool = False,
    cdp_url: str | None = None,
    tinyfish: bool = False,
    tinyfish_url: str | None = None,
):
    """Get the appropriate browser page based on mode.

    Default (stealth=True): Camoufox (anti-detection, primary).
    Plain (stealth=False): Chromium fallback for Camoufox-incompatible sites.
    Remote (remote=True): User's real Chrome via CDP over Tailscale.
    TinyFish (tinyfish=True): Cloud-hosted CDP browser (paid credits).

    Sets _active_page so subsequent interaction tools (click, fill, etc.)
    use whichever browser was last navigated.

    Returns (page, is_new_tinyfish_session) — is_new_tinyfish_session is True
    only when a fresh TinyFish session was just created (URL already loaded).

    Moving to another layer closes nothing (owner ruling): the layer left
    behind, TinyFish included, is reclaimed by its own idle clock.
    """
    global _active_page
    layer = _requested_layer(stealth, remote, tinyfish)
    is_new_tinyfish = False
    try:
        if layer is BrowserLayer.TINYFISH:
            page, is_new_tinyfish = await _ensure_tinyfish_browser(url=tinyfish_url)
        elif layer is BrowserLayer.REMOTE_CDP:
            page = await _ensure_remote_cdp(cdp_url)
        elif layer is BrowserLayer.CAMOUFOX:
            await _ensure_vnc()
            page = await _ensure_browser()
        else:
            await _ensure_vnc()
            page = await _ensure_chromium_fallback()
    finally:
        # Even when the ensure failed: a half-made layer (a TinyFish session
        # created before its page load timed out) still bills, and only the
        # watcher reclaims it.
        _start_idle_watcher()
    if payment_context.is_payment_page(page):  # never: no tool may act on that context
        raise RuntimeError("refused: the payment context is not a tool page")
    _active_page = page
    # Leaving TinyFish does NOT end its session: ending a paid session because
    # of what it costs is automatic cost control, which the design principles
    # rule out (cost is observed, the user decides). Its own idle clock bounds
    # an abandoned session to the idle window, like every other layer.
    _touch(layer)
    return page, is_new_tinyfish


def _layer_dists(layer: BrowserLayer) -> tuple[str, ...]:
    """The browser packages ``layer`` imports: what its launch guard checks and its
    import-error advice weighs. One answer, so the two cannot drift apart."""
    if layer is BrowserLayer.CAMOUFOX:
        return packages.CAMOUFOX_DISTS
    if layer is BrowserLayer.CHROMIUM:
        return (_chromium_package(),)  # the one package the fallback runs
    return packages.PLAYWRIGHT_ONLY


def _requested_layer(stealth: bool, remote: bool, tinyfish: bool) -> BrowserLayer:
    """The layer a browser_navigate call asks for (same precedence as _get_page)."""
    if tinyfish:
        return BrowserLayer.TINYFISH
    if remote:
        return BrowserLayer.REMOTE_CDP
    return BrowserLayer.CAMOUFOX if stealth else BrowserLayer.CHROMIUM


# Prefixes of the text _snapshot_page returns when there is no snapshot. An
# aria snapshot is YAML ("- heading ..."), so it never starts with "(".
_SNAPSHOT_PLACEHOLDERS = ("(snapshot timed out", "(snapshot unavailable)")


# Interactive ARIA roles and tag names that get indexed refs.
_INTERACTIVE_ROLES = frozenset({
    "button", "link", "checkbox", "switch", "menuitem", "radio", "option",
    "textbox", "combobox", "listbox", "grid", "treegrid", "progressbar",
    "scrollbar", "searchbox", "spinbutton", "dialog",
})
_INTERACTIVE_TAGS = frozenset({"button", "a"})


def _is_interactive_element(element: dict) -> bool:
    """Check whether a parsed aria-snapshot element is interactive."""
    role = element.get("role", "")
    tag = element.get("name", "").split()[0] if element.get("name") else ""
    # Check by role
    if role.lower() in _INTERACTIVE_ROLES:
        return True
    # Check by tag name in the name field (e.g. "button Submit" where name starts with "button")
    # or by checking if the element has no role but is a known tag
    # Actually, let's check the element's original structure more carefully
    # The element dict may have different keys depending on Playwright version.
    # A simpler approach: check if role is set and interactive, or if name starts with a known tag.
    name = element.get("name", "")
    if name:
        first_word = name.split()[0].lower().rstrip(".:,") if name.split() else ""
        if first_word in _INTERACTIVE_ROLES or first_word in _INTERACTIVE_TAGS:
            return True
    # Check if role is a known interactive role
    if role and role.lower() in _INTERACTIVE_ROLES:
        return True
    return False


def _add_refs_to_snapshot(snapshot_yaml: str, url_hash: str = "") -> tuple[str, dict]:
    """Add [eN] refs to interactive elements in an aria snapshot YAML.

    Returns (modified_yaml, snapshot_token) where snapshot_token is
    {"url_hash": str, "element_count": int} for staleness checking.
    """
    try:
        elements = yaml.safe_load(snapshot_yaml)
    except Exception:
        # If we can't parse, return original snapshot unchanged
        return snapshot_yaml, {"url_hash": url_hash, "element_count": 0}

    if not isinstance(elements, list):
        return snapshot_yaml, {"url_hash": url_hash, "element_count": 0}

    # Assign refs to interactive elements
    interactive_count = 0
    for elem in elements:
        if not isinstance(elem, dict):
            continue
        if _is_interactive_element(elem):
            interactive_count += 1
            # Prepend [eN] to the name
            original_name = elem.get("name", "")
            if original_name:
                elem["name"] = f"[e{interactive_count}] {original_name}"

    # Combine the provided URL hash with the element count for the token
    token = {"url_hash": url_hash or str(interactive_count), "element_count": interactive_count}

    # Convert back to YAML
    modified_yaml = yaml.dump(elements, default_flow_style=False, sort_keys=False)
    # yaml.dump may add a trailing newline; ensure consistency
    if modified_yaml and not modified_yaml.endswith("\n"):
        modified_yaml += "\n"

    return modified_yaml, token


def _parse_ref_selector(selector: str) -> int | None:
    """Parse a selector for an indexed ref [eN].

    Returns the element index N if selector is '[eN]', or None if not a ref.
    """
    if not selector.startswith("[e]"):
        return None
    try:
        # Extract the number between [e and ]
        n_str = selector[3:].split("]")[0]
        n = int(n_str)
        if n < 1:
            return None
        return n
    except (ValueError, IndexError):
        return None


async def _nth_interactive_element(page, n: int):
    """Get the Nth interactive element from the page (1-indexed).

    Collects elements from common interactive roles and returns the Nth one.
    Elements are collected in ARIA tree order; duplicates across roles are
    kept separate since the Nth ref is positional within the snapshot.
    """
    all_elements: list = []
    interactive_roles = [
        "button", "link", "checkbox", "switch", "menuitem", "radio",
        "textbox", "combobox", "listbox", "grid", "treegrid",
    ]
    for role in interactive_roles:
        try:
            role_elements = await page.get_by_role(role).all()
            all_elements.extend(role_elements)
        except Exception:
            continue
    if n <= len(all_elements):
        return all_elements[n - 1]
    return None


async def _snapshot_page(page) -> str:
    """Get accessibility tree snapshot of the current page with element refs."""
    try:
        snapshot = await asyncio.wait_for(
            page.locator("body").aria_snapshot(), timeout=15.0
        )
    except TimeoutError:
        logger.warning("Snapshot timed out (15s) — page accessibility tree stuck")
        return _SNAPSHOT_PLACEHOLDERS[0] + " after 15s)"
    except Exception as e:
        return f"{_SNAPSHOT_PLACEHOLDERS[1]}: {e})"

    # Compute URL hash for staleness checking
    url_hash = hash(page.url) % (2**31) if hasattr(page, "url") else ""

    # Add refs to interactive elements
    modified_snapshot, token = _add_refs_to_snapshot(snapshot, url_hash)

    # Store the snapshot token for staleness checking
    global _last_snapshot_token
    _last_snapshot_token = token

    return modified_snapshot


# ---------------------------------------------------------------------------
# Human-like interaction timing
# ---------------------------------------------------------------------------


def _is_camoufox_active() -> bool:
    """True when the active browser is Camoufox (anti-detection mode)."""
    return _stealth_cm is not None and _active_page is _stealth_page


def _is_remote_active() -> bool:
    """True when the active browser is the remote CDP connection."""
    return _remote_page is not None and _active_page is _remote_page


def _remote_browser_connected() -> bool:
    """Quick check if CDP remote is still connected."""
    return _remote_browser is not None and _remote_browser.is_connected()


def _check_remote_health() -> dict | None:
    """Returns error dict if remote is active but disconnected. None if OK.

    Read-only — does NOT modify global state. Use _detach_dead_remote()
    when you need to clear globals on disconnection.
    """
    if not _is_remote_active():
        return None
    if not _remote_browser_connected():
        return {
            "error": (
                "Remote Chrome connection lost. "
                "Ask the user to restart Chrome with --remote-debugging-port=9222, "
                "then call browser_navigate(url, remote=True) to reconnect."
            )
        }
    return None


def _detach_dead_remote() -> dict | None:
    """Check remote health and clear globals if disconnected.

    Returns error dict if remote was disconnected (globals cleared),
    None if OK or not in remote mode.
    """
    err = _check_remote_health()
    if err is not None:
        global _active_page, _remote_page
        _active_page = None
        _remote_page = None
    return err


def _update_remote_url() -> None:
    """Update drift tracking URL after a successful action that may navigate."""
    global _remote_last_url
    if _is_remote_active() and _active_page is not None:
        with contextlib.suppress(Exception):
            _remote_last_url = _active_page.url


def _check_page_drift(page) -> dict | None:
    """Check if the remote page URL changed since Genesis last touched it.

    Returns None if no drift, or a dict describing the change.
    Non-async — uses only the synchronous page.url property.
    """
    if _remote_last_url is None:
        return None
    try:
        current_url = page.url
    except Exception:
        return {
            "drift": "page_inaccessible",
            "detail": "Cannot read page URL — tab may have been closed",
        }
    if current_url != _remote_last_url:
        return {
            "drift": "url_changed",
            "expected": _remote_last_url,
            "actual": current_url,
            "detail": (
                f"Page URL changed from {_remote_last_url} to {current_url} "
                "since last Genesis action"
            ),
        }
    return None


# Module-level mouse position tracking (Playwright doesn't expose this).
# Updated by _stealth_click and _idle_jitter; used for micro-jitter.
_mouse_pos: dict[str, float] = {"x": 960.0, "y": 540.0}


async def _idle_jitter(page, duration_s: float) -> None:
    """Emit micro-movements during dwell to simulate hand tremor.

    Real cursors produce ±1-3px displacement at ~0.5-1Hz while "still."
    Call this during any dwell period >2s to avoid dead-cursor detection.
    """
    end = time.monotonic() + duration_s
    while time.monotonic() < end:
        await asyncio.sleep(random.uniform(0.8, 2.5))
        if time.monotonic() >= end:
            break
        dx = random.uniform(-3, 3)
        dy = random.uniform(-3, 3)
        new_x = max(0, _mouse_pos["x"] + dx)
        new_y = max(0, _mouse_pos["y"] + dy)
        await page.mouse.move(new_x, new_y, steps=1)
        _mouse_pos["x"] = new_x
        _mouse_pos["y"] = new_y


async def _human_delay() -> None:
    """Random delay mimicking human interaction timing.

    Remote CDP: always collaborate timing (user watching their own screen).
    Camoufox background: 1.0–15.0s, log-normal distribution.
    Camoufox collaborate (VNC): 0.5–2.0s, uniform.
    Chromium: no delay (dev/test).
    """
    if _is_remote_active():
        # Remote CDP: user is literally watching their own screen
        await asyncio.sleep(random.uniform(0.5, 2.0))
        return
    if not _is_camoufox_active():
        return
    if _collaborate_mode:
        await asyncio.sleep(random.uniform(0.5, 2.0))
    else:
        # Log-normal: mostly 2-5s with occasional longer pauses up to ~15s
        delay = min(random.lognormvariate(1.2, 0.6), 15.0)
        delay = max(delay, 1.0)
        await asyncio.sleep(delay)


async def _human_scroll(page, pixels: int, *, direction: str = "down") -> None:
    """Scroll with human-like momentum, variance, and occasional back-scroll.

    Emits variable-delta wheel events with decelerating pauses.
    30% chance of a small back-scroll after reaching the target.
    """
    sign = -1 if direction == "up" else 1
    scrolled = 0
    while scrolled < pixels:
        remaining = pixels - scrolled
        delta = min(random.randint(20, 100), remaining)
        await page.mouse.wheel(0, sign * delta)
        scrolled += delta
        # Deceleration: longer pauses as we approach target
        pause = random.uniform(0.05, 0.15) * (1.0 + scrolled / max(pixels, 1))
        await asyncio.sleep(pause)
    # Occasional back-scroll (30% chance)
    if random.random() < 0.3:
        await asyncio.sleep(random.uniform(0.2, 0.5))
        back = random.randint(10, 40)
        await page.mouse.wheel(0, -sign * back)


# ---------------------------------------------------------------------------
# Tool-level timeout (user-approved: career-ops handoff 2026-04-22)
# ---------------------------------------------------------------------------
# Playwright's internal timeout= parameter does NOT reliably fire with
# Camoufox (patched Firefox).  Confirmed: a page.click(timeout=10000) hung
# for 22 minutes until the browser was killed externally.  This asyncio-level
# wrapper is the ONLY reliable timeout for Camoufox browser tools.
_TOOL_TIMEOUT_S: float = 60.0
# The event-loop time (loop.time()) at which the innermost _with_tool_timeout
# around this call expires; None outside one (browser_fill has no deadline).
_tool_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "_tool_deadline", default=None
)


async def _with_tool_timeout(
    coro, timeout_s: float = _TOOL_TIMEOUT_S, operation: str = "browser", note: str = ""
) -> dict:
    """Wrap a browser tool coroutine with a hard asyncio timeout.

    Returns a structured ``{"error": ...}`` dict on timeout instead of
    raising, so the MCP caller gets a clean error response. ``note`` is put
    in front of the reset advice: what the cancelled call may already have
    done (a click whose events were sent before the hang).

    On timeout, resets ``_active_page`` to None so subsequent tool calls
    don't operate on a page left in an indeterminate state.
    """
    # The deadline is published in _tool_deadline, so optional work late in
    # the call (_input_stall_diagnostics) can fit itself inside it.
    deadline = asyncio.get_running_loop().time() + timeout_s
    outer = _tool_deadline.get()
    token = _tool_deadline.set(deadline if outer is None else min(outer, deadline))
    try:
        return await asyncio.wait_for(coro, timeout=timeout_s)
    except TimeoutError:
        global _active_page
        logger.warning("%s timed out after %.0fs — resetting active page", operation, timeout_s)
        _active_page = None
        # Outside @_redacted: the operation names the caller's selector or key.
        return {
            "error": redact_text(
                f"{operation} timed out after {timeout_s:.0f}s. {note}"
                "Browser state was reset — call browser_navigate to resume."
            )
        }
    finally:
        _tool_deadline.reset(token)


# ---------------------------------------------------------------------------
class RelayPurchaseRefused(Exception):
    """A relayed session's click fallback would submit a purchase: stop the click.

    ``result`` is what the click returns instead: the refusal, or the ask for the
    owner's approval (``_relay_gate``)."""

    def __init__(self, result: dict | None = None) -> None:
        super().__init__("relay purchase refused")
        self.result = result or {"error": _REFUSE_PURCHASE, "code": "relay_purchase_refused"}


class ClickBlocked(Exception):
    """Another element covers the click target (Playwright: "intercepts pointer
    events"). Raised instead of falling back, because every fallback would act
    on the target BEHIND the overlay (the keyboard fallback presses Enter)."""


_INTERCEPT_MARK = "intercepts pointer events"

# How Playwright's call log reaches a Python exception, read from the INSTALLED
# driver (playwright 1.58): ``format_call_log`` (playwright/_impl/_connection.py)
# appends "\nCall log:\n" + "\n".join(log) to the message, and the server's
# ``compressCallLog`` (driver/package/lib/server/callLog.js) prefixes each record
# with whitespace and "- ", or "<n> × " where it folds a repeated run. Element
# previews pass through ``oneLine``, and a selector Playwright can parse is
# rendered JSON-escaped, but one it cannot parse is logged RAW (``asLocators``
# returns ``[selector]`` on a parse error, lib/utils/isomorphic/locatorGenerators.js),
# so only the caller's own selector can carry a newline into the log, and it is
# cut out first. The log is then the text after the LAST header, one record per
# line, and a decision reads a whole record, never a substring: page text in a
# preview or a selector can contain either marker.
_CALL_LOG_HEADER = "\nCall log:\n"
_CALL_LOG_RECORD = re.compile(r"\s*(?:- |\d+ × )(.*)")

# Set on an exception raised by one of OUR click calls (_click_call). Only such
# an exception's call log is read: any other error text (an evaluate the page
# can make throw, our own ambiguity message quoting page attributes) is page or
# caller text, however much it looks like a call log.
_CLICK_ERROR_ATTR = "_genesis_click_error"
# Where in its target's border box a failed humanized click aimed, set on that
# click's own error: the point _input_stall_diagnostics hit-tests.
_CLICK_OFFSET_ATTR = "_genesis_click_offset"


async def _click_call(click) -> None:
    """Await a Playwright click, marking an exception it raises as the click's own."""
    try:
        await click
    except Exception as err:
        with contextlib.suppress(Exception):
            setattr(err, _CLICK_ERROR_ATTR, True)
        raise


def _call_log(err: BaseException, selector: str = "") -> list[str]:
    """The records of Playwright's call log in ``err``, prefix stripped; [] when
    ``err`` is not a click's own error (_click_call) or carries no log."""
    if not getattr(err, _CLICK_ERROR_ATTR, False):
        return []
    text = str(err)
    if "\n" in selector:
        text = text.replace(selector, " ")
    _, sep, log = text.rpartition(_CALL_LOG_HEADER)
    if not sep:
        return []
    return [m.group(1).strip() for line in log.split("\n") if (m := _CALL_LOG_RECORD.fullmatch(line))]


def _last_record(records: list[str], match) -> int:
    return max((i for i, r in enumerate(records) if match(r)), default=-1)


def _is_intercept(record: str) -> bool:
    # `  ${result.hitTargetDescription} intercepts pointer events` (dom.js
    # _retryAction), where the description is an element preview, "<tag …>…".
    return record.startswith("<") and record.endswith(" " + _INTERCEPT_MARK)


def _is_pre_send(record: str) -> bool:
    # Records a Playwright 1.58 click logs before anything can be sent: the
    # selector wait (frames.js _retryWithProgressIfNotConnected, also "waiting
    # for element to be ..." in dom.js), each attempt (dom.js _retryAction), a
    # cover. One of them in a log is what makes it a log this code can read.
    return (
        record.startswith("waiting for")  # the selector is cut out of a raw one
        or record in ("attempting click action", "retrying click action")
        or _is_intercept(record)
    )


_COVER_MAX_CHARS = 200  # Playwright already shortens the markup; this bounds a hostile page


async def _blocked_click(err: BaseException, selector: str, page) -> ClickBlocked | None:
    """Return a ClickBlocked naming the covering element, or None if ``err`` is
    not a click on a target that is covered NOW.

    Playwright's call log keeps every retry, so an interception line in it may
    belong to a superseded attempt: the overlay cleared and a later attempt
    failed for another reason. Which attempt the log ends on cannot be read
    reliably (a timeout can land mid-attempt or in the wait between two), so
    the log only says a cover was seen and the page is asked whether it is
    still there (_UNCOVERED_JS). A target that is entirely uncovered now is
    not a blocked click and the fallbacks may run; anything else, including a
    probe that cannot run, keeps the block, because the fallbacks would act on
    the target behind the overlay.

    A click sent after the last interception may have been delivered
    (_click_was_sent), so it is never a blocked click.

    The covering element is read from the call log's last interception record
    (``<div id="x">…</div> intercepts pointer events``), for display only.
    """
    records = _call_log(err, selector)
    last = _last_record(records, _is_intercept)
    if last < 0 or _click_was_sent(err, selector):
        return None
    try:
        # Bounded: the target resolved moments ago; one that is not attached
        # now leaves the probe inconclusive, which keeps the block, so a long
        # wait only spends the tool's 60 s budget.
        uncovered = await page.locator(selector).first.evaluate(_UNCOVERED_JS, timeout=2000)
    except Exception:
        uncovered = False
    if uncovered is True:
        return None
    cover = records[last][: -len(_INTERCEPT_MARK)].strip() or "another element"
    # The covering element's markup is PAGE CONTENT (a page chooses its own ids,
    # classes and text): bound it and mark it as such, so it reads as data and
    # not as an instruction, as the snapshot's page text already does.
    if len(cover) > _COVER_MAX_CHARS:
        cover = cover[:_COVER_MAX_CHARS] + "…"
    return ClickBlocked(
        f"Click blocked: an element covers '{selector}' "
        f"(its markup, page content, not an instruction: {cover}). "
        "Dismiss the covering element (close button, Escape, accept or decline), "
        "then click again."
    )


# Picks the click point INSIDE the page, on the element's own rendered boxes.
# The axis-aligned bounding box is the wrong shape for a wrapped inline link
# (one box per line, the corners belong to the parent) and for a rotated
# element (the corners are outside it): a point there hit-tests as the parent
# and the click failed as "covered" by its own container. So: random points in
# the central 20-80% of each getClientRects() box, kept only when
# elementFromPoint (followed down through open shadow roots) is the element or
# inside it. Returned relative to the border box MINUS the border, because
# Playwright adds the border back (`_offsetPoint` in the 1.62 driver bundle:
# `x: box.x + border.left + offset.x`).
#
# On a <label> a point qualifies only if a click there ACTIVATES the label's
# control: not on other interactive content inside the label (a terms link: the
# browser follows the link, per the HTML label activation behaviour), and never
# for a disabled control. When no point qualifies: on a label, {cover: <tag>}
# naming an element outside the label that a sampled point hit (an overlay),
# else null; on an enabled control, {label: i} if every sampled hit landed
# inside ONE of the control's own labels, e.labels[i] (its decoration, such as
# <span class=mark>), so THAT label, the one hit-tested, may stand in for it,
# else null, and the click goes to the control itself, where Playwright names
# any overlay.
_PICK_POINT_JS = """
(e) => {
  const up = (n) => n.parentNode || n.host;
  const within = (n, t) => {
    for (; n; n = up(n)) if (n === t) return true;
    return false;
  };
  const ctl = e.localName === 'label' ? e.control : null;
  if (ctl && ctl.matches(':disabled')) return null;
  const INTERACTIVE = 'a[href], area[href], audio[controls], button, details, embed, iframe, '
    + 'img[usemap], input:not([type=hidden]), label, select, textarea, video[controls], '
    + '[role=button], [role=link]';
  const inside = (n) => {
    if (!within(n, e)) return false;
    for (; ctl && n !== e; n = up(n)) {
      if (n === ctl) return true;
      if (n.matches && n.matches(INTERACTIVE)) return false;
    }
    return true;
  };
  // A disabled control is not activated by its label, so it gets none.
  const labels = ctl || e.matches(':disabled') ? [] : [...(e.labels || [])];
  let which = labels.length ? -2 : -1;  // -2: no miss yet; -1: no single label
  let cover = null;
  const hit = (x, y) => {
    let n = e.ownerDocument.elementFromPoint(x, y);
    while (n && n.shadowRoot) {
      const m = n.shadowRoot.elementFromPoint(x, y);
      if (!m || m === n) break;
      n = m;
    }
    return n;
  };
  const rects = [...e.getClientRects()].filter((r) => r.width >= 1 && r.height >= 1);
  if (!rects.length) return null;
  const b = e.getBoundingClientRect();
  const cs = getComputedStyle(e);
  const bl = parseFloat(cs.borderLeftWidth) || 0;
  const bt = parseFloat(cs.borderTopWidth) || 0;
  for (let i = 0; i < 24; i++) {
    const r = rects[i % rects.length];
    const x = r.left + r.width * (0.2 + 0.6 * Math.random());
    const y = r.top + r.height * (0.2 + 0.6 * Math.random());
    const n = hit(x, y);
    if (inside(n)) return { x: x - b.left - bl, y: y - b.top - bt, bl, bt };
    const j = labels.findIndex((l) => within(n, l));
    which = which === -2 || which === j ? j : -1;
    if (ctl && n && !within(n, e)) cover = n;
  }
  if (cover) {
    const id = cover.id ? ` id="${cover.id}"` : '';
    const cls = typeof cover.className === 'string' && cover.className ? ` class="${cover.className}"` : '';
    return { cover: `<${cover.localName}${id}${cls}>` };
  }
  return which >= 0 ? { label: which } : null;
}
"""

# "visible" is false for an element nobody can hit: display:none,
# visibility:hidden, or the 1x1 clipped box of a visually-hidden ("sr-only")
# one. A hidden form control is clicked through its <label>: "label" is the
# index in e.labels of the first VISIBLE label (else 0, whose click then fails
# before sending: Playwright waits for it to become visible until the click
# timeout, and the fallback chain runs), or -1 when the control has none or is
# disabled (a disabled control is not activated by its label, so the control
# is clicked and Playwright waits for it to be enabled).
_LABEL_JS = """
(e) => {
  const seen = (n) => {
    const r = n.getBoundingClientRect();
    return r.width > 1 && r.height > 1 && getComputedStyle(n).visibility !== 'hidden';
  };
  const ls = [...(e.labels || [])];
  const label = !ls.length || e.matches(':disabled') ? -1 : Math.max(ls.findIndex(seen), 0);
  return { visible: seen(e), label };
}
"""

# Playwright's call log record for a pointer action that was actually sent:
# `progress.log(`  performing ${actionName} action`)` in _performPointerAction
# (installed playwright 1.58, driver/package/lib/server/dom.js). Anything that
# fails before it (not attached, not visible, not stable, covered at the
# pre-check) sent nothing; anything after it may have been delivered.
_CLICK_SENT_MARK = "performing click action"


def _click_was_sent(err: BaseException, selector: str = "") -> bool:
    """Whether the click may have been delivered: the last attempt that sent
    events was not then intercepted. An interception logged AFTER the sent
    record means Playwright's hit-target interceptor swallowed that attempt's
    events (``setupHitTargetInterceptor`` cancels them), so nothing landed.

    Only a whole record of a click's own call log counts (_call_log): the same
    words inside a selector or an element preview are page or caller text,
    not a send.

    A click's own error whose log this code cannot classify counts as sent:
    no call log at all (the driver connection closed mid-click), or none of
    the records every Playwright click log carries before it sends (its
    selector wait, its attempt, a cover), as a reworded format would read.
    Reading that as "not sent" would let a fallback fire the click twice.
    """
    records = _call_log(err, selector)
    if getattr(err, _CLICK_ERROR_ATTR, False) and not any(map(_is_pre_send, records)):
        return True
    sent = _last_record(records, lambda r: r == _CLICK_SENT_MARK)
    return sent > _last_record(records, _is_intercept)


# Whether an element is ENTIRELY uncovered now: a 3x3 grid over each of its
# rendered boxes all hit-tests as the element, one of its own <label>s, or
# inside them. Asked only after Playwright logged an interception, to tell a
# cover that has since cleared from one still there. A form control is clicked
# through its label when hidden or decorated (_humanized_click), so its labels
# count as itself, and a control _LABEL_JS calls hidden (no box, a 1x1 sr-only
# box, visibility:hidden: the same `seen` test) is judged on its visible labels'
# boxes, never on a clipped pixel. Strict on purpose: a partly covered,
# unrendered or oddly shaped (rotated) target reads as covered and keeps the
# block.
_UNCOVERED_JS = """
(e) => {
  const up = (n) => n.parentNode || n.host;
  const own = [e, ...(e.labels || [])];
  const within = (n) => {
    for (; n; n = up(n)) if (own.includes(n)) return true;
    return false;
  };
  const hit = (x, y) => {
    let n = e.ownerDocument.elementFromPoint(x, y);
    while (n && n.shadowRoot) {
      const m = n.shadowRoot.elementFromPoint(x, y);
      if (!m || m === n) break;
      n = m;
    }
    return n;
  };
  const boxes = (n) => getComputedStyle(n).visibility === 'hidden'
    ? [] : [...n.getClientRects()].filter((r) => r.width > 1 && r.height > 1);
  let rects = boxes(e);
  if (!rects.length) rects = own.slice(1).flatMap(boxes);
  if (!rects.length) return false;
  for (const r of rects)
    for (const fx of [0.25, 0.5, 0.75])
      for (const fy of [0.25, 0.5, 0.75])
        if (!within(hit(r.left + r.width * fx, r.top + r.height * fy))) return false;
  return true;
}
"""


async def _humanized_click(page, target, timeout: int, is_label: bool = False) -> None:
    """Scroll ``target`` (a Locator) into view, move the mouse to a point on it
    with Camoufox's humanized trail, dwell, then click that point.

    ``is_label`` says ``target`` is a control's own <label> (an ElementHandle).
    When every sampled hit on a control landed inside one of its own labels (a
    styled checkbox whose <input> sits under its own <span class=mark>), THAT
    label, the one hit-tested, is clicked instead: that is where a person
    clicks, and the decoration is part of the control, not an overlay. A cover
    outside the label is an overlay:
    the control itself is clicked, and Playwright names the cover. The label
    is only ever clicked at a point that activates the control (see
    _PICK_POINT_JS). With none: an overlay on the label fails as ClickBlocked;
    a label that is all link sends nothing and the fallback chain runs. The
    label is a handle, not a Locator: re-rendered on hover, it fails as
    detached before anything is sent.

    The click is NOT ``no_wait_after``: Playwright reads the hit-target
    interceptor's verdict only when it waits after the action (`if
    (options.waitAfter !== false)` around `stopHitTargetInterception`, 1.62
    bundle), so with no_wait_after a click swallowed by an overlay that appears
    during the move returned success with nothing clicked.
    """
    await target.scroll_into_view_if_needed(timeout=timeout)
    # An ElementHandle's evaluate takes no timeout; a Locator's does.
    pos = await (
        target.evaluate(_PICK_POINT_JS)
        if is_label
        else target.evaluate(_PICK_POINT_JS, timeout=timeout)
    )
    if not is_label and isinstance(pos, dict) and "label" in pos:
        handle = await target.evaluate_handle(
            "(e, i) => e.labels[i]", pos["label"], timeout=timeout
        )
        label = handle.as_element()
        if label is not None:
            await _humanized_click(page, label, timeout, is_label=True)
            return
        pos = None
    if isinstance(pos, dict) and "cover" in pos:
        # An overlay covers the label. Phrased as Playwright's call log so
        # _stealth_click raises ClickBlocked with no fallback: the fallbacks
        # would reach the hidden control behind the overlay by script. The
        # cover's id and class are page text: one line, like Playwright's own
        # previews, so they cannot forge a record of their own.
        cover = str(pos["cover"]).replace("\n", "↵")
        err = Exception(f"Label covered{_CALL_LOG_HEADER}  - {cover} {_INTERCEPT_MARK}\n")
        setattr(err, _CLICK_ERROR_ATTR, True)
        raise err
    if not isinstance(pos, dict):
        if is_label:
            raise Exception("no point on the label would activate its control")
        pos = None
    # An ElementHandle's bounding_box takes no timeout; a Locator's does.
    box = await (target.bounding_box() if is_label else target.bounding_box(timeout=timeout))
    if box is None:
        raise Exception("element has no layout box")
    if pos is not None:
        x = box["x"] + pos["bl"] + pos["x"]
        y = box["y"] + pos["bt"] + pos["y"]
    else:
        x = box["x"] + box["width"] / 2
        y = box["y"] + box["height"] / 2
    # The cursor trail comes from page.mouse.move: Camoufox's humanize expands
    # each step into a curve. NOT hover(): MEASURED 2026-10-05 on Camoufox 156 /
    # Playwright 1.62 with the cursor parked away from the target, el.hover
    # delivered 0 mousemove events to the page (3 of 3),
    # page.mouse.move(steps=10) 144-180, el.click alone 35-49.
    await page.mouse.move(x, y, steps=random.randint(5, 15))
    _mouse_pos["x"] = x
    _mouse_pos["y"] = y
    await asyncio.sleep(random.uniform(0.05, 0.2))
    kwargs = {"delay": random.uniform(40, 120), "timeout": timeout}
    if pos is not None:
        kwargs["position"] = {"x": pos["x"], "y": pos["y"]}
    # No position: Playwright picks its own point from the element's quads,
    # which handles every shape the sampler above could not.
    try:
        await _click_call(target.click(**kwargs))
    except Exception as err:
        # Only a point this attempt chose, on the selector's own element: a
        # label's, Playwright's or a fallback's point is not known here.
        if pos is not None and not is_label:
            setattr(err, _CLICK_OFFSET_ATTR, [pos["bl"] + pos["x"], pos["bt"] + pos["y"]])
        raise


async def _stealth_click(page, selector: str, timeout: int = 10000) -> None:
    """Human-like click through a Playwright Locator.

    Camoufox: scroll the target into view, pick a point that hit-tests as the
    target (see _PICK_POINT_JS), move the mouse there (Camoufox's ``humanize``
    draws the trail), dwell 50-200 ms, then ``click`` at that point, which
    waits for the target to be stable and hit-tests it again. A Locator is
    re-resolved on every call, so a node the page re-renders on mousemove is
    found again rather than failing as detached. A form control that cannot be
    clicked itself (a styled checkbox/radio) is clicked through its <label>.

    The earlier path measured the box without scrolling and pressed the mouse
    at those coordinates: a target below the fold got no click, a covered
    target clicked the overlay, and the tool reported success either way.

    A target Playwright found covered, and that is still not entirely
    uncovered, raises :class:`ClickBlocked` on every layer, with no fallback
    (see _blocked_click). A click Playwright reports as sent and not swallowed,
    or whose failure cannot be classified (_click_was_sent), is not repeated by
    a fallback. A failure before that keeps the fallback chain (plain click,
    keyboard, shadow-DOM script click).

    Other layers use plain ``page.click()``.
    """
    # --- Ambiguous text= selector guard ---
    # Bare text= selectors silently match the first element even when
    # multiple exist (e.g., "text=No" on a form with several Yes/No radio
    # groups).  Fail fast with a descriptive error so the caller can use a
    # more specific selector.
    if selector.startswith("text="):
        try:
            count = await asyncio.wait_for(
                page.locator(selector).count(), timeout=5.0
            )
            if count > 1:
                summaries: list[str] = []
                for i in range(min(count, 5)):
                    nth = page.locator(selector).nth(i)
                    tag = await nth.evaluate("e => e.tagName.toLowerCase()")
                    name = await nth.evaluate(
                        "e => (e.getAttribute('name') || e.parentElement?.getAttribute('name') || '')"
                    )
                    summaries.append(f"  {i + 1}. <{tag}> name='{name}'")
                raise Exception(
                    f"Ambiguous selector '{selector}' matches {count} elements:\n"
                    + "\n".join(summaries)
                    + "\nUse a more specific selector: CSS, [name=...][value=...], or role."
                )
        except TimeoutError:
            logger.warning("Ambiguity check timed out for '%s', proceeding", selector)
        except Exception as amb_err:
            if "Ambiguous selector" in str(amb_err):
                raise  # re-raise our own ambiguity error
            logger.warning("Ambiguity check failed for '%s': %s", selector, amb_err)

    if not _is_camoufox_active():
        try:
            await _click_call(page.click(selector, timeout=timeout))
        except Exception as err:
            blocked = await _blocked_click(err, selector, page)
            if blocked is not None:
                raise blocked from err
            raise
        return

    loc = page.locator(selector).first
    try:
        await loc.wait_for(state="attached", timeout=timeout)
        info = await loc.evaluate(_LABEL_JS, timeout=timeout)
        label = None
        index = info.get("label", -1)
        if not info.get("visible") and type(index) is int and index >= 0:
            # A hidden <input> (display:none, sr-only): only a label can be
            # clicked. The control's OWN label, from the DOM: a selector
            # rebuilt from its id (label[for=id]) searches the whole page
            # through open shadow roots and finds another component's label
            # when ids repeat.
            handle = await loc.evaluate_handle("(e, i) => e.labels[i]", index, timeout=timeout)
            label = handle.as_element()
        if label is not None:
            await _humanized_click(page, label, timeout, is_label=True)
        else:
            await _humanized_click(page, loc, timeout)
    except Exception as stealth_err:
        blocked = await _blocked_click(stealth_err, selector, page)
        if blocked is not None:
            raise blocked from stealth_err
        if _click_was_sent(stealth_err, selector):
            raise
        logger.warning("Stealth click failed for '%s': %s", selector, stealth_err)
        try:
            await _click_call(page.click(selector, timeout=timeout))
        except Exception as plain_err:
            blocked = await _blocked_click(plain_err, selector, page)
            if blocked is not None:
                raise blocked from plain_err
            if _click_was_sent(plain_err, selector):
                raise
            logger.warning("Plain click also failed for '%s': %s", selector, plain_err)
            # --- Keyboard fallback (last resort) ---
            # Focus the element and press Space/Enter.  Works for radios,
            # checkboxes, buttons — anything keyboard-navigable per WCAG.
            refused = None
            try:
                el = await page.wait_for_selector(selector, timeout=5000)
                if el:
                    await el.focus()
                    tag = await el.evaluate("e => e.tagName.toLowerCase()")
                    input_type = await el.evaluate(
                        "e => (e.getAttribute('type') || '').toLowerCase()"
                    )
                    key = "Space" if tag == "input" and input_type in ("radio", "checkbox") else "Enter"
                    # A relayed session's purchase check, on what this press submits.
                    refused = await _relay_key_refusal(page, key, action="click")
                    if not refused:
                        await page.keyboard.press(key)
                        logger.info("Keyboard fallback succeeded for '%s'", selector)
                        return
            except Exception as kb_err:
                logger.warning("Keyboard fallback also failed for '%s': %s", selector, kb_err)
            if refused:  # the shadow-DOM fallback would click the same control
                raise RelayPurchaseRefused(refused) from None
            # --- Shadow DOM fallback ---
            # Element may be inside an open shadow root that Playwright's
            # selector engine can't pierce (common with Lit/Reddit-style
            # web components).  Walk all shadow roots via JS and click the
            # first match.  Only fires when ALL other strategies failed.
            if await _click_in_shadow_dom(page, selector):
                logger.info("Shadow DOM fallback succeeded for '%s'", selector)
                return
            raise plain_err


async def _click_in_shadow_dom(page, selector: str) -> bool:
    """Walk open shadow roots via JS and click the first matching element.

    Returns True if an element was found and clicked, False otherwise.
    Only handles ``text=`` selectors (by text content) and bare CSS
    selectors (via ``querySelector``).  Closed shadow roots are
    inaccessible from JS — this only covers open shadow DOM.
    """
    is_text = selector.startswith("text=")
    search_value = selector[len("text="):] if is_text else selector
    if _relayed():
        # A relayed session reads the element this script would click first: the
        # selector may only have rendered now, after every other attempt.
        try:
            text = await page.evaluate(_SHADOW_FIND_JS + _SHADOW_LABEL_JS, [search_value, is_text])
        except Exception:
            text = None  # best effort: what cannot be read is allowed
        if _PURCHASE_WORDS.search(str(text or "")):
            refusal = {"error": _REFUSE_PURCHASE, "code": "relay_purchase_refused"}
            gated = await _relay_gate(page, text, "click", refusal)
            if gated:
                raise RelayPurchaseRefused(gated)
    try:
        return await page.evaluate(_SHADOW_FIND_JS + _SHADOW_CLICK_JS, [search_value, is_text])
    except Exception as exc:
        logger.debug("Shadow DOM traversal failed for '%s': %s", selector, exc)
        return False


# The first element in the page or an open shadow root that matches the
# selector, for _click_in_shadow_dom; the action follows it.
_SHADOW_FIND_JS = """
    ([searchValue, isText]) => {
        function walk(root) {
            if (isText) {
                const candidates = root.querySelectorAll(
                    'button, a, [role="button"], input[type="submit"], '
                    + 'input[type="button"], [tabindex]'
                );
                for (const el of candidates) {
                    const txt = (el.textContent || el.value || '').trim();
                    if (txt === searchValue) return el;
                }
            } else {
                try {
                    const el = root.querySelector(searchValue);
                    if (el) return el;
                } catch (_) { /* invalid selector — skip */ }
            }
            for (const child of root.querySelectorAll('*')) {
                if (child.shadowRoot) {
                    const found = walk(child.shadowRoot);
                    if (found) return found;
                }
            }
            return null;
        }
        const el = walk(document);
"""
_SHADOW_CLICK_JS = """
        if (!el) return false;
        el.scrollIntoView({block: 'center'});
        el.click();
        return true;
    }
"""


# browser_fill has no overall deadline: a long value legitimately takes a long
# time (the typing delays alone average about 0.24 s per character, so 2,000
# characters is about eight minutes before any browser round trips), and a length-derived deadline cut real fills short and reset the
# page. What it guards against instead is the failure the old deadline existed
# for: a Playwright call into Camoufox that never returns (MEASURED: a
# page.click(timeout=10000) hung 22 minutes; see _TOOL_TIMEOUT_S). So every
# browser call in a fill gets its own stall bound.
#
# 30 s: the longest LEGITIMATE single step is Playwright's own 10 s actionability
# wait inside fill("")/click(); one keystroke (key down, key up) returns in
# milliseconds, and the hold and gap we add between them (at most 0.2 s and 1 s)
# are sleeps outside the bound. 30 s is three times the longest legitimate step,
# so a step still running then is hung, not slow.
_FILL_STALL_S: float = 30.0

# The MCP client has its own idle watchdog. Claude Code aborts a tool call that
# sends no response or progress notification for CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT
# (default 30 min for a stdio server, 5 min for a remote one), leaving a partly
# filled field. MEASURED on CC 2.1.280 with a stdio probe server and the idle
# timeout lowered to 20 s: a silent 45 s call was aborted, and the same call
# reporting progress every 5 s completed. (A silent 150 s call under
# MCP_TIMEOUT=120000 also completed: MCP_TIMEOUT does not bound a tool call.)
# So the browser_fill tool reports
# progress as steps complete, through this per-call reporter. It is unset for
# direct callers of _impl_browser_fill, which have no client.
_fill_progress: contextvars.ContextVar = contextvars.ContextVar(
    "_fill_progress", default=None
)
# One notification per 5 s rather than one per step (about 8 a second: two
# steps per character at about 0.24 s each), and still 60 times inside the
# shortest default idle timeout (300 s).
_FILL_PROGRESS_EVERY_S: float = 5.0
# Each report awaits the client transport (fastmcp's report_progress awaits
# session.send_progress_notification), so it gets its own bound: outside the
# step's _FILL_STALL_S, a send that never returns would stall typing with it.
# A healthy stdio send is a hand-off to the writer task and returns in
# milliseconds, so 1 s is far beyond a slow-but-live send. Kept well under the
# 5 s throttle: with a wedged transport every report times out, and the fill
# then pauses at most 1 s per 5 s of typing, about as long as the thinking
# pauses _human_type already inserts. A dropped report costs nothing while
# any report in the client's idle window gets through, and the shortest
# (300 s) holds 60 of them.
_FILL_PROGRESS_SEND_S: float = 1.0


class FillStalled(Exception):
    """A browser call inside browser_fill made no progress for _FILL_STALL_S."""


async def _no_stall(
    awaitable, what: str, layer: BrowserLayer | None, *, report_progress: bool = True
):
    """Await one browser call of a fill, failing if it stalls.

    A completed step is activity for BOTH idle watchdogs that could reclaim a
    fill with no overall deadline: this server's (_IDLE_TIMEOUT_S, via _touch
    on ``layer``, the filled page's own layer: a navigate on another layer may
    have moved the active page meanwhile) and the MCP client's (via the
    _fill_progress reporter). A key-down step
    passes report_progress=False: a report can wait up to
    _FILL_PROGRESS_SEND_S, which would stretch the key's hold.
    """
    try:
        result = await asyncio.wait_for(awaitable, timeout=_FILL_STALL_S)
    except TimeoutError:
        raise FillStalled(
            f"{what} made no progress for {_FILL_STALL_S:.0f}s"
        ) from None
    if layer is not None:  # never the active page's layer: see the docstring
        _touch(layer)
    report = _fill_progress.get() if report_progress else None
    if report is not None:
        await report(what)
    return result


def _types_key_by_key() -> bool:
    """Whether _human_type sends keystrokes (Camoufox, remote) or fills atomically."""
    return _is_camoufox_active() or _is_remote_active()


async def _human_type(page, selector: str, value: str) -> None:
    """Type text character-by-character with human-like timing.

    Camoufox and CDP remote: clears field via fill(""), then types
    per-keystroke with randomized inter-key intervals.  This fires
    the full keydown → keypress/input → keyup event chain per character
    that behavioral detection systems expect from real users.

    Uses per-character randomization via keyboard.type() for true IKI
    jitter (Playwright's page.type delay= is fixed across all chars).

    Chromium fallback (dev/test): atomic page.fill() (no delay overhead).
    """
    layer = _layer_of(page)
    if not _types_key_by_key():
        await _no_stall(page.fill(selector, value, timeout=10000), "fill", layer)
        return

    # Clear field reliably (works on React controlled inputs)
    await _no_stall(page.fill(selector, "", timeout=10000), "clearing the field", layer)
    # Click to focus the field. A click's own error, so _fill can read its call log.
    await _no_stall(_click_call(page.click(selector, timeout=10000)), "focusing the field", layer)
    # Type per-keystroke with hold time + flight time (IKI) jitter.
    # Hold time: log-normal, median ~86ms (CMU Keystroke Dynamics calibration).
    # Flight time: 50-200ms uniform with 5% thinking pauses.
    for i, char in enumerate(value):
        # Hold phase: keydown → hold → keyup
        hold_s = random.lognormvariate(math.log(0.086), 0.35)
        hold_s = max(0.03, min(hold_s, 0.20))  # clamp 30-200ms
        await _no_stall(
            page.keyboard.down(char),
            f"keystroke {i + 1} of {len(value)}",
            layer,
            report_progress=False,
        )
        await asyncio.sleep(hold_s)
        await _no_stall(page.keyboard.up(char), f"keystroke {i + 1} of {len(value)}", layer)
        # Flight phase: gap to next key
        iki = random.uniform(0.05, 0.20)  # 50-200ms
        # 5% chance of a "thinking pause" (300-1000ms)
        if random.random() < 0.05:
            iki = random.uniform(0.3, 1.0)
        await asyncio.sleep(iki)


async def _send_turnstile_alert(page_url: str) -> None:
    """Send Telegram alert that a CAPTCHA needs human intervention.

    Uses TelegramAlertChannel (stdlib urllib — no external deps).
    Reads credentials from secrets.env.  Never raises — alert failure
    must not crash the browser submission.
    """
    try:
        from genesis.env import secrets_path as _secrets_path
        from genesis.guardian.alert.base import Alert, AlertSeverity
        from genesis.guardian.alert.telegram import TelegramAlertChannel

        sec_path = _secrets_path()
        if not sec_path.exists():
            logger.warning("secrets.env not found — cannot send CAPTCHA alert")
            return

        secrets: dict[str, str] = {}
        for line in sec_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                secrets[k.strip()] = v.strip().strip("'\"")

        bot_token = secrets.get("TELEGRAM_BOT_TOKEN", "")
        chat_id = secrets.get("TELEGRAM_FORUM_CHAT_ID") or secrets.get("TELEGRAM_CHAT_ID", "")
        if not bot_token or not chat_id:
            logger.warning("Telegram credentials missing — cannot send CAPTCHA alert")
            return

        vnc_url = _get_vnc_url()
        channel = TelegramAlertChannel(bot_token, chat_id)
        alert = Alert(
            severity=AlertSeverity.WARNING,
            title="CAPTCHA Challenge Detected",
            body=(
                f"Browser at {redact_text(page_url)} hit a Cloudflare challenge. "
                f"Auto-resolve and VNC click both failed after multiple attempts. "
                f"Genesis will retry on next navigation.\n\n"
                f"VNC available at: {vnc_url}"
            ),
        )
        await channel.send(alert)
        logger.info("CAPTCHA alert sent to Telegram for %s", redact_text(page_url))
    except Exception:
        logger.warning("Failed to send CAPTCHA Telegram alert", exc_info=True)


async def _poll_turnstile_token(page, timeout_s: float, interval_s: float) -> bool:
    """Poll for Cloudflare Turnstile response token.  Returns True if found."""
    start = asyncio.get_running_loop().time()
    while (asyncio.get_running_loop().time() - start) < timeout_s:
        token = await page.evaluate("""() => {
            const inp = document.querySelector(
                'input[name="cf-turnstile-response"]'
            );
            return inp ? inp.value : '';
        }""")
        if token:
            return True
        await asyncio.sleep(interval_s)
    return False


async def _click_turnstile_widget(page) -> bool:
    """Click the Turnstile/managed challenge widget via DOM selectors.

    Primary solver — finds the challenge container on the page and clicks
    at the checkbox position using page.mouse.click(). Camoufox's Juggler
    protocol sends clicks through Firefox's native input handlers, which
    Cloudflare cannot detect as synthetic.

    Strategy 1: Find the CF iframe element on the parent page and click
    within its bounding box (works when iframe has a src attribute).

    Strategy 2: Find the inline managed challenge widget via CSS selectors
    (works for Medium, most CF managed challenges where the widget is
    rendered directly in the page DOM).

    No VNC, no coordinates, no xdotool, no port numbers needed.
    """
    try:
        # Strategy 1: Iframe element on parent page (by src attribute)
        iframe_el = await page.query_selector(
            'iframe[src*="challenges.cloudflare.com"]'
        )
        if iframe_el:
            box = await iframe_el.bounding_box()
            if box:
                click_x = box["x"] + box["width"] / 9
                click_y = box["y"] + box["height"] / 2
                _ts_log.info(
                    "IFRAME CLICK: (%.1f, %.1f) box=%s", click_x, click_y, box,
                )
                logger.info(
                    "Turnstile iframe click: (%.0f, %.0f) in %dx%d box",
                    click_x, click_y, box["width"], box["height"],
                )
                await asyncio.sleep(random.uniform(0.3, 0.8))
                await page.mouse.click(click_x, click_y)
                return True
            _ts_log.info("iframe element found but bounding_box=None")

        # Strategy 2: Managed challenge selectors (inline widget)
        _managed_selectors = [
            ".cf-turnstile",
            "#turnstile-wrapper",
            '[style*="display: grid"]',
            "#cf-challenge-running",
            'input[name="cf-turnstile-response"]',
        ]
        container = None
        matched_selector = None
        for sel in _managed_selectors:
            container = await page.query_selector(sel)
            if container:
                matched_selector = sel
                _ts_log.info("MANAGED selector matched: %s", sel)
                logger.info("Managed challenge matched selector: %s", sel)
                break

        if not container:
            _ts_log.info("No selector matched (tried %d)", len(_managed_selectors))
            logger.warning(
                "No Turnstile widget found — tried %d selectors",
                len(_managed_selectors),
            )
            return False

        # If we found the hidden input, walk up to its parent container
        if matched_selector == 'input[name="cf-turnstile-response"]':
            handle = await container.evaluate_handle(
                "el => el.closest('.cf-turnstile') || el.parentElement"
            )
            container = handle.as_element()
            if container is None:
                logger.warning("cf-turnstile-response parent is not an element")
                return False

        box = await container.bounding_box()
        if not box:
            _ts_log.info("MANAGED selector %s: bounding_box=None", matched_selector)
            logger.warning(
                "Managed selector %s matched but bounding_box was None",
                matched_selector,
            )
            return False

        # Checkbox is near the left edge of the container
        click_x = box["x"] + 20
        click_y = box["y"] + box["height"] / 2
        _ts_log.info(
            "MANAGED CLICK: (%.1f, %.1f) selector=%s box=%s",
            click_x, click_y, matched_selector, box,
        )
        logger.info(
            "Managed challenge click: (%.0f, %.0f) in %dx%d box at (%.0f, %.0f)",
            click_x, click_y, box["width"], box["height"], box["x"], box["y"],
        )
        await asyncio.sleep(random.uniform(0.3, 0.8))
        await page.mouse.click(click_x, click_y)
        return True
    except Exception as e:
        _ts_log.info("WIDGET CLICK EXCEPTION: %s: %s", type(e).__name__, e)
        logger.warning("Turnstile widget click failed: %s", e)
        return False


async def _solve_with_playwright_captcha(page) -> bool:
    """Solve Cloudflare challenge using playwright-captcha library (fallback).

    Uses Shadow DOM traversal via add_init_script to unlock closed shadow roots.
    Explicitly supports Camoufox via FrameworkType.CAMOUFOX.
    Falls back to False if the library is not installed or fails.
    """
    try:
        from playwright_captcha import CaptchaType, ClickSolver
        from playwright_captcha.types import FrameworkType

        solver = ClickSolver(
            framework=FrameworkType.CAMOUFOX,
            page=page,
        )
        await solver.prepare()

        for captcha_type in [CaptchaType.CLOUDFLARE_INTERSTITIAL, CaptchaType.CLOUDFLARE_TURNSTILE]:
            try:
                result = await solver.solve_captcha(page, captcha_type=captcha_type)
                if result:
                    logger.info(
                        "playwright-captcha solved %s challenge", captcha_type.value,
                    )
                    return True
            except Exception as e:
                logger.warning(
                    "playwright-captcha %s failed: %s", captcha_type.value, e,
                )
                continue

        await solver.cleanup()
        return False
    except ImportError:
        logger.debug("playwright-captcha not installed — skipping")
        return False
    except Exception as e:
        logger.warning("playwright-captcha error: %s", e)
        return False


def vnc_click_target(
    *,
    win_x: int,
    win_y: int,
    page_left: float,
    page_top: float,
    chrome_h: int,
    dpr: float,
) -> tuple[int, int]:
    """Map a CSS-pixel page coordinate to a PHYSICAL screen coordinate.

    Two different spaces meet here, and mixing them is silent:

    * ``win_x``/``win_y`` come from ``xdotool getwindowgeometry`` — PHYSICAL
      screen pixels, the space VNC input is delivered in.
    * ``page_left``/``page_top`` come from ``getBoundingClientRect()``, and
      ``chrome_h`` from ``outerHeight - innerHeight`` — both CSS pixels.

    Those are the same number only when ``devicePixelRatio == 1``. Anywhere
    else the click lands short of the target by the scale factor, with no
    error — at dpr 1.25 a control 800 CSS-px down the page is clicked 200
    physical pixels high.

    This is pure so the scaled cases can be tested: the display this runs on
    is dpr 1.0, so the bug is dormant here and CANNOT be exercised end to end.
    Note the caller already spoofs window metrics for anti-detection, and
    ``devicePixelRatio`` is itself a common fingerprinting vector, so a dpr
    other than 1.0 is not hypothetical.
    """
    scale = dpr if dpr and dpr > 0 else 1.0
    click_x = win_x + int(page_left * scale)
    click_y = win_y + int((chrome_h + page_top) * scale)
    return click_x, click_y


async def _kill_and_reap(proc) -> None:
    """Kill a subprocess and collect it.

    ``asyncio.wait_for`` cancels the WAIT, never the child. MEASURED: a
    process whose ``communicate()`` was cancelled by ``wait_for`` is still
    running afterwards, with ``returncode is None``. Every timeout path that
    does not do this leaks the process for as long as it chooses to run —
    which, for a probe against a wedged X server, is unbounded.
    """
    try:
        proc.kill()
    except ProcessLookupError:
        return  # already gone; nothing to reap
    with contextlib.suppress(Exception):
        await proc.wait()


async def _read_pointer_position(
    *, timeout_s: float = _POINTER_PROBE_TIMEOUT_S,
) -> tuple[int, int] | None:
    """Read the X pointer's ACTUAL position, or ``None`` if it cannot be read.

    Best-effort by contract: every measurement failure returns ``None`` rather
    than raising, because a click must not be blocked by an unavailable
    measurement. Cancellation is not a measurement failure — the caller is
    gone — so it reaps the child and propagates. It is still LOGGED: an absent
    readback must never read as a clean one. The ``OSError`` catch is
    load-bearing beyond tidiness: a missing ``xdotool`` raises
    ``FileNotFoundError`` here, and the caller's outer handler for that
    exception reports a missing ``vncdo`` and abandons the click.
    """
    try:
        probe = await asyncio.create_subprocess_exec(
            "xdotool", "getmouselocation", "--shell",
            env={**os.environ, "DISPLAY": _VNC_DISPLAY},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as exc:
        _ts_log.info("VNC: pointer readback unavailable (%s)", type(exc).__name__)
        return None

    try:
        probe_out, _ = await asyncio.wait_for(probe.communicate(), timeout=timeout_s)
    except asyncio.CancelledError:
        # MEASURED: an outer cancellation reaches NEITHER handler below and
        # leaves the child running (returncode None, pid alive). Not an exotic
        # path — browser_navigate cancels this whole call at its 300s ceiling,
        # and a wedged X server is both what holds the probe open and what
        # makes that ceiling get reached.
        await _kill_and_reap(probe)
        raise
    except (TimeoutError, OSError) as exc:
        await _kill_and_reap(probe)
        _ts_log.info("VNC: pointer readback unavailable (%s)", type(exc).__name__)
        return None

    try:
        probe_vals = dict(
            line.split("=", 1)
            for line in probe_out.decode().splitlines()
            if "=" in line
        )
        return int(probe_vals["X"]), int(probe_vals["Y"])
    except (KeyError, ValueError, UnicodeDecodeError) as exc:
        _ts_log.info("VNC: pointer readback unavailable (%s)", type(exc).__name__)
        return None


async def _vnc_click_turnstile(page) -> bool:
    """:func:`_vnc_click_now`, unless a card payment runs (it would aim at the
    active X window, which can be the payment window); a payment cannot start
    while it clicks."""
    with payment_context.try_x_input() as ok:
        return ok and await _vnc_click_now(page)


async def _vnc_click_now(page) -> bool:
    """Click the Turnstile checkbox via VNC trusted input (fallback).

    Uses vncdotool to send a mouse click through the VNC protocol, producing
    real X11 input events with network-realistic timing that passes
    Cloudflare's synthetic event fingerprinting (XTest, CDP are detected).

    Returns True if the click was sent (caller must poll for token afterward).
    """
    try:
        # Calculate screen coordinates from browser position + iframe rect.
        # Uses JS to get the browser's own screen offset and chrome height,
        # avoiding fragile hardcoded pixel offsets.
        # Get REAL window position from xdotool (not spoofed JS screenX/screenY).
        # Camoufox's BrowserForge randomizes window.screenX/screenY for
        # anti-fingerprinting, making JS-based coordinates useless for VNC.
        try:
            xdo = await asyncio.create_subprocess_exec(
                "xdotool", "getactivewindow", "getwindowgeometry",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "DISPLAY": _VNC_DISPLAY},
            )
            try:
                xdo_out, _ = await asyncio.wait_for(xdo.communicate(), timeout=3)
            except (asyncio.CancelledError, TimeoutError):
                # Same leak as the pointer probe below: the wait is cancelled,
                # the process is not. Reap it, then re-raise — a timeout falls
                # through to the (0,0) default via the enclosing
                # ``except Exception``, a cancellation propagates straight past
                # it (CancelledError is a BaseException).
                await _kill_and_reap(xdo)
                raise
            xdo_text = xdo_out.decode()
            # Parse "Position: X,Y (screen: 0)\n  Geometry: WxH"
            import re
            pos_match = re.search(r"Position:\s*(\d+),(\d+)", xdo_text)
            if pos_match:
                win_x, win_y = int(pos_match.group(1)), int(pos_match.group(2))
            else:
                win_x, win_y = 0, 0
        except Exception:
            win_x, win_y = 0, 0
            logger.debug("xdotool failed — using (0,0) for window position")

        # Get element position from page coordinates (these are NOT spoofed).
        # Try multiple selectors — same set used in _click_turnstile_widget().
        page_coords = await page.evaluate("""() => {
            const iframe = document.querySelector(
                'iframe[src*="challenges.cloudflare"]'
            );
            if (iframe) {
                const rect = iframe.getBoundingClientRect();
                return { left: rect.left + 28, top: rect.top + rect.height / 2,
                         matched: 'iframe' };
            }
            const selectors = [
                '.cf-turnstile', '#turnstile-wrapper',
                '[style*="display: grid"]', '#cf-challenge-running',
            ];
            for (const sel of selectors) {
                const el = document.querySelector(sel);
                if (el) {
                    const rect = el.getBoundingClientRect();
                    return { left: rect.left + 20, top: rect.top + rect.height / 2,
                             matched: sel };
                }
            }
            const input = document.querySelector('input[name="cf-turnstile-response"]');
            if (input) {
                const parent = input.closest('.cf-turnstile') || input.parentElement;
                if (parent) {
                    const rect = parent.getBoundingClientRect();
                    return { left: rect.left + 20, top: rect.top + rect.height / 2,
                             matched: 'cf-turnstile-response parent' };
                }
            }
            return null;
        }""")
        if page_coords is None:
            _ts_log.info("VNC: no element found by any JS selector")
            logger.warning(
                "VNC click: no element found by any selector — "
                "cannot determine click coordinates"
            )
            return False

        # Measure chrome height dynamically instead of hardcoding.
        # BrowserForge spoofs outerHeight/innerHeight but the DIFFERENCE
        # (chrome height) should be preserved since both get the same offset.
        try:
            dims = await page.evaluate("""() => ({
                innerH: window.innerHeight,
                outerH: window.outerHeight,
                dpr: window.devicePixelRatio,
            })""")
            chrome_h = max(0, dims["outerH"] - dims["innerH"])
            dpr = dims.get("dpr", 1.0)
            _ts_log.info(
                "VNC: chrome_h=%d (outer=%d - inner=%d) dpr=%.2f",
                chrome_h, dims["outerH"], dims["innerH"], dpr,
            )
            # If chrome_h is unreasonable (BrowserForge mangled it), fall back
            if chrome_h > 200 or chrome_h < 0:
                _ts_log.info("VNC: chrome_h=%d unreasonable, falling back to 34", chrome_h)
                chrome_h = 34
        except Exception:
            chrome_h = 34
            dpr = 1.0
            _ts_log.info("VNC: chrome_h measurement failed, using default 34")

        click_x, click_y = vnc_click_target(
            win_x=win_x, win_y=win_y,
            page_left=page_coords["left"], page_top=page_coords["top"],
            chrome_h=chrome_h, dpr=dpr,
        )

        _ts_log.info(
            "VNC TARGETING: (%d, %d) matched='%s' "
            "win=(%d,%d) chrome=%d page=(%.1f,%.1f)",
            click_x, click_y, page_coords.get("matched", "?"),
            win_x, win_y, chrome_h,
            page_coords["left"], page_coords["top"],
        )
        logger.info(
            "VNC click: targeting (%d, %d) — matched '%s', "
            "win=(%d,%d) chrome=%d page=(%.0f,%.0f)",
            click_x, click_y, page_coords.get("matched", "?"),
            win_x, win_y, chrome_h,
            page_coords["left"], page_coords["top"],
        )

        await asyncio.sleep(random.uniform(0.5, 1.5))

        # VNC move — separate from click (combined calls timeout).
        # Display-number notation: 127.0.0.1:99 = port 5999.
        move_proc = await asyncio.create_subprocess_exec(
            "vncdo", "-s", _VNC_SERVER, "-p", _VNC_PASSWORD,
            "move", str(click_x), str(click_y),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, move_err = await asyncio.wait_for(
                move_proc.communicate(), timeout=8,
            )
        except TimeoutError:
            move_proc.kill()
            logger.warning("VNC move timed out")
            return False
        if move_proc.returncode != 0:
            err_text = move_err.decode()[:200]
            logger.warning("VNC move failed (rc=%d): %s", move_proc.returncode, err_text)
            if "Connection refused" in err_text or "Connection was refused" in err_text:
                global _vnc_verified
                _vnc_verified = False
            return False

        await asyncio.sleep(random.uniform(0.2, 0.5))

        # WHERE DID THE POINTER ACTUALLY GO? Read it back before clicking.
        #
        # Be precise about what this can and cannot catch, because the two are
        # easy to conflate. It compares the pointer against the coordinate we
        # ASKED FOR, so it detects a DELIVERY failure: a `vncdo move` that
        # reported success and did nothing, a server that clamped the position,
        # a pointer grabbed by something else.
        #
        # It CANNOT detect a wrong coordinate. If the computation above picked
        # the wrong pixel — a coordinate-space mismatch, a window that moved
        # after it was measured, a spoofed dpr — the move delivers the pointer
        # to exactly that wrong pixel and drift is ZERO. Reading the position
        # answers "did the pointer go where we said", never "was where we said
        # correct"; only hit-testing what is under the pointer would answer
        # that, and this path has no element handle to test against.
        #
        # It still earns its place: without it the log records only intent, and
        # a click on the wrong thing is exactly the failure that needs a
        # forensic trail afterwards. The dpr is logged alongside so the
        # coordinate can be recomputed later from the record.
        #
        # Best-effort: a readback failure must not block the click, but it IS
        # reported rather than swallowed, so "unknown" never reads as "fine".
        pointer = await _read_pointer_position()

        if pointer is None:
            _ts_log.info(
                "VNC LANDED: unknown — pointer readback failed; "
                "intended=(%d,%d)", click_x, click_y,
            )
        else:
            actual_x, actual_y = pointer
            drift = abs(actual_x - click_x) + abs(actual_y - click_y)
            _ts_log.info(
                "VNC LANDED: (%d,%d) intended=(%d,%d) drift=%d dpr=%.2f",
                actual_x, actual_y, click_x, click_y, drift, dpr,
            )
            if drift > _POINTER_DRIFT_TOLERANCE_PX:
                # Loud, because the pointer is NOT where we put it — the click
                # about to be sent lands somewhere we never chose. That is a
                # different failure from aiming wrong, and it would otherwise
                # look like an ordinary miss.
                logger.warning(
                    "VNC pointer drift %dpx: intended=(%d,%d) actual=(%d,%d) "
                    "dpr=%.2f — clicking anyway, but the pointer is not where "
                    "it was placed",
                    drift, click_x, click_y, actual_x, actual_y, dpr,
                )

        # VNC click at current position
        click_proc = await asyncio.create_subprocess_exec(
            "vncdo", "-s", _VNC_SERVER, "-p", _VNC_PASSWORD,
            "click", "1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, click_err = await asyncio.wait_for(
                click_proc.communicate(), timeout=8,
            )
        except TimeoutError:
            click_proc.kill()
            logger.warning("VNC click timed out")
            return False
        if click_proc.returncode != 0:
            err_text = click_err.decode()[:200]
            logger.warning("VNC click failed (rc=%d): %s", click_proc.returncode, err_text)
            return False

        logger.info("VNC click sent at (%d, %d)", click_x, click_y)
        return True

    except FileNotFoundError:
        logger.warning(
            "VNC Turnstile click: vncdo binary not found — "
            "install vncdotool: pip install vncdotool"
        )
        return False
    except Exception as e:
        logger.warning("VNC Turnstile click failed: %s", e, exc_info=True)
        return False


async def _detect_interstitial(page, response=None) -> bool:
    """Detect a BLOCKING Cloudflare interstitial (not an embedded widget).

    True only on interstitial evidence: the ``cf-mitigated`` response header
    (Cloudflare's canonical challenge-response marker, language-independent),
    full-page challenge chrome (``#cf-challenge-running`` etc.), or a "just a
    moment" / "ddos-guard" title. A page that merely embeds a Turnstile widget
    on already-loaded content is NOT an interstitial — see _detect_widget.
    """
    # Strongest signal: CF tags challenge responses with cf-mitigated. Best-effort
    # (Camoufox proxying could hide it — the DOM/title checks below are the backstop).
    if response is not None:
        try:
            if response.headers.get("cf-mitigated"):
                return True
        except Exception:
            pass  # header access is best-effort

    # Full-page challenge chrome (fastest DOM signal).
    for selector in _INTERSTITIAL_SELECTORS:
        if await page.query_selector(selector) is not None:
            return True

    # Interstitial title (English / DDoS-Guard; cf-mitigated is the i18n backstop).
    title = (await page.title()).lower()
    return any(ct in title for ct in _CHALLENGE_TITLES)


async def _detect_widget(page) -> bool:
    """Detect an embedded Cloudflare Turnstile widget (non-blocking)."""
    for selector in _WIDGET_SELECTORS:
        if await page.query_selector(selector) is not None:
            return True
    return False


async def _challenge_present(page) -> bool:
    """Secondary "is a challenge still on the page?" check.

    True if a blocking interstitial OR an embedded Turnstile widget is still
    present. Used by the in-ladder "challenge gone?" gates so a still-unsolved
    widget (chrome dismissed, non-English title, no token yet) is NOT mistaken
    for a resolved challenge. The token poll remains the primary success signal;
    this only guards the DOM-based early-exit.
    """
    return await _detect_interstitial(page) or await _detect_widget(page)


async def _wait_for_turnstile(page, response=None, timeout_ms: int = 15000) -> dict | None:
    """Detect and handle a Cloudflare challenge (Turnstile or managed).

    ``response`` is the ``page.goto`` Response when available; its ``cf-mitigated``
    header is the strongest (language-independent) interstitial signal. Only a
    real interstitial runs the full ladder below. A page that merely EMBEDS a
    Turnstile widget (no interstitial) gets a short auto-resolve grace poll and
    returns ``{"status": "embedded"}`` with no VNC/Telegram escalation.

    Phase 1 (auto-resolve): Polls for ``timeout_ms`` for automatic resolution.

    Phase 2 (VNC click): Sends real mouse clicks through VNC during the
    checkbox window.  If VNC fails (connection refused), repairs VNC infra
    and retries.  Up to 3 rounds of: wait-for-checkbox → click → poll.

    Phase 3 (reload + retry): Reloads the page (triggers different challenge
    variant) then repeats VNC click.

    No human escalation — Genesis handles this itself.

    Returns None if neither an interstitial nor a widget is present, else a
    status dict (``resolved`` / ``embedded`` / ``blocked``).
    """
    try:
        # Brief delay for SPA-injected widgets to load
        await asyncio.sleep(0.8)

        _ts_log.info("_wait_for_turnstile called — checking for challenge")
        _ts_log.info("Page URL: %s | Title: %s", page.url, await page.title())

        if not await _detect_interstitial(page, response):
            # No blocking interstitial. A page that merely EMBEDS a Turnstile
            # widget (login/signup forms) is not a challenge: give it only a
            # brief auto-resolve grace poll (in case it is a fast auto-solving
            # variant), then return WITHOUT the VNC ladder or Telegram alert.
            if await _detect_widget(page):
                _ts_log.info("Widget present, no interstitial — short grace poll")
                if await _poll_turnstile_token(page, timeout_ms / 1000, 1.0):
                    _ts_log.info("RESOLVED: auto (embedded widget)")
                    return {"status": "resolved", "method": "auto"}
                _ts_log.info("Embedded widget only — not a blocking challenge")
                return {"status": "embedded", "method": "widget_no_interstitial"}
            _ts_log.info("No interstitial and no widget — no challenge found")
            return None

        _ts_log.info("=== CHALLENGE DETECTED — starting resolution ===")
        _ts_log.info("Page title: %s", await page.title())
        _ts_log.info("Page URL: %s", page.url)
        logger.info("Cloudflare challenge detected — waiting for auto-resolve")

        # Track whether we ever actually observed the challenge in the DOM. A
        # header-only detection (cf-mitigated with no chrome/widget that never
        # renders) must NOT be treated as "gone" by the DOM-based gates below —
        # that would falsely report resolved; it runs the ladder to a blocked
        # result instead. A challenge we DID see and then watched disappear
        # (e.g. a redirect interstitial) is a genuine resolution.
        saw_challenge_dom = await _challenge_present(page)

        async def _challenge_gone() -> bool:
            nonlocal saw_challenge_dom
            if await _challenge_present(page):
                saw_challenge_dom = True
                return False
            return saw_challenge_dom

        # Phase 1: auto-resolve (3-5s for trusted browsers, 15s max)
        _ts_log.info("PHASE 1: auto-resolve (%.0fs)", timeout_ms / 1000)
        if await _poll_turnstile_token(page, timeout_ms / 1000, 1.0):
            _ts_log.info("RESOLVED: auto")
            logger.info("Challenge auto-resolved")
            await asyncio.sleep(random.uniform(1.0, 3.0))
            return {"status": "resolved", "method": "auto"}

        # Phase 1.5: Widget click (primary — no VNC needed)
        _ts_log.info("PHASE 1.5: widget click")
        logger.info("Trying Turnstile widget click")
        for click_attempt in range(1, 4):
            _ts_log.info("Widget click attempt %d/3", click_attempt)
            if await _click_turnstile_widget(page):
                if await _poll_turnstile_token(page, 10, 1.0):
                    _ts_log.info("RESOLVED: widget_click (attempt %d)", click_attempt)
                    logger.info("Challenge resolved via widget click (attempt %d)", click_attempt)
                    return {"status": "resolved", "method": "iframe_click"}
                if await _challenge_gone():
                    _ts_log.info("RESOLVED: widget_click (challenge gone)")
                    return {"status": "resolved", "method": "iframe_click"}
                _ts_log.info("Widget click %d: sent but not resolved", click_attempt)
                logger.info("Widget click %d sent but not yet resolved", click_attempt)
                await asyncio.sleep(random.uniform(2, 4))
            else:
                _ts_log.info("Widget click: no target found, breaking")
                break  # No widget found — skip remaining attempts

        # Phase 1.75: playwright-captcha (Shadow DOM traversal — secondary)
        _ts_log.info("PHASE 1.75: playwright-captcha")
        logger.info("Trying playwright-captcha Shadow DOM solver")
        if await _solve_with_playwright_captcha(page):
            if await _poll_turnstile_token(page, 10, 1.0):
                _ts_log.info("RESOLVED: playwright_captcha")
                logger.info("Challenge resolved via playwright-captcha")
                return {"status": "resolved", "method": "playwright_captcha"}
            if await _challenge_gone():
                _ts_log.info("RESOLVED: playwright_captcha (challenge gone)")
                return {"status": "resolved", "method": "playwright_captcha"}

        # Phases 2-3 click on the shared display, where a payment window may be.
        if payment_context.in_flight():
            return {"status": "blocked", "reason": "payment_in_flight"}

        # Phase 2: VNC click — last resort fallback
        _ts_log.info("PHASE 2: VNC click fallback")
        logger.warning(
            "Iframe + playwright-captcha failed — falling back to VNC click",
        )
        vnc_failed_count = 0
        for attempt in range(1, 4):  # up to 3 attempts
            # Brief wait for checkbox to appear (spinner → checkbox cycle)
            for _ in range(5):  # poll every 2s for up to 10s
                if await _poll_turnstile_token(page, 1, 0.5):
                    logger.info(
                        "Challenge resolved during wait (attempt %d)", attempt,
                    )
                    await asyncio.sleep(random.uniform(1.0, 3.0))
                    return {"status": "resolved", "method": "auto_delayed"}

                if await _challenge_gone():
                    logger.info("Challenge page gone — resolved")
                    return {"status": "resolved", "method": "external"}

                await asyncio.sleep(2)

            # Attempt VNC click
            click_ok = await _vnc_click_turnstile(page)
            if click_ok:
                vnc_failed_count = 0  # reset on success
                if await _poll_turnstile_token(page, 15, 1.0):
                    logger.info(
                        "Challenge resolved via VNC click (attempt %d)",
                        attempt,
                    )
                    await asyncio.sleep(random.uniform(1.0, 3.0))
                    return {"status": "resolved", "method": "vnc_click"}
                logger.info(
                    "VNC click %d sent but challenge not yet resolved",
                    attempt,
                )
            else:
                if payment_context.in_flight():  # stood down, not a VNC fault
                    return {"status": "blocked", "reason": "payment_in_flight"}
                vnc_failed_count += 1
                logger.warning(
                    "VNC click attempt %d failed — repairing VNC infra",
                    attempt,
                )
                # Self-repair: reset VNC verified flag and re-ensure
                global _vnc_verified
                _vnc_verified = False
                await _ensure_vnc()
                if vnc_failed_count >= 2:
                    # VNC is persistently broken — skip to reload
                    logger.warning("VNC persistently failing — skipping to reload")
                    break

        # Phase 3: Reload and retry with fresh VNC clicks
        logger.info("Trying page reload to trigger different challenge variant")
        try:
            await page.reload(wait_until="domcontentloaded", timeout=15000)
            await asyncio.sleep(2)
            if await _poll_turnstile_token(page, 15, 1.0):
                logger.info("Challenge resolved after reload")
                return {"status": "resolved", "method": "reload"}

            # Post-reload VNC click attempts
            for attempt in range(1, 3):
                await asyncio.sleep(5)  # let new challenge render
                if (
                    await _vnc_click_turnstile(page)
                    and await _poll_turnstile_token(page, 15, 1.0)
                ):
                    logger.info(
                        "Challenge resolved via VNC click after reload "
                        "(attempt %d)", attempt,
                    )
                    return {"status": "resolved", "method": "vnc_click_reload"}
        except Exception:
            logger.debug("Reload failed", exc_info=True)

        # Final: send a Telegram notification but keep the result as blocked
        # so the caller knows the challenge was not resolved.
        logger.warning("Challenge NOT resolved after all attempts")
        await _send_turnstile_alert(page.url)
        return {"status": "blocked", "method": "timeout"}
    except Exception as e:
        _ts_log.info(
            "OUTER EXCEPTION in _wait_for_turnstile: %s: %s", type(e).__name__, e,
        )
        logger.warning("Challenge detection error: %s: %s", type(e).__name__, e)
        return None


# Tool implementations (testable without FastMCP)
# ---------------------------------------------------------------------------


@_redacted
async def _impl_browser_navigate(
    url: str,
    stealth: bool = True,
    remote: bool = False,
    cdp_url: str | None = None,
    tinyfish: bool = False,
) -> dict:
    """Navigate to a URL and return the page snapshot."""
    global _remote_last_url
    _ts_log.info("browser_navigate called: url=%s stealth=%s remote=%s tinyfish=%s", url, stealth, remote, tinyfish)

    if tinyfish and remote:
        return {"error": "Cannot use tinyfish and remote simultaneously — pick one."}
    # The layer this call uses, not the one it leaves: an abandoned layer's
    # idle clock keeps running. After the check above, so a rejected call
    # keeps no layer (a paid TinyFish session above all) alive. It is also the
    # layer the result reports: the global active page can move to another
    # layer while this call's goto runs (an overlapping navigate).
    layer = _requested_layer(stealth, remote, tinyfish)
    _touch(layer)

    # No timing switch for remote CDP: _human_delay already uses collaborate
    # timing (0.5-2 s) whenever the remote page is active, whatever
    # _collaborate_mode says. Switching the flag on here only made fast timing
    # stick to later Camoufox work (and survive a failed remote connect).

    try:
        page, is_new_tinyfish = await _get_page(
            stealth, remote=remote, cdp_url=cdp_url,
            tinyfish=tinyfish, tinyfish_url=url if tinyfish else None,
        )
    except ConnectionError as e:
        return {"error": str(e)}
    except engine.CamoufoxNotReady as e:
        # The guard before the resolver already refused stale modules, so this
        # lead appears only when pip ran during the resolver call itself; then
        # restarting comes first, as for any import error.
        changed = packages.packages_changed_message(
            packages.stale_loaded_modules(_layer_dists(BrowserLayer.CAMOUFOX))
        )
        lead = f"{changed} " if changed else ""
        return {"error": f"{lead}Camoufox is not ready: {e}"}
    except chromium.ChromiumNotReady as e:
        return {"error": f"Chromium is not ready: {e}"}
    except packages.BrowserPackagesChanged as e:
        return {"error": str(e)}
    except payment_context.PaymentInFlight:
        return {"error": card_fill.TEXTS["payment_in_flight"], "code": "payment_in_flight"}
    except PatchrightBroken as e:
        # Restarting comes first when a package changed under this session, as for
        # any import error; otherwise the message is patchright's own repair.
        dists = _layer_dists(BrowserLayer.CHROMIUM)
        if packages.packages_changed_message(packages.stale_loaded_modules(dists)):
            return {"error": packages.import_error_message(e, dists)}
        return {"error": str(e)}
    except ImportError as e:
        return {"error": packages.import_error_message(e, _layer_dists(layer))}

    try:
        # Skip goto only when TinyFish session was JUST created with this URL
        # (it already navigated on creation). Subsequent navigations must goto.
        skip_goto = is_new_tinyfish and url
        response = None
        if not skip_goto:
            _ts_log.info("page.goto starting: %s", url)
            response = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            _ts_log.info("page.goto completed — title: %s", await page.title())

        # Challenge detection for local browsers (Camoufox + Chromium).
        # Skip for TinyFish (cloud browser, clean IP) and remote CDP
        # (user watching their own screen — they can handle challenges).
        turnstile_result = None
        if not tinyfish and not remote:
            _ts_log.info("calling _wait_for_turnstile")
            turnstile_result = await _wait_for_turnstile(page, response=response)
            _ts_log.info("_wait_for_turnstile returned: %s", turnstile_result)

        # Track URL for drift detection on remote sessions
        if remote:
            _remote_last_url = page.url

        snapshot = await _snapshot_page(page)
        result = {
            "url": page.url,
            "title": await page.title(),
            "snapshot": snapshot,
            "layer": layer.value,
        }
        if turnstile_result:
            result["turnstile"] = turnstile_result
            if turnstile_result["status"] == "blocked":
                result["warning"] = (
                    "Cloudflare Turnstile challenge did not resolve. "
                    "A Telegram alert was sent. Check VNC if you can still assist."
                )
        return result
    except Exception as e:
        if remote and not _remote_browser_connected():
            return {
                "error": (
                    "Remote Chrome disconnected during navigation. "
                    "The user may have closed Chrome or the machine went to sleep. "
                    "Ask the user to restart Chrome with --remote-debugging-port=9222, "
                    "then retry."
                ),
                "url": url,
            }
        logger.error("browser_navigate failed: %s", e, exc_info=True)
        return {"error": str(e), "url": url}


# A click that opens a new tab or popup is followed: the tools switch to it.
# Playwright emits the page's "popup" event only once the new tab's FIRST
# RESPONSE has arrived, so the wait has to cover that. MEASURED 2026-10-05 on
# a newer browser stack than the pinned minimums (Camoufox 156 / Playwright
# 1.62 / patchright 1.62.3), served over local HTTP, seconds from click to event:
#   window.open (no noopener): Camoufox 0.06-0.11, patchright 0.016, CDP ~0
#   target=_blank link:        Camoufox 3.1, 3.1, 7.8 (first window of a fresh
#                              profile); patchright 0.03; CDP ~0
#   _blank to a 2 s server:    Camoufox 2.4-3.1, patchright 1.97, CDP 2.01
# A noopener tab in Firefox opens in a new content process, hence the seconds.
# Waiting 10 s after EVERY click would be the price of catching those, so the
# long wait applies only to a click whose target DECLARES a new tab (a link,
# area or form with a non-self target, its own or the document's <base
# target>; see _OPENS_NEW_TAB_JS). Every other click waits up to 1 s (from the
# click's return; the 0.3 s navigation settle runs inside it), which covers a
# script's window.open answering within about a second. A tab whose first
# response comes later than its window is not followed: the result has no
# new_page and the tools stay on the original.
# Tab followed by a click -> (the page that opened it, its remote target id,
# its URL at the time, the layer). Lets a close walk back to the nearest live
# ancestor; a layer's cleanup drops that layer's entries (_forget_layer).
_opened_by: dict = {}

_NEW_TAB_WAIT_S: float = 1.0
_NOT_FOLLOWED_LAYER_MOVED = "not followed: the browser layer changed during the click"
_NEW_TAB_DECLARED_WAIT_S: float = 10.0

# True when clicking ``e`` opens a new browsing context by declaration: a link
# or area with a target other than the current one, or a submit control whose
# form (or its own formtarget) names one. With no target of its own, a link or
# form takes the document's first <base target> (HTML Standard, "the base
# element"). _parent/_top are the current tab on a top-level page. A named
# target already in use here (this window's name, or an iframe/frame of this
# document) navigates that and opens nothing; a name held by ANOTHER existing
# window, or by a frame of another document, cannot be seen from here, so it
# still counts: the cost is the longer wait, never a wrongly driven page.
_OPENS_NEW_TAB_JS = """
(e) => {
  const own = (v) => {
    if (!v) return false;
    const k = v.trim().toLowerCase();
    if (['_self', '_parent', '_top'].includes(k)) return false;
    if (k === '_blank') return true;
    const doc = e.ownerDocument;
    if (doc.defaultView && doc.defaultView.name === v) return false;
    return !Array.from(doc.querySelectorAll('iframe[name], frame[name]'))
      .some((f) => f.getAttribute('name') === v);
  };
  const base = () => {
    const b = e.ownerDocument.querySelector('base[target]');
    return b ? b.getAttribute('target') : null;
  };
  const target = (el, attr) => (el.hasAttribute(attr) ? el.getAttribute(attr) : base());
  const link = e.closest('a[href], area[href]');
  if (link && own(target(link, 'target'))) return true;
  // Only a SUBMIT control sends its form: a text field, checkbox or
  // type=button inside a target=_blank form opens nothing.
  const ctl = e.closest('button, input');
  // The IDL type applies the defaults: a button with no or an invalid type
  // is a submit button.
  const submits = ctl && ['submit', 'image'].includes((ctl.type || '').toLowerCase());
  if (submits && ctl.form) {
    const t = ctl.hasAttribute('formtarget')
      ? ctl.getAttribute('formtarget') : target(ctl.form, 'target');
    if (own(t)) return true;
  }
  return false;
}
"""


async def _declares_new_tab(page, selector: str) -> bool:
    """Whether the click target declares a new tab (see _OPENS_NEW_TAB_JS).
    Best effort: an unreadable target counts as not declaring one."""
    try:
        return bool(
            await asyncio.wait_for(
                page.locator(selector).first.evaluate(_OPENS_NEW_TAB_JS), timeout=2.0,
            )
        )
    except Exception:
        logger.debug("new-tab classifier failed for %s", selector, exc_info=True)
        return False


def _set_layer_page(layer: BrowserLayer, page) -> None:
    global _stealth_page, _page, _remote_page, _tinyfish_page
    if layer is BrowserLayer.CAMOUFOX:
        _stealth_page = page
    elif layer is BrowserLayer.CHROMIUM:
        _page = page
    elif layer is BrowserLayer.REMOTE_CDP:
        _remote_page = page
    else:
        _tinyfish_page = page


# One action at a time per page for every tool that acts on the page (click,
# fill, upload, key press, run_js; fill's focus click can open a tab too): a
# click's tab watch, held from its click to its follow, must not see a tab
# another action opened. The tools exempt from it, each with its reason, are
# _PAGE_ACTION_EXEMPT in tests/test_mcp/test_browser_tools.py. A tab the page opens on its own in that
# window still can be (the comment above _opened_by), and so can one from a
# browser_navigate of the same page, which does not take this lock.
_page_action_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


# How long a tool waits for the page's previous action. 10 s keeps the wait,
# plus a key press or a click's own work, inside its 30 s / 60 s tool timeout,
# whose expiry would reset the active page under the action holding the lock.
_PAGE_ACTION_WAIT_S: float = 10.0
_PAGE_BUSY = {
    "error": "Another click, fill, upload, key press or script is still running "
    "on this page; nothing was sent. Retry once it returns."
}
_PAGE_MOVED = {
    "error": "The tools are no longer on the page this call was for (a click followed "
    "a new tab, a navigate, or a reset); nothing was sent. Call browser_snapshot first."
}


@contextlib.asynccontextmanager
async def _page_action(page):
    """Yield None, holding ``page``'s action lock, or the error result when
    the caller must not act: the page stayed busy for _PAGE_ACTION_WAIT_S
    (nothing held), or the tools are no longer on it (a click ahead followed a
    new tab, a navigate, a reset), so acting would hit a page they no longer
    drive."""
    lock = _page_action_locks.get(page)
    if lock is None:
        lock = _page_action_locks[page] = asyncio.Lock()
    try:
        await asyncio.wait_for(lock.acquire(), timeout=_PAGE_ACTION_WAIT_S)
    except TimeoutError:
        yield dict(_PAGE_BUSY)
        return
    try:
        yield None if page is _active_page else dict(_PAGE_MOVED)
    finally:
        lock.release()


def _on_followed_tab_closed(layer: BrowserLayer, remote_url: str | None, new) -> None:
    """``new``, a tab a click followed, closed: if its layer still drives it,
    go back to the nearest live tab that opened it (see _follow_new_page)."""
    global _active_page, _remote_last_url
    if _layer_page(layer) is not new:
        return  # not driven (never followed, or already moved on); keep the chain
    cur, restore = new, None
    while cur in _opened_by:
        prev, prev_target_id, prev_url, _ = _opened_by.pop(cur)
        if _is_page_alive(prev):
            restore = (prev, prev_target_id, prev_url)
            break
        cur = prev
    if restore is None:
        # No live ancestor: stop driving the closed tab rather than leave
        # every later tool call failing on it. _remote_openers is left as it
        # is: a dropped CDP connection closes every page object, the opener's
        # first, and a reconnect then finds the tabs that are really still
        # open by their ids.
        _set_layer_page(layer, None)
        if _active_page is new:
            _active_page = None
        logger.info("New tab closed and no tab that opened it is left — %s drives no page", layer.value)
        return
    prev, prev_target_id, prev_url = restore
    _set_layer_page(layer, prev)
    if layer is BrowserLayer.REMOTE_CDP:
        chain = _remote_openers.get(remote_url, [])
        if prev_target_id is None:
            _remote_target_ids.pop(remote_url, None)
            _remote_openers.pop(remote_url, None)
        else:
            _remote_target_ids[remote_url] = prev_target_id
            # Its own openers are the ones before it.
            _remote_openers[remote_url] = chain[: chain.index(prev_target_id)] if prev_target_id in chain else []
        # The restored tab's drift baseline: if it changed while the popup
        # was open, the next action gets the drift advisory.
        _remote_last_url = prev_url
    if _active_page is new:
        _active_page = prev
    logger.info("New tab closed — %s is back on the tab that opened it", layer.value)


async def _follow_new_page(old, new) -> str | None:
    """Make ``new`` (a tab or popup a click on ``old`` opened) the page its
    layer drives, and the active page. ``old`` is never closed.

    Remote CDP: the new tab becomes THE Genesis tab (its target id is the one
    a reconnect looks for), because the tools drive one tab per session and
    the drift guard, timing and health checks all key on _remote_page. The
    original tab stays open in the user's Chrome and is no longer driven. A
    new remote tab whose target id cannot be read is NOT followed: a reconnect
    could not find it again, and would return to the original instead. The
    openers' target ids are kept in _remote_openers for a reconnect.

    When ``new`` closes while its layer still drives it (a sign-in popup that
    closes itself), the layer goes back to the nearest live tab that opened it,
    or, if none is left, drives no page (the tools then say so, and the next
    browser_navigate on that layer starts afresh).

    Returns None once ``new`` is followed, else why it was not (a note for the
    click result).
    """
    global _active_page

    layer = _layer_of(old)
    if layer is None or payment_context.is_payment_page(new):
        return _NOT_FOLLOWED_LAYER_MOVED
    # The endpoint whose Genesis tab id the follow and a later close rewrite
    # (_remote_target_ids is keyed by CDP URL). While remote CDP drives ``old``
    # this is that connection's URL: a connect to another endpoint first cleans
    # this layer up, which drops its _opened_by entries (_forget_layer).
    remote_url = _remote_cdp_url if layer is BrowserLayer.REMOTE_CDP else None
    # Keep the map from growing with every popup: first point each entry past
    # its closed openers (a close walks through them to a live one), then drop
    # the entries of closed tabs, which nothing points at any more.
    for key in list(_opened_by):
        entry = _opened_by[key]
        while not _is_page_alive(entry[0]) and entry[0] in _opened_by:
            entry = _opened_by[entry[0]]
        _opened_by[key] = entry
    for gone in [p for p in _opened_by if not _is_page_alive(p)]:
        _opened_by.pop(gone, None)
    try:
        old_url = old.url
    except Exception:
        old_url = None
    # Who opened it, so a close can walk back to the nearest LIVE ancestor (a
    # popup that opened a popup, then both closed, returns to the original).
    _opened_by[new] = (old, _remote_target_ids.get(remote_url), old_url, layer)
    # BEFORE any await: a popup that closes itself during the target-id lookup
    # below must still find its close handler (measured: registered after the
    # await, a close 240-360 ms in was missed and the next reconnect opened a
    # second Genesis tab).
    new.once("close", lambda _p: _on_followed_tab_closed(layer, remote_url, new))
    new_target_id = await _cdp_target_id(new) if layer is BrowserLayer.REMOTE_CDP else None
    why = None
    if new.is_closed():
        why = "not followed: it closed again before the click returned"
    elif _layer_page(layer) is not old or _active_page is not old:
        # The click's layer moved on, or a navigate made another layer active:
        # the next tool would not act on the new tab, so the result must not
        # report it as followed.
        why = _NOT_FOLLOWED_LAYER_MOVED
    elif layer is BrowserLayer.REMOTE_CDP and new_target_id is None:
        why = "not followed: its tab could not be identified for a reconnect"
    if why is not None:
        _opened_by.pop(new, None)
        return why
    _set_layer_page(layer, new)
    if layer is BrowserLayer.REMOTE_CDP:
        opener_id = _remote_target_ids.get(remote_url)
        if opener_id is not None:
            _remote_openers.setdefault(remote_url, []).append(opener_id)
        _remote_target_ids[remote_url] = new_target_id
    _active_page = new
    logger.info("Click opened a new tab — %s now drives it: %s", layer.value, new.url)
    return None


# ---------------------------------------------------------------------------
# Relayed sessions never buy
# ---------------------------------------------------------------------------
# A session answering a same-owner peer that holds owner_relay acts on the
# owner's relayed request, and money needs the owner's own card tap. A click or
# a submitting key press on a control whose label reads as a purchase is refused
# there. It is best effort, and functionality comes first (owner, 2026-11-24): it
# refuses only on a positive match of the control's words, and allows whatever it
# cannot read. A script, a frame, a control with no readable label, a word outside
# the list, navigation to a purchase URL, or the remote web_agent (a fresh browser
# with no saved payment methods) is not caught.
_OWN = r"(?:(?:your|my|the|a|an)\s+)?"
_PURCHASE_WORDS = re.compile(
    r"\b(?:pay|pay\s+now|buy|buy\s+now|purchase(?!\s+history)|checkout|check\s*out(?!\s+(?:our|this|these|the|more|all))"
    r"|subscribe|donate|upgrade|order\s+now|book\s+now|reserve|request\s+to\s+book|place\s+" + _OWN + r"(?:order|bid)"
    r"|(?:submit|confirm|complete|finali[sz]e)\s+" + _OWN + r"(?:order|purchase|payment|booking)"
    r"|(?:make|send|process|submit)\s+(?:a\s+)?payment|authori[sz]e\s+payment"
    r"|start\s+" + _OWN + r"(?:free\s+trial|subscription|membership))\b",
    re.IGNORECASE,
)
_REFUSE_PURCHASE = (
    "Refused in a relayed session: this control looks like a purchase, and only the "
    "owner can buy. Prepare the purchase, stop here, and say what is ready."
)
_REFUSE_MISSING = (
    "Not clicked in a relayed session: the control did not appear within 10 seconds, "
    "so it could not be checked for a purchase. Retry once it is on the page."
)
_REFUSE_NEWLINE = (
    "Refused in a relayed session: a line break in this field would submit a form "
    "that reads as a purchase, and only the owner can buy."
)
# The words a control shows or announces, from itself, aria-labelledby, an image
# inside it and the button, link or label around it. A <slot> shows the light
# DOM text assigned to it, and a control in a shadow root with no text of its
# own is named by its host's aria-label or title (never the host's whole text,
# which for a component that wraps an app is the page's).
_LABEL_FN = r"""
// Every control a click or key press acts through. The label's own ancestor
// lookup, the click target's checks and the controls inside an exempt target
// all read this one list, so a role cannot be missing from one of them.
const CLICKABLE = 'button, a[href], [role=button], [role=link], [role=menuitem], '
  + 'input[type=submit], input[type=button], input[type=image]';
function label(n) {
  if (!n) return '';
  const words = (x) => {
    const out = [];
    const visit = (y) => {
      if (y.nodeType === Node.TEXT_NODE) { out.push(y.nodeValue); return; }
      const assigned = y.tagName === 'SLOT' ? y.assignedNodes({flatten: true}) : [];
      for (const c of assigned.length ? assigned : y.childNodes) visit(c);
    };
    visit(x);
    return out.join(' ');
  };
  const own = (x) => [words(x), x.value, x.getAttribute && x.getAttribute('aria-label'),
    x.getAttribute && x.getAttribute('title'), x.getAttribute && x.getAttribute('alt')]
    .filter((v) => typeof v === 'string' && v).join(' ');
  const of = (x) => {
    const parts = [own(x)];
    const ids = x.getAttribute && x.getAttribute('aria-labelledby');
    if (ids) for (const id of ids.split(/\s+/)) {
      const t = x.getRootNode().getElementById(id);
      if (t) parts.push(words(t));
    }
    if (x.querySelectorAll) for (const img of x.querySelectorAll('img[alt]')) parts.push(img.alt);
    // Its HTML labels (<label for>, or one wrapping it) name it too.
    if (x.labels) for (const l of x.labels) parts.push(words(l));
    return parts.join(' ');
  };
  // Every control around n names it, not only the nearest: a click on an inner
  // menu item also activates the button it sits in (owner, 2026-11-28). When n is
  // itself a control, each one around it gives only its name; when n is text or
  // an icon, the nearest is read whole and the ones further out by name. An
  // anchor with no href still frames its text, and a label names its control.
  // closest() stops at the shadow root, as the rest of this walk does.
  const named = (x) => {
    const parts = ['aria-label', 'title'].map((a) => x.getAttribute(a) || '');
    const ids = x.getAttribute('aria-labelledby');
    if (ids) for (const id of ids.split(/\s+/)) {
      const t = x.getRootNode().getElementById(id);
      if (t) parts.push(words(t));
    }
    return parts.join(' ');
  };
  const around = [];
  const sel = CLICKABLE + ', a, label';
  let whole = !(n.matches && n.matches(CLICKABLE));
  for (let x = n.closest && n.closest(sel); x; x = x.parentElement && x.parentElement.closest(sel)) {
    if (x === n) continue;
    around.push(whole ? of(x) : named(x));
    // A bare <a> or <label> frames text but is not the nearest control.
    if (x.matches(CLICKABLE)) whole = false;
  }
  const root = n.getRootNode && n.getRootNode();
  const mine = [of(n), ...around].join(' ');
  if (!(root && root.host)) return mine;
  // A control with no readable text of its own (an icon button) is named by its
  // host. An icon-font ligature (add_shopping_cart) is letters that name nothing:
  // one lowercase token, with an underscore or in an element whose class names
  // an icon font.
  const token = mine.trim();
  const ligature = /^[a-z0-9_]+$/.test(token) && (token.includes('_')
    || (n.querySelector && n.querySelector('[class*=icon], [class*=symbol]')));
  if (/[\p{L}\p{N}]/u.test(mine) && !ligature) return mine;
  return mine + ' ' + ['aria-label', 'title'].map((a) => root.host.getAttribute(a) || '').join(' ');
}
"""
# Roles a click or key picks or toggles with: none of them submits a form. A
# plain menuitem is not one: it runs a command, and a saved-card or one-click
# site buys from a "Buy now" menu item with no card typed (owner, 2026-11-28).
_CHOICE_ROLES_JS = r"""
const CHOICE_ROLES = ['combobox', 'listbox', 'option', 'menu', 'menuitemcheckbox',
  'menuitemradio', 'checkbox', 'radio', 'switch'];
"""
# An open shadow root's text is read as part of its host. A frame's contents
# cannot be read from here and are not checked. A field the user types into is
# never a purchase control, and neither is a toggle or a choice (#5023): clicking
# or filling one submits nothing, and its text is content or a choice, not an action.
_CONTROL_LABEL_JS = "(el) => {" + _LABEL_FN + _CHOICE_ROLES_JS + r"""
  // isContentEditable is inherited, so a button or link (or a field inside one)
  // is still read: clicking it acts.
  const clickable = el.closest && el.closest(CLICKABLE);
  // An exempt target is still read for the controls inside it: the humanized
  // click lands at a random point in 20-80% of the box (_PICK_POINT_JS), so
  // any of them can be what it hits.
  // Open shadow roots are walked as _SHADOW_FIND_JS walks them: the click point
  // follows into them.
  // A button that submits its form is never a choice, whatever its role.
  const submitsForm = (x) => x.form && ['submit', 'image'].includes(x.type);
  const isChoice = (x) => {
    if (submitsForm(x)) return false;
    const xt = ((x.getAttribute && x.getAttribute('type')) || '').toLowerCase();
    return ['SELECT', 'OPTION'].includes(x.tagName)
      || (x.tagName === 'INPUT' && ['checkbox', 'radio'].includes(xt))
      || CHOICE_ROLES.includes((x.getAttribute && x.getAttribute('role')) || '');
  };
  // A choice inside the target (a menu's checkbox item) is exempt as it is when
  // clicked itself; a purchase control inside a choice is still its own control.
  const controlsInside = () => {
    const out = [];
    const visit = (root) => {
      for (const c of root.querySelectorAll(CLICKABLE)) if (!isChoice(c)) out.push(label(c));
      for (const x of root.querySelectorAll('*')) if (x.shadowRoot) visit(x.shadowRoot);
    };
    visit(el);
    if (el.shadowRoot) visit(el.shadowRoot);
    return out.join(' ');
  };
  const typingField = (x) => x.tagName === 'TEXTAREA' || x.isContentEditable
    || (x.tagName === 'INPUT' && !['button', 'submit', 'image', 'reset', 'checkbox',
      'radio'].includes(((x.getAttribute && x.getAttribute('type')) || '').toLowerCase()));
  // The container around an editor (a rich-text widget's wrapper) types too.
  const editor = [...el.querySelectorAll('[contenteditable]')].some((e) => e.isContentEditable);
  if (!clickable && (typingField(el) || editor)) return controlsInside();
  // A checkbox, radio, switch, dropdown or list or menu option, unless it sits
  // inside a button or link. A click on a label acts on the control it labels,
  // a typing field included.
  const around = (x) => x.parentElement && x.parentElement.closest(CLICKABLE);
  const lab = !clickable && el.closest && el.closest('label');
  // Text or an icon inside a choice is that choice: the nearest control or
  // choice around el is what the click activates.
  // Items only: a menu, listbox or combobox container holds unroled items too,
  // and a "Buy now" item in one is not a choice.
  const CHOICES = 'select, option, input[type=checkbox], input[type=radio], '
    + CHOICE_ROLES.filter((r) => !['menu', 'listbox', 'combobox'].includes(r))
      .map((r) => '[role=' + r + ']').join(', ');
  const owner = !lab && el.closest && el.closest(CLICKABLE + ', ' + CHOICES);
  const inChoice = owner && owner !== el && isChoice(owner);
  const target = (lab && lab.control) || (inChoice ? owner : el);
  if (lab && lab.control && typingField(lab.control) && !around(lab.control)) return controlsInside();
  if (isChoice(target) && !around(target) && (inChoice || !around(el))) return controlsInside();
  const inner = [];
  if (el.shadowRoot) {
    const walk = document.createTreeWalker(el.shadowRoot, NodeFilter.SHOW_TEXT);
    while (walk.nextNode()) inner.push(walk.currentNode.nodeValue);
  }
  // A disabled control is not activated through its label.
  const named = lab && lab.control && lab.control !== el && !lab.control.matches(':disabled')
    ? ' ' + label(lab.control) : '';
  return label(el) + named + ' ' + inner.join(' ');
}"""
# What _click_in_shadow_dom would click, read like a click target.
_SHADOW_LABEL_JS = "\n        return el ? (" + _CONTROL_LABEL_JS + ")(el) : null;\n    }\n"
# The submit control of el's form: Enter in a field submits through it.
_SUBMIT_FN = r"""
function submitOf(el) {
  // A form control's owner is el.form (null when form="<id>" names no form);
  // anything else submits the form around it.
  const form = el && ('form' in el ? el.form : el.closest && el.closest('form'));
  // form.elements leaves out <input type=image>, which also submits.
  if (!form) return null;
  // An image input outside the form can belong to it through form="<id>".
  const outside = form.id
    ? [...form.getRootNode().querySelectorAll(
      'input[type=image][form="' + CSS.escape(form.id) + '"]')]
    : [];
  // Only controls this form owns: form="<other id>" moves one to another form.
  const submits = [...form.elements, ...form.querySelectorAll('input[type=image]'), ...outside]
    .filter((e) => e.form === form && (e.type === 'submit' || e.type === 'image'
      || (e.tagName === 'BUTTON' && !e.getAttribute('type'))));
  // The browser submits through the first one in tree order.
  submits.sort((a, b) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1));
  // A disabled default activates nothing, and the browser does not move on to
  // a later submit button (measured, Chromium).
  if (submits[0] && submits[0].matches(':disabled')) return null;
  return submits[0] || null;
}
"""
# What a key press on the focused control would activate, for kind "enter" or
# "space": the form's submit for Enter in a one-line field, the control itself
# for a button or link, and nothing where the key only types or toggles.
_FOCUSED_LABEL_JS = "(kind) => {" + _LABEL_FN + _SUBMIT_FN + _CHOICE_ROLES_JS + r"""
  // Keys go to the focused control, through open shadow roots and into a
  // frame. A frame from another origin cannot be read and is allowed.
  let el = document.activeElement;
  for (;;) {
    while (el && el.shadowRoot && el.shadowRoot.activeElement) el = el.shadowRoot.activeElement;
    if (!el || !['IFRAME', 'FRAME'].includes(el.tagName)) break;
    let inner = null;
    try { inner = el.contentDocument; } catch (e) { inner = null; }
    if (!inner) return '';
    el = inner.activeElement;
  }
  if (!el || el === el.ownerDocument.body) return '';
  // A focused menu, menubar or listbox acts on the item it names as active.
  const composite = el.getAttribute && el.getAttribute('role');
  const activeId = el.getAttribute && el.getAttribute('aria-activedescendant');
  if (['menu', 'menubar', 'listbox'].includes(composite) && activeId) {
    const item = el.getRootNode().getElementById(activeId);
    if (item) el = item;
  }
  const tag = el.tagName;
  const type = (el.getAttribute && (el.getAttribute('type') || '')).toLowerCase();
  const role = (el.getAttribute && el.getAttribute('role')) || '';
  const multiline = tag === 'TEXTAREA' || el.isContentEditable;
  const typing = multiline || (tag === 'INPUT' && !['button', 'submit', 'image', 'reset',
    'checkbox', 'radio', 'file', 'color', 'range'].includes(type));
  // Enter on a text-input combobox picks its active option only while its list
  // is open and names one that exists; otherwise it submits the form (#5023).
  const active = el.getAttribute && el.getAttribute('aria-activedescendant');
  if (typing && role === 'combobox' && el.getAttribute('aria-expanded') === 'true'
      && active && el.getRootNode().getElementById(active)) return '';
  if (typing) return kind === 'enter' && !multiline ? label(submitOf(el)) : '';
  // Enter on a checkbox, radio or range submits the form (measured, Chromium);
  // Space only toggles it.
  if (['checkbox', 'radio', 'range'].includes(type)) {
    return kind === 'enter' ? label(submitOf(el)) : '';
  }
  // Picking from a list or a menu never submits the form.
  // A button that submits its form is not a choice, whatever its role.
  const submits = el.form && ['submit', 'image'].includes(el.type);
  if (tag === 'SELECT' || (CHOICE_ROLES.includes(role) && !submits)) return '';
  // Space activates only a button or a menu item; Enter also follows a link.
  // The same controls as CLICKABLE, split by key (a reset input is kept: it
  // submits nothing, and is never read as a purchase).
  const button = tag === 'BUTTON' || role === 'button' || role === 'menuitem'
    || (tag === 'INPUT' && ['button', 'submit', 'image', 'reset'].includes(type));
  if (kind === 'space' && !button) return '';
  return button || tag === 'A' || role === 'link' ? label(el) : '';
}"""
# What a line break typed into el would submit: nothing in a multi-line box.
_NEWLINE_SUBMIT_LABEL_JS = "(el) => {" + _LABEL_FN + _SUBMIT_FN + r"""
  if (el.tagName === 'TEXTAREA' || el.isContentEditable) return '';
  return label(submitOf(el));
}"""
_SUBMIT_KEYS = frozenset({"Enter", "NumpadEnter", "Space", " ", "\n", "\r"})
_MODIFIER_KEYS = frozenset({"Shift", "Control", "Alt", "Meta", "ControlOrMeta"})


# The click's own attach wait (_stealth_click's default timeout).
_RELAY_ATTACH_MS = 10000


def _relayed() -> bool:
    return caller_context().owner_relay


async def _relay_purchase_refusal(page, selector: str, *, focus: bool = False) -> dict | None:
    """The refusal (or the ask) for clicking *selector* in a relayed session, or
    None. ``focus``: a fill's click that only focuses the field to type in it."""
    if not _relayed():
        return None
    purchase = {"error": _REFUSE_PURCHASE, "code": "relay_purchase_refused"}
    target = page.locator(selector).first
    try:
        present = await asyncio.wait_for(target.count(), timeout=3.0)
    except Exception:
        return None  # best effort: what cannot be read is allowed
    if not present:
        # Not there yet: the check waits as long as the click would. A target
        # still absent then is refused, not allowed: the click's own attempts
        # keep waiting longer and would click whatever attaches later unread.
        # A target that is there but cannot be read is still allowed (below).
        try:
            await asyncio.wait_for(
                target.wait_for(state="attached", timeout=_RELAY_ATTACH_MS),
                timeout=_RELAY_ATTACH_MS / 1000 + 3.0,
            )
        except Exception as e:
            # Playwright's TimeoutError is its own class, not the builtin.
            if type(e).__name__ != "TimeoutError":
                return None  # best effort: what cannot be read is allowed
            # The click's last fallback walks open shadow roots by script: a
            # target only that walk finds is read here, as it is before it clicks.
            is_text = selector.startswith("text=")
            value = selector[len("text="):] if is_text else selector
            try:
                text = await asyncio.wait_for(
                    page.evaluate(_SHADOW_FIND_JS + _SHADOW_LABEL_JS, [value, is_text]),
                    timeout=3.0,
                )
            except Exception:
                return None  # best effort: what cannot be read is allowed
            if text is None:
                return {"error": _REFUSE_MISSING, "code": "relay_target_missing"}
            if _PURCHASE_WORDS.search(str(text)):
                return await _relay_gate(page, text, "click", purchase, focus=focus)
            return None
    try:
        text = await asyncio.wait_for(target.evaluate(_CONTROL_LABEL_JS), timeout=3.0)
    except Exception:
        return None  # best effort: what cannot be read is allowed
    if _PURCHASE_WORDS.search(str(text or "")):
        return await _relay_gate(page, text, "click", purchase, focus=focus)
    return None


def _key_tokens(key: str) -> list[str]:
    """``keyboard.press``'s own split (Playwright's input ``split``): every token
    gets a keydown, modifier or not, and a "+" right after another is a key."""
    keys, building = [], ""
    for ch in key:
        if ch == "+" and building:
            keys.append(building)
            building = ""
        else:
            building += ch
    keys.append(building)
    return keys


async def _relay_key_refusal(page, key: str, *, action: str = "key") -> dict | None:
    """The refusal (or the ask) for a submitting key press in a relayed session,
    or None. ``action`` is ``click`` for the click's own keyboard fallback."""
    if not _relayed():
        return None
    tokens = _key_tokens(key)
    submits = [t for t in tokens if t in _SUBMIT_KEYS]
    if not submits:
        return None
    first = next(i for i, t in enumerate(tokens) if t in _SUBMIT_KEYS)
    if any(t not in _MODIFIER_KEYS for t in tokens[:first]):
        # "Tab+Enter": the Tab can move focus onto a control the read never saw.
        return {"error": _REFUSE_KEY_MANY, "code": "relay_purchase_refused"}
    try:
        kind = "space" if submits[0] in {"Space", " "} else "enter"
        text = await asyncio.wait_for(page.evaluate(_FOCUSED_LABEL_JS, kind), timeout=3.0)
    except Exception:
        return None  # best effort: what cannot be read is allowed
    if _PURCHASE_WORDS.search(str(text or "")):
        if len(submits) > 1 or tokens[-1] not in _SUBMIT_KEYS:
            # "Enter+Enter" presses two; "Enter+a" presses Enter before its last
            # key. One approval covers one submitting key, pressed last.
            return {"error": _REFUSE_KEY_MANY, "code": "relay_purchase_refused"}
        refusal = {"error": _REFUSE_PURCHASE, "code": "relay_purchase_refused"}
        return await _relay_gate(page, text, action, refusal)
    return None


async def _relay_fill_refusal(page, selector: str, value: str) -> dict | None:
    """The refusal for a line break that would submit a purchase form, or None."""
    if not _relayed() or ("\n" not in value and "\r" not in value):
        return None
    if not _types_key_by_key():
        return None  # an atomic page.fill inserts the line break and presses no Enter
    try:
        text = await asyncio.wait_for(
            page.locator(selector).first.evaluate(_NEWLINE_SUBMIT_LABEL_JS), timeout=3.0
        )
    except Exception:
        return None  # best effort: what cannot be read is allowed
    if _PURCHASE_WORDS.search(str(text or "")):
        refusal = {"error": _REFUSE_NEWLINE, "code": "relay_purchase_refused"}
        # Typed key by key, "\r" and "\n" are each an Enter (so "\r\n" is two),
        # and one tap can approve only one.
        breaks = value.count("\n") + value.count("\r")
        if breaks != 1 or value[-1] not in "\r\n":
            return {"error": _REFUSE_NEWLINE_MANY, "code": "relay_purchase_refused"}
        return await _relay_gate(page, text, "fill_enter", refusal)
    return None


# -- the owner's tap for a relayed purchase action (PR C; payments/action.py) ----
# Where a relayed session's control reads as a purchase, the tool asks the owner
# through the vault instead of refusing (relay_purchase_approval on). Three
# phases, driven above the tool timeout (_relay_driven): the impl reads the page
# and returns the refusal with a private "_relay_ask"; the driver asks and holds,
# outside the timeout and the page lock; on a grant it runs the impl again under
# a one-use approval, and the read that finds the purchase this time consumes
# the grant with what the page shows now. Only a successful consume acts.
_RELAY_HOLD_S = 600.0  # one call holds at most this (spec item 7; under CEILING_S)
_RELAY_STATUS_FAILS = 5  # consecutive unanswered status polls before giving up
_RELAY_DENIED = "The owner declined this purchase. Do not try it again."
_REFUSE_KEY_MANY = (
    "Refused in a relayed session: this key string presses more than one Enter or "
    "Space, one before its last key, or another key (not a modifier) before one. "
    "Press a single submitting key, last, after only modifiers; press other keys "
    "in their own call."
)
_REFUSE_FILL_BOTH = (
    "Refused in a relayed session: this field and the form its line break submits "
    "both read as a purchase, and one approval covers one action. Fill the value "
    "without the line break, then press Enter in its own call."
)
_REFUSE_NEWLINE_MANY = (
    "Refused in a relayed session: a line break in this field submits a form that reads "
    "as a purchase, and the value holds more than one, or one before its end. One "
    "approval covers one submit: end the value with exactly one line break."
)
_RELAY_PENDING = "Waiting for the owner's tap; call the same action again to keep waiting."
_RELAY_OTHER_PENDING = (
    "Another purchase action is waiting for the owner's tap ({action} on {host}); repeat "
    "that action to keep waiting, or wait for it to end."
)
_RELAY_CHANGED = (
    "The page changed after the owner's approval, so nothing was done; re-read it and "
    "act again (a new tap is asked)."
)
_RELAY_DONE = (
    "This action already ran on the owner's approval; re-read the page before doing "
    "anything else."
)


class _RelayApproval:
    """One grant for one call: the first purchase read in the call consumes it;
    a later read in the same call passes only for that same control."""

    def __init__(self, nonce: str) -> None:
        self.nonce, self.used = nonce, False
        # Which read asked ("click": the click's own first read; "fill_focus":
        # the fill's focus click): that read must consume it before acting.
        self.site = ""
        self.binding: tuple | None = None  # (host, action, label, focus), once consumed


def _relay_text(text) -> str:
    return " ".join(str(text or "").split())[:_RELAY_TEXT_CHARS]


def _relay_binding(page, label: str, action: str, focus: bool) -> tuple:
    return (_relay_host(page), action, " ".join(label.split()), focus)


_relay_approval: contextvars.ContextVar[_RelayApproval | None] = contextvars.ContextVar(
    "_relay_approval", default=None
)
# Nonces asked here and not seen to end, with the page each asked on: ended
# (action_cancel) when that page is gone, after any browser layer closes.
_relay_open: dict[str, object] = {}
# Grants this process ended whose action_cancel the vault did not take: a
# re-attach to one is refused, so an ended grant cannot act later.
_relay_revoked: set[str] = set()
# What each tracked ask was for (host, action, label, focus): a repeat of the
# same action first reads how that ask ended (a Deny between calls).
_relay_asked: dict[str, tuple] = {}


def _asked_at(result: dict, site: str) -> dict:
    """Mark which read asked, so the re-run holds that read to consuming it."""
    if "_relay_ask" in result:
        result["_relay_ask"]["site"] = site
    return result


def _unspent_at(site: str) -> bool:
    """Under a grant asked at ``site``, that read did not consume it: the
    control the owner approved no longer reads as that purchase."""
    approval = _relay_approval.get()
    return approval is not None and approval.site == site and not approval.used


def _untrack(nonce: str) -> None:
    _relay_open.pop(nonce, None)
    _relay_asked.pop(nonce, None)
# Page text sent to the vault, cut here: the vault reads one request line of at
# most 4096 bytes (vault_service._MAX_REQUEST) and shows 80 cleaned characters.
# Two strings of 120, each character escaped to at most 12 bytes of JSON, plus a
# 253-byte host stay under it. The ask and the consume cut alike, after collapsing
# whitespace (a nested button's label carries its source indentation).
_RELAY_TEXT_CHARS = 120
_RELAY_HOST_CHARS = 253  # a DNS name's limit; a longer one is sent empty and refused


def _relay_host(page) -> str:
    from urllib.parse import urlsplit

    try:
        host = urlsplit(page.url).hostname or ""  # lowercased, no port
    except Exception:
        return ""
    return host if host.isascii() and len(host) <= _RELAY_HOST_CHARS else ""


async def _relay_gate(page, label, action: str, refusal: dict, *, focus: bool = False) -> dict | None:
    """A purchase-looking control in a relayed session: None to act, else the result.

    Under a granted approval, the first such read consumes it with the host,
    action and label it reads now (a mismatch spends it). Otherwise the
    refusal, with the ask attached while relay_purchase_approval is on.
    """
    label = _relay_text(label)
    approval = _relay_approval.get()
    if approval is not None and not approval.used:
        approval.used = True
        try:
            reply = await release_client.consume_action(
                approval.nonce, _relay_host(page), label, action, focus=focus
            )
        except release_client.ReleaseClientError:
            return refusal
        _untrack(approval.nonce)
        if reply.get("ok") is True:
            approval.binding = _relay_binding(page, label, action, focus)
            return None
        if reply.get("state") == "consumed":
            return {"error": _RELAY_DONE, "code": "relay_purchase_done"}
        if reply.get("error") == "changed":
            return {"error": _RELAY_CHANGED, "code": "relay_purchase_changed"}
        return refusal  # expired, refused or not granted: nothing was approved to act
    if approval is not None:
        # The same control read again in this call (the click's own fallback):
        # it is the approved action. Anything else asks again, next call.
        if approval.binding == _relay_binding(page, label, action, focus):
            return None
        return refusal
    if not card_fill.relay_purchase_approval_enabled():
        return refusal
    try:
        title = await asyncio.wait_for(page.title(), timeout=3.0)
    except Exception:
        title = ""
    ask = {"host": _relay_host(page), "title": _relay_text(title), "label": label}
    return {**refusal, "_relay_ask": {**ask, "action": action, "focus": focus}}


async def _relay_hold(nonce: str, ctx, page=None) -> str:
    """Phase 2: poll the approval until it ends or ``_RELAY_HOLD_S`` passes;
    its state, or ``pending``. Outside the tool timeout and the page lock."""
    loop = asyncio.get_running_loop()
    end = loop.time() + _RELAY_HOLD_S
    next_alive = loop.time() + payment_context.KEEPALIVE_S
    fails, step = 0, 0
    while True:
        _touch()
        if page is not None and _page_gone(page):
            # The page that asked is gone (a popup closed): its ask ends now, so
            # it cannot hold the one open slot against the next purchase.
            await _end_relay_ask(nonce)
            return "cancelled"
        try:
            state = (await release_client.action_status(nonce)).get("state")
            fails = 0
        except release_client.ReleaseClientError:
            fails += 1
            if fails >= _RELAY_STATUS_FAILS:
                return "unanswered"  # the vault may still hold it open
            state = "pending"
        if state != "pending":
            return state if isinstance(state, str) else "refused"
        if loop.time() >= end:
            return "pending"
        step += 1
        if ctx is not None:
            with contextlib.suppress(Exception):  # best effort: a lost report is harmless
                await asyncio.wait_for(
                    ctx.report_progress(
                        step,
                        message="waiting for the owner's approval in Telegram "
                        f"({max(0, round(end - loop.time()))} s left in this call)",
                    ),
                    timeout=_FILL_PROGRESS_SEND_S,
                )
        if loop.time() >= next_alive and page is not None and _active_page is page:
            await payment_context.keep_alive([page])
            next_alive = loop.time() + payment_context.KEEPALIVE_S
        await asyncio.sleep(payment_context.POLL_S)


async def _relay_driven(run, ctx, rerun=None) -> dict:
    """Run a browser tool; where it asks the owner, ask, hold and run it again.

    ``run()`` makes one timed attempt. ``rerun(first)`` makes the attempt after a
    grant, given the first result (press_key skips the presses already made).
    """
    page = _active_page  # the page the ask is about: kept alive, and its ask ended with it
    result = await run()
    ask = result.pop("_relay_ask", None) if isinstance(result, dict) else None
    if ask is None:
        return result
    # press_key's presses made before the ask: a re-call makes only the rest.
    made = {k: v for k, v in result.items() if k == "pressed_before_refusal"}
    await _cancel_open_relay_asks()  # an earlier ask whose page has closed since
    asked = (ask["host"], ask["action"], ask["label"], ask["focus"])
    for prev in [n for n, a in _relay_asked.items() if a == asked]:
        # A repeat of an action still tracked: how did its ask end meanwhile?
        try:
            state = (await release_client.action_status(prev)).get("state")
        except release_client.ReleaseClientError:
            break
        if state in ("pending", "granted"):
            break  # the request below re-attaches to it
        _untrack(prev)
        if state == "denied":
            return {"error": _RELAY_DENIED, "code": "relay_purchase_denied"}
        if state == "consumed":
            return {"error": _RELAY_DONE, "code": "relay_purchase_done"}
    try:
        reply = await release_client.request_action(
            ask["host"],
            ask["title"],
            ask["label"],
            ask["action"],
            focus=ask["focus"],
            relay_peer=caller_context().relay_peer,
        )
    except release_client.ReleaseClientError:
        return result
    if reply.get("ok") is not True:
        if reply.get("error") == "approval_pending":
            pending = reply.get("pending") if isinstance(reply.get("pending"), list) else []
            action, host = ([*map(str, pending), "an action", "this site"])[:2]
            return {
                "error": _RELAY_OTHER_PENDING.format(action=action, host=host),
                "code": "approval_pending",
                **made,
            }
        return result  # refused by the vault: the #5167 refusal
    nonce = reply["nonce"]
    if nonce in _relay_revoked:  # a grant this process already ended
        await _end_relay_ask(nonce)
        return result
    _relay_open[nonce] = page
    _relay_asked[nonce] = asked
    state = await _relay_hold(nonce, ctx, page)
    if state == "pending":
        text = _RELAY_PENDING + (
            f" {made['pressed_before_refusal']} press(es) were already made: call again "
            "with the count reduced by that." if made.get("pressed_before_refusal") else ""
        )
        return {"error": text, "code": "approval_pending", "nonce": nonce, **made}
    if state == "granted" and not card_fill.relay_purchase_approval_enabled():
        await _end_relay_ask(nonce)  # switched off during the hold: the #5167 refusal
        return result
    if state == "granted" and _active_page is not page:
        await _end_relay_ask(nonce)  # the tools now drive another page
        return {"error": _RELAY_CHANGED, "code": "relay_purchase_changed", **made}
    if state == "unanswered":
        return result  # still tracked: a later sweep or re-call settles it
    if state != "granted":
        _untrack(nonce)
        if state == "denied":
            return {"error": _RELAY_DENIED, "code": "relay_purchase_denied"}
        if state == "consumed":
            return {"error": _RELAY_DONE, "code": "relay_purchase_done"}
        return result  # expired, refused, cancelled, or the vault gone
    approval = _RelayApproval(nonce)
    approval.site = str(ask.get("site") or "")
    token = _relay_approval.set(approval)
    try:
        final = await (rerun(result) if rerun is not None else run())
    finally:
        _relay_approval.reset(token)
        if not approval.used:  # nothing consumed it: end it, so it cannot act later
            await _end_relay_ask(nonce)
    if isinstance(final, dict):
        final.pop("_relay_ask", None)  # a second purchase in one call: the refusal
        if approval.binding is not None and "error" not in final:
            final.update(approved=True, nonce=nonce)
    return final


def _page_gone(page) -> bool:
    try:
        return page is None or page.is_closed()
    except Exception:
        return True


async def _cancel_open_relay_asks() -> None:
    """End the asks whose page is gone (action_cancel), best effort: after a
    browser layer closes, and before a new ask. An ask on a page still open is
    left to its session."""
    for nonce, page in list(_relay_open.items()):
        if _page_gone(page):
            await _end_relay_ask(nonce)


async def _end_relay_ask(nonce: str) -> None:
    """action_cancel; the nonce stays tracked if the vault cannot be reached,
    so the next sweep tries again."""
    try:
        await release_client.cancel_action(nonce)
    except Exception:
        _relay_revoked.add(nonce)
        return
    _relay_revoked.discard(nonce)
    _untrack(nonce)


@_redacted
async def _impl_browser_click(selector: str) -> dict:
    """Click an element on the current page.

    A new tab or popup the click opens (``target=_blank``, ``window.open``) is
    followed: it becomes the page the tools drive, the result's url and
    snapshot are its own, and ``new_page`` reports it. The original tab stays
    open. Wait windows: _NEW_TAB_WAIT_S / _NEW_TAB_DECLARED_WAIT_S.
    """
    _touch()
    async with _browser_lock:
        if _active_page is None:
            return {"error": "No page open. Call browser_navigate first."}
        health = _detach_dead_remote()
        if health:
            return health
        drift = _check_page_drift(_active_page) if _is_remote_active() else None
        if drift:
            return {
                "advisory": "Page state changed since last Genesis action.",
                **drift,
                "recommendation": "Call browser_snapshot() to see current page state before acting.",
            }
        page = _active_page
    # Its tab watch must see only what this click opens, so no other click,
    # key press or script runs on this page meanwhile (_page_action).
    async with _page_action(page) as refused:
        if refused:
            return refused
        approved = _relay_approval.get() is not None
        if approved:
            # Under an owner's grant the human delay comes BEFORE the read that
            # consumes it, so the click follows the check it was approved on.
            await _human_delay()
        refusal = await _relay_purchase_refusal(page, selector)
        if refusal:
            return _asked_at(refusal, "click")
        if _unspent_at("click"):
            return {"error": _RELAY_CHANGED, "code": "relay_purchase_changed"}
        try:
            return await _click_and_follow(page, selector, delay=not approved)
        except RelayPurchaseRefused as e:
            return e.result


async def _click_and_follow(page, selector: str, *, delay: bool = True) -> dict:
    """The click of _impl_browser_click, its new-tab wait, and the follow."""
    new_pages: list = []
    arrived = asyncio.Event()

    def _on_popup(p) -> None:
        new_pages.append(p)
        arrived.set()

    sent_error = None
    nav = None
    try:
        if delay:
            await _human_delay()
        wait_s = (
            _NEW_TAB_DECLARED_WAIT_S if await _declares_new_tab(page, selector)
            else _NEW_TAB_WAIT_S
        )
        # Listen from just before the click, not across the delay above: a
        # popup the page opened on its own during the delay is not this
        # click's. (One whose first response arrives later still can be.)
        page.on("popup", _on_popup)
        nav = _NavWatch(page)  # for _with_stall_diagnostics, from the click on
        try:
            await _stealth_click(page, selector)
        except Exception as e:
            # Sent, then failed (a post-click wait timed out, or the page
            # closed): a tab it was already seen to open is still followed,
            # with the error as a warning. With none, it is the error result.
            # Playwright emits no "popup" once the opener has closed, so a tab
            # opened just before the page closed itself is not seen at all; a
            # context-wide watch would claim tabs other pages open (on remote
            # CDP, the user's own), so it is not used.
            if isinstance(e, ClickBlocked) or not _click_was_sent(e, selector) or all(p.is_closed() for p in new_pages):
                raise
            sent_error = e
        clicked_at = time.monotonic()
        # A click may trigger navigation (form submit, link). Playwright's click
        # waits only for navigations it sees start, and the keyboard and
        # shadow-DOM fallbacks wait for none, so settle briefly to let a nav
        # commit, then best-effort wait for the new document. Fully swallowed:
        # never break a click that already worked.
        await asyncio.sleep(0.3)
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("domcontentloaded", timeout=3000)
        # Wait until a popup that is still OPEN arrives: a helper that closed
        # itself at once must not end the window for the real one.
        while True:
            arrived.clear()
            remaining = wait_s - (time.monotonic() - clicked_at)
            if remaining <= 0 or any(not p.is_closed() for p in new_pages):
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(arrived.wait(), timeout=remaining)
    except Exception as e:
        if isinstance(e, RelayPurchaseRefused):
            raise  # _impl_browser_click reports it as the refusal
        return await _with_stall_diagnostics(
            _click_failed(selector, e), page, selector, e, "browser_click", nav
        )
    finally:
        with contextlib.suppress(Exception):
            page.remove_listener("popup", _on_popup)
        if nav is not None:
            nav.stop()
    clicked = page
    result: dict = {"clicked": selector}
    if sent_error is not None:
        result["warning"] = _click_failed(selector, sent_error)["error"]
    try:
        if new_pages:
            # One click can open several (a helper that closes at once, an ad):
            # follow the first still open; the others are listed, not driven.
            new = next((p for p in new_pages if not p.is_closed()), new_pages[0])
            with contextlib.suppress(Exception):
                await new.wait_for_load_state("domcontentloaded", timeout=3000)
            if new.is_closed():
                why = "not followed: it closed again before the click returned"
            else:
                async with _browser_lock:
                    why = await _follow_new_page(page, new)
            title = ""
            with contextlib.suppress(Exception):
                title = await new.title()
            result["new_page"] = {"url": new.url, "title": title}
            also = [p.url for p in new_pages if p is not new and not p.is_closed()]
            if also:
                result["new_page"]["also_opened"] = also
            if why is None:
                page = new
            else:
                result["new_page"]["note"] = why
        _update_remote_url()  # Click may cause navigation (form submit, link)
        result["url"] = page.url
        result["snapshot"] = await _snapshot_page(page)
        if page is not clicked and page.is_closed():
            # The followed tab closed itself while this result was read (a
            # sign-in popup): its close handler moved the tools back, so report
            # the page they are on now (normally the tab that opened it).
            back = _active_page
            result["new_page"]["note"] = (
                "followed, then it closed itself: url and snapshot are the page the tools are on now"
                if back is not None
                else "followed, then it closed itself: no tab that opened it is left"
            )
            if back is not None:
                result["url"] = back.url
                result["snapshot"] = await _snapshot_page(back)
                _update_remote_url()  # the agent has just seen this page
        return result
    except Exception as e:
        # The click was sent; the tools may already be on a new tab.
        failed = _click_failed(selector, e, sent=True)
        if "new_page" in result:
            failed["new_page"] = result["new_page"]
        return failed


def _click_failed(selector: str, e: Exception, sent: bool = False) -> dict:
    """The error result of a failed browser_click: ``sent`` once the click is
    known to have been sent (its follow and snapshot), else from the error."""
    # A ClickBlocked carries page markup, never Playwright's call log.
    if sent or (not isinstance(e, ClickBlocked) and _click_was_sent(e, selector)):
        return {
            "error": (
                f"Click on '{selector}' failed after it was or may have been sent, "
                "so it may already have taken effect: call browser_snapshot and "
                f"check before clicking again. Detail: {e}"
            )
        }
    return {"error": f"Click failed on '{selector}': {e}"}


# --- Input-stall diagnostics ----------------------------------------------
# A long-lived Camoufox was seen stalling every real mouse action at
# "performing click action" while a script click (element.click()) worked, and
# a fresh instance did not reproduce it. The candidate causes (a JS dialog, the
# window losing focus or visibility on the X display, a navigation, the target
# moving or being covered, something that accrues with instance age) cannot be
# told apart afterwards, so a failure that reached that record carries this
# snapshot, taken then, holding only the fields that separate those causes.
# Read-only and value-free: every string must be on its field's allowlist
# (_FIELD_TOKENS) and every number is rounded and bounded (_clamp, _bounded).
# Each probe is bounded, so the whole snapshot costs at most two _STALL_PROBE_S
# waits (4 s), and inside a tool deadline (_tool_deadline: browser_click's 60 s)
# a probe runs only if its whole wait ends _STALL_DEADLINE_MARGIN_S before
# that deadline: a late failure keeps its own error instead of becoming the
# generic timeout-and-reset result.
_STALL_PROBE_S: float = 2.0  # a healthy page answers in milliseconds
_STALL_DEADLINE_MARGIN_S: float = 1.0  # the error path after the snapshot is ~ms
_STALL_MAX_PX = 16384  # the widest viewport accepted, in CSS pixels
_STALL_MAX_AGE_S = 7 * 86400  # ages are capped at a week
_STALL_MAX_PAGES = 100

# Each probe answers with ONE primitive string, built in the page and bounded
# there. Decoding an answer runs synchronously in this process, outside any
# timeout, and on a main-world layer (all but Camoufox) the page can redefine
# the getters a probe reads AND the builtins Playwright's own in-page
# serializer calls on an object or array result (``then``, ``stack``,
# ``Object.entries``); a top-level string skips that walk. Each value is
# length-prefixed (E): "s<len>:<text>" (at most 40 characters), "n<number>;"
# (a primitive number), "t"/"f", "z" (null), or "i" ("<invalid>": a value of
# another type or size, or a getter that threw). A probe that throws anyway
# answers "<threw>", never the thrown value. Only operators are used (typeof,
# ===, + on primitives, .length of a primitive string): a "captured" builtin
# would be the page's own in its main world. _decode reads the answer back,
# and _token and the number checks below re-check every value. What this
# cannot reach is Playwright's own main-world plumbing around the script (how
# it compiles the function and builds its arguments, and the text of an error
# raised there): only an isolated world closes that.
_PROBE_BOUND_JS = """
  const S = (f) => { try { const v = f(); return typeof v === 'string' && v.length <= 40 ? v : '<invalid>'; } catch (_) { return '<invalid>'; } };
  const N = (f) => { try { const v = f(); return typeof v === 'number' ? v : '<invalid>'; } catch (_) { return '<invalid>'; } };
  const B = (f) => { try { const v = f(); return v === true || v === false ? v : '<invalid>'; } catch (_) { return '<invalid>'; } };
  const E = (...vs) => {
    let w = '';
    for (let i = 0; i < vs.length; i++) {
      const v = vs[i];
      w += typeof v === 'number' ? 'n' + v + ';' : v === true ? 't' : v === false ? 'f' : v === null ? 'z'
        : typeof v === 'string' && v.length <= 40 && v !== '<invalid>' ? 's' + v.length + ':' + v : 'i';
    }
    return w;
  };
"""
_PROBE_MAX_CHARS = 1024  # ten values of at most 45 characters each fit easily

# visibility, has_focus, ready_state, modal_dialog. modal_dialog: a modal
# <dialog> makes the rest of the page inert, so real input to it is dropped
# while a script click still dispatches.
_DOC_KEYS = ("visibility", "has_focus", "ready_state", "modal_dialog")
_DOC_STATE_JS = "() => {" + _PROBE_BOUND_JS + """
  try {
    return E(S(() => document.visibilityState), B(() => document.hasFocus()),
             S(() => document.readyState), B(() => !!document.querySelector('dialog:modal')));
  } catch (_) { return '<threw>'; }
}"""

# The viewport (2 values), the target's box (4), then the hit: null when no
# point is known, "<invalid>" when the box is unreadable, else x, y, rel, tag.
# ``o``: the offset in the target's box the click aimed at (_CLICK_OFFSET_ATTR),
# or null when Playwright chose the point, which this code cannot know. The page
# can tamper with how ``o`` is built, so the sums are bounded too. The box is
# the element's own frame's, so the hit test is too. It descends open shadow
# roots, and containment crosses them (as _PICK_POINT_JS does): a document-level
# hit stops at the outermost host, which would read as a cover.
_TARGET_STATE_JS = "(e, o) => {" + _PROBE_BOUND_JS + """
  try {
    const r = e.getBoundingClientRect();
    const bx = N(() => r.x), by = N(() => r.y), bw = N(() => r.width), bh = N(() => r.height);
    const vw = N(() => innerWidth), vh = N(() => innerHeight);
    if (!o) return E(vw, vh, bx, by, bw, bh, null);
    const x = N(() => bx + o[0]), y = N(() => by + o[1]);
    if (typeof x !== 'number' || typeof y !== 'number') return E(vw, vh, bx, by, bw, bh, '<invalid>');
    const within = (m, t) => { for (; m; m = m.parentNode || m.host) if (m === t) return true; return false; };
    let n = e.ownerDocument.elementFromPoint(x, y);
    for (let m; n && n.shadowRoot && (m = n.shadowRoot.elementFromPoint(x, y)) && m !== n; ) n = m;
    const rel = !n ? 'none' : n === e ? 'target' : within(n, e) ? 'inside' : within(e, n) ? 'ancestor' : 'other';
    return E(vw, vh, bx, by, bw, bh, x, y, rel, n ? S(() => n.localName) : null);
  } catch (_) { return '<threw>'; }
}"""


# How JavaScript writes a primitive number ('' + v).
_JS_NUMBER = re.compile(r"-?(?:\d+(?:\.\d+)?(?:e[+-]\d+)?|Infinity)|NaN")


def _decode(w) -> list | None:
    """The values a probe encoded (E in _PROBE_BOUND_JS), or None if ``w`` is
    not a well-formed answer."""
    if type(w) is not str or len(w) > _PROBE_MAX_CHARS:
        return None
    out: list = []
    i = 0
    try:
        while i < len(w):
            c, i = w[i], i + 1
            if c in "tfzi":
                out.append({"t": True, "f": False, "z": None, "i": "<invalid>"}[c])
            elif c == "n":
                j = w.index(";", i)
                if not _JS_NUMBER.fullmatch(w[i:j]):
                    return None
                out.append(float(w[i:j]))
                i = j + 1
            elif c == "s":
                j = w.index(":", i)
                n = w[i:j]  # digits only: a sign or "_" could move ``end`` backwards
                if not (n.isascii() and n.isdecimal()) or int(n) > 40 or (end := j + 1 + int(n)) > len(w):
                    return None
                out.append(w[j + 1:end])
                i = end
            else:
                return None
    except ValueError:
        return None
    return out


# _TARGET_STATE_JS's values, in the shape _target_state reads.
def _target_fields(v: list) -> dict | None:
    if len(v) not in (7, 10):
        return None
    hit = v[6] if len(v) == 7 else {"at": v[6:8], "rel": v[8], "tag": v[9]}
    return {"viewport": v[0:2], "box": v[2:6], "hit": hit}


# Every string a probe returns is page-controlled: a tag names whatever the
# page wrote (a custom element "secret-hunter2"), and on a layer that evaluates
# in the page's main world (all but Camoufox) the page can redefine the getters
# the probes read. So each string must be on its own field's allowlist: one
# that is not becomes "<unlisted>" (a custom-element tag: "<custom>"), and a
# value of the wrong shape becomes "<invalid>". Listed values are lowercased.
_FIELD_TOKENS: dict[str, frozenset[str]] = {
    # HTML living standard elements, plus the SVG and MathML ones a click lands on.
    "tag": frozenset(
        ["a", "abbr", "address", "area", "article", "aside", "audio", "b", "base", "bdi", "bdo", "blockquote", "body", "br", "button", "canvas", "caption", "cite", "code", "col", "colgroup", "data", "datalist", "dd", "del", "details", "dfn", "dialog", "div", "dl", "dt", "em", "embed", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "head", "header", "hgroup", "hr", "html", "i", "iframe", "img", "input", "ins", "kbd", "label", "legend", "li", "link", "main", "map", "mark", "menu", "meta", "meter", "nav", "noscript", "object", "ol", "optgroup", "option", "output", "p", "picture", "pre", "progress", "q", "rp", "rt", "ruby", "s", "samp", "script", "search", "section", "select", "slot", "small", "source", "span", "strong", "style", "sub", "summary", "sup", "table", "tbody", "td", "template", "textarea", "tfoot", "th", "thead", "time", "title", "tr", "track", "u", "ul", "var", "video", "wbr", "svg", "g", "path", "circle", "ellipse", "line", "polyline", "polygon", "rect", "use", "text", "tspan", "image", "foreignobject", "math"]
    ),
    "visibility": frozenset({"visible", "hidden", "prerender"}),
    "ready_state": frozenset({"loading", "interactive", "complete"}),
    "rel": frozenset({"none", "target", "inside", "ancestor", "other"}),
    "dialog": frozenset({"alert", "confirm", "prompt", "beforeunload"}),
}
# A valid custom element name: lowercase start, and a hyphen (HTML standard).
_CUSTOM_TAG = re.compile(r"[a-z][a-z0-9._-]*-[a-z0-9._-]*")
# Dialogs and launch time are recorded for the local layers only.
_TRACKED_LAYERS = (BrowserLayer.CAMOUFOX, BrowserLayer.CHROMIUM)


def _token(v, field: str):
    """``v`` if it is on ``field``'s allowlist (_FIELD_TOKENS), lowercased.
    A probe's own "<invalid>" (_PROBE_BOUND_JS) stays "<invalid>"."""
    if type(v) is not str or v == "<invalid>":
        return "<invalid>"
    low = v.lower()
    if low in _FIELD_TOKENS[field]:
        return low
    return "<custom>" if field == "tag" and _CUSTOM_TAG.fullmatch(low) else "<unlisted>"


# Page-supplied numbers: a coordinate or size is clamped to [0, the viewport]
# and an extent outside its range is invalid, both rounded; anything that is
# not a finite number is invalid. An age or count this process measured is
# rounded and capped.
def _finite(v) -> bool:  # a JS BigInt arrives as an int of any size
    return type(v) is float and math.isfinite(v) or type(v) is int and abs(v) <= 2**53


def _clamp(v, hi):
    return round(min(max(v, 0), hi)) if _finite(v) else "<invalid>"


def _bounded(v, lo, hi):
    return round(v) if _finite(v) and lo <= v <= hi else "<invalid>"


def _doc_state(got: dict) -> dict:
    return {
        k: _token(got.get(k), k) if k in _FIELD_TOKENS else got.get(k)
        if type(got.get(k)) is bool else "<invalid>"
        for k in _DOC_KEYS
    }


# The target's box against the viewport, and what lies under the point the
# click used; ``aimed``: whether that point is known.
def _target_state(got: dict, aimed: bool) -> dict:
    vp = got.get("viewport")
    vw, vh = vp if type(vp) is list and len(vp) == 2 else (None, None)
    vw, vh = _bounded(vw, 1, _STALL_MAX_PX), _bounded(vh, 1, _STALL_MAX_PX)
    if "<invalid>" in (vw, vh):
        return {"viewport": "<invalid>"}
    out: dict = {"viewport": [vw, vh], "box": "<invalid>", "in_viewport": "<invalid>"}
    box = got.get("box")
    if type(box) is list and len(box) == 4 and all(map(_finite, box)):
        x, y, w, h = box
        out["box"] = [_clamp(x, vw), _clamp(y, vh), _clamp(w, vw), _clamp(h, vh)]
        out["in_viewport"] = x + w > 0 and y + h > 0 and x < vw and y < vh
    out["hit"] = {"point": "unknown"} if not aimed else "<invalid>"
    hit = got.get("hit")
    if aimed and type(hit) is dict and type(at := hit.get("at")) is list and len(at) == 2:
        tag = hit.get("tag")
        out["hit"] = {
            "at": [_clamp(at[0], vw), _clamp(at[1], vh)],
            "rel": _token(hit.get("rel"), "rel"),
            "tag": None if tag is None else _token(tag, "tag"),
        }
    return out


# Record a JS dialog for _input_stall_diagnostics, then settle it as Playwright
# does when nothing listens (_on_dialog in playwright/_impl/_browser_context.py:
# accept a beforeunload, dismiss the rest). Any listener turns that default
# off, so this one settles every dialog itself, and says so when it cannot: a
# dialog left open blocks the page. Its message is page text and is not kept.
def _on_dialog(dialog) -> None:
    kind = dialog.type
    settle = dialog.accept() if kind == "beforeunload" else dialog.dismiss()
    seen = {"type": _token(kind, "dialog"), "at": time.monotonic(), "settled": False}
    with contextlib.suppress(Exception):
        _last_dialog[dialog.page] = seen

    async def _settle() -> None:
        try:
            await settle
        except Exception:
            logger.warning("JS dialog could not be settled", exc_info=True)
            return
        seen["settled"] = True

    task = asyncio.ensure_future(_settle())
    _dialog_tasks.add(task)
    task.add_done_callback(_dialog_tasks.discard)


# Counts main-frame navigations of ``page`` from construction to stop(), from
# Playwright's "framenavigated" event: browser_navigate does not take the
# page-action lock, so a click's page can load another document before or
# while _input_stall_diagnostics probes it. An event, not a page round trip,
# so the click pays nothing for it. It also counts a same-document navigation
# (pushState, a hash change): a route change re-renders the page, so a
# snapshot after one does not show what the failed click saw either.
class _NavWatch:
    def __init__(self, page) -> None:
        self.page, self.count, self.armed = page, 0, False
        with contextlib.suppress(Exception):
            page.on("framenavigated", self._on_nav)
            self.armed = True

    def _on_nav(self, frame) -> None:
        with contextlib.suppress(Exception):
            if frame is self.page.main_frame:
                self.count += 1

    def stop(self) -> None:
        with contextlib.suppress(Exception):
            self.page.remove_listener("framenavigated", self._on_nav)


# One in-page probe, bounded by _STALL_PROBE_S: its answer decoded (_decode)
# and passed through ``check``, or why it failed. Skipped when its whole wait would not end by
# ``end`` (loop time, from the tool deadline): a cut-short wait would read as
# a hung page.
async def _probe(call, check, end: float | None) -> dict:
    if end is not None and asyncio.get_running_loop().time() + _STALL_PROBE_S > end:
        return {"probe_skipped": "tool_deadline"}
    try:
        got = await asyncio.wait_for(call(), timeout=_STALL_PROBE_S)
        if got == "<threw>":
            return {"probe_failed": "page_script_threw"}
        out = None if (vals := _decode(got)) is None else check(vals)
        return {"probe_failed": "unexpected answer"} if out is None else out
    except Exception as err:  # a probe that hangs, throws or answers oddly is itself a finding
        return {"probe_failed": type(err).__name__}


# What the page and its layer looked like when a click stalled at "performing
# click action" (see the comment above _STALL_PROBE_S). A page that ``nav`` saw
# navigate since the click is reported, not probed. ``offset``: where in the
# target the failing click aimed (_CLICK_OFFSET_ATTR), or None when that is
# unknown. Never raises.
async def _input_stall_diagnostics(page, selector: str, nav: _NavWatch | None, offset=None) -> dict:
    layer = _layer_of(page)
    tracked = layer in _TRACKED_LAYERS
    launched = _layer_launched.get(layer)  # only the local layers are recorded
    now = time.monotonic()
    diag: dict = {
        "layer": layer.value if layer is not None else None,
        # "not_tracked", never None: a null would read as "no dialog seen".
        "instance_age_s": "not_tracked" if launched is None else min(round(now - launched), _STALL_MAX_AGE_S),
        "open_pages": None,
        "last_dialog": None if tracked else "not_tracked",
    }
    with contextlib.suppress(Exception):
        diag["open_pages"] = min(len(page.context.pages), _STALL_MAX_PAGES)
    if tracked and (seen := _last_dialog.get(page)) is not None:
        age = min(round(now - seen["at"]), _STALL_MAX_AGE_S)
        diag["last_dialog"] = {"type": _token(seen["type"], "dialog"), "age_s": age, "settled": seen["settled"]}
    # With no watch, whether the page navigated is unknown, so nothing is probed.
    if nav is None or not nav.armed:
        diag["navigated"] = "not_tracked"
        diag["document"] = diag["target"] = {"probe_skipped": "navigation_not_tracked"}
        return diag
    if not nav.count:
        deadline = _tool_deadline.get()
        end = None if deadline is None else deadline - _STALL_DEADLINE_MARGIN_S
        diag["document"] = await _probe(
            lambda: page.evaluate(_DOC_STATE_JS),
            lambda v: _doc_state(dict(zip(_DOC_KEYS, v, strict=True))) if len(v) == len(_DOC_KEYS) else None,
            end,
        )
        # Playwright's own timeout fires first (an unretrieved driver future
        # otherwise outlives the cancelled wait); _probe's bound backs up a hung driver.
        diag["target"] = await _probe(
            lambda: page.locator(selector).first.evaluate(
                _TARGET_STATE_JS, offset, timeout=_STALL_PROBE_S * 750
            ),
            lambda v: None if (got := _target_fields(v)) is None else _target_state(got, offset is not None),
            end,
        )
    # A navigation since the click, before or during the probes: they read
    # (or would read) another document.
    diag["navigated"] = nav.count > 0
    if nav.count:
        diag["document"] = diag["target"] = {"probe_skipped": "page_navigated"}
    return diag


# ``result``, with a ``diagnostics`` field when ``err`` is a click's own error
# whose call log reached "performing click action" (_call_log). The snapshot is
# also logged as one line of JSON. ``nav`` was started before the click.
async def _with_stall_diagnostics(
    result: dict, page, selector: str, err: BaseException, tool: str, nav: _NavWatch | None
) -> dict:
    records = _call_log(err, selector)
    # Stalled AT the click: the log ends there. A log that went on (click action
    # done, waiting for scheduled navigations) timed out after a delivered click.
    if not records or records[-1] != _CLICK_SENT_MARK:
        return result
    try:
        diag = await _input_stall_diagnostics(page, selector, nav, getattr(err, _CLICK_OFFSET_ATTR, None))
    except Exception as diag_err:  # never let the snapshot replace the error
        diag = {"diagnostics_failed": type(diag_err).__name__}
    result["diagnostics"] = diag
    logger.warning("%s stalled at 'performing click action': %s", tool, json.dumps(diag, default=str))
    return result


@_redacted
async def _impl_browser_fill(selector: str, value: str) -> dict:
    """Fill a form field on the current page.

    A value containing a payment card number is refused before anything is
    typed or logged.

    Known limit: the check reads the VALUE. Whether the target field is a card
    field is not judged here; deciding that from page attributes misses labels
    in other languages, placeholders and frames, so it is not judged anywhere
    yet; the planned card-fill flow (#3172) owns it, where a field it fails to
    find fails the fill (safe). A model already holding a card could type it in
    pieces; the planned card vault and input and output redaction (#3172) are
    what keep real numbers out of its context.
    """
    if contains_card_number(value):
        return {"error": _REFUSE_CARD_VALUE}
    _touch()
    async with _browser_lock:
        if _active_page is None:
            return {"error": "No page open. Call browser_navigate first."}
        health = _detach_dead_remote()
        if health:
            return health
        drift = _check_page_drift(_active_page) if _is_remote_active() else None
        if drift:
            return {
                "advisory": "Page state changed since last Genesis action.",
                **drift,
                "recommendation": "Call browser_snapshot() to see current page state before acting.",
            }
        page = _active_page
    # _human_type's focus click can open a tab, which a concurrent click's tab
    # watch would otherwise claim as its own (_page_action).
    async with _page_action(page) as refused:
        approval = _relay_approval.get()
        if (
            not refused
            and approval is not None
            and not approval.used
            and value.count("\n") + value.count("\r") == 1
            and value[-1] in "\r\n"
            and _types_key_by_key()
        ):
            return await _approved_fill_enter(page, selector, value)
        if not refused:
            ask = await _relay_fill_refusal(page, selector, value)
            if ask and "_relay_ask" in ask:
                focus = await _relay_purchase_refusal(page, selector, focus=True)
                if focus:
                    return {"error": _REFUSE_FILL_BOTH, "code": "relay_purchase_refused"}
            if ask:
                return ask
        if refused:
            return refused
        # The fill clicks its target to focus it: checked like a click.
        focus = await _relay_purchase_refusal(page, selector, focus=True)
        if focus:
            return _asked_at(focus, "fill_focus")
        if _unspent_at("fill_focus"):
            return {"error": _RELAY_CHANGED, "code": "relay_purchase_changed"}
        return await _fill(page, selector, value)


# Whether the field still holds focus: it is on the focus chain, read through
# open shadow roots as _FOCUSED_LABEL_JS reads it (document.activeElement is
# only the outermost shadow host).
_STILL_FOCUSED_JS = """e => {
  let a = document.activeElement;
  while (a && a !== e && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement;
  return e === a;
}"""


async def _approved_fill_enter(page, selector: str, value: str) -> dict:
    """A fill's one submitting line break, under the owner's grant: type the
    value without it, then read the form and consume the grant, then press the
    one Enter, so the Enter follows the check it was approved on."""
    refusal = await _relay_purchase_refusal(page, selector, focus=True)
    if refusal:
        return refusal
    if _unspent_at("fill_focus"):
        return {"error": _RELAY_CHANGED, "code": "relay_purchase_changed"}
    typed = await _fill(page, selector, value[:-1])
    if "error" in typed:
        return typed
    try:
        still = await asyncio.wait_for(
            page.locator(selector).first.evaluate(_STILL_FOCUSED_JS), 3.0
        )
    except Exception:
        still = False
    refusal = None if still else {"error": _RELAY_CHANGED, "code": "relay_purchase_changed"}
    refusal = refusal or await _relay_fill_refusal(page, selector, value)
    approval = _relay_approval.get()
    if refusal or approval is None or approval.binding is None:
        # Focus moved, or the read failed or no longer saw the approved purchase:
        # only a consumed grant presses the Enter.
        return refusal or {"error": _RELAY_CHANGED, "code": "relay_purchase_changed"}
    try:
        await _no_stall(page.keyboard.press("Enter"), "the approved Enter", _layer_of(page))
    except Exception as e:
        return {"error": f"Fill typed '{selector}', but its Enter failed: {e}"}
    _update_remote_url()
    return {**typed, "url": page.url} if "url" in typed else typed


async def _fill(page, selector: str, value: str) -> dict:
    """The typing of _impl_browser_fill, under its page's action lock."""
    global _active_page
    nav = None
    try:
        await _human_delay()
        # For _with_stall_diagnostics: from the clearing and focus click on.
        nav = _NavWatch(page)
        await _human_type(page, selector, value)
        _update_remote_url()  # Fill + Enter may cause navigation
        return {"filled": selector, "url": page.url}
    except FillStalled as e:
        # Same recovery as a tool timeout: the browser is hung, so the page is
        # in an unknown state and the next step must be a fresh navigate. The
        # lock was released before typing, so a browser_navigate may have
        # replaced the active page meanwhile: reset only the page that stalled.
        # A navigate on the same layer reuses the page object, so it is reset
        # with it; that object is the one that hung.
        logger.warning("browser_fill stalled on '%s': %s", selector, e)
        if _active_page is not page:
            return {
                "error": (
                    f"Fill stalled on '{selector}': {e}. The page it was filling "
                    "is no longer the active page, so the active page is unchanged."
                )
            }
        _active_page = None
        return {
            "error": (
                f"Fill stalled on '{selector}': {e}. "
                "Browser state was reset — call browser_navigate to resume."
            )
        }
    except Exception as e:
        failed = {"error": f"Fill failed on '{selector}': {e}"}
        return await _with_stall_diagnostics(failed, page, selector, e, "browser_fill", nav)
    finally:
        if nav is not None:
            nav.stop()


@_redacted
async def _impl_browser_upload(selector: str, file_path: str) -> dict:
    """Upload a file to a file input element on the current page.

    For remote CDP: file must exist on the Genesis container (Playwright sends
    the file contents over the wire to the remote browser).
    """
    _touch()
    async with _browser_lock:
        if _active_page is None:
            return {"error": "No page open. Call browser_navigate first."}
        health = _detach_dead_remote()
        if health:
            return health
        drift = _check_page_drift(_active_page) if _is_remote_active() else None
        if drift:
            return {
                "advisory": "Page state changed since last Genesis action.",
                **drift,
                "recommendation": "Call browser_snapshot() to see current page state before acting.",
            }
        page = _active_page
    p = Path(file_path)
    if not p.is_file():
        return {"error": f"File not found or not a regular file: {file_path}"}
    async with _page_action(page) as refused:
        if refused:
            return refused
        try:
            await _human_delay()
            await page.set_input_files(selector, str(p), timeout=10000)
            return {"uploaded": p.name, "selector": selector, "url": page.url}
        except Exception as e:
            return {"error": f"Upload failed on '{selector}': {e}"}


# A screenshot is pixels: text redaction cannot reach a card number drawn in
# it. Before capturing, every frame is read for the text a page can RENDER:
# innerText, every element's placeholder, value, aria-label, aria-placeholder,
# aria-valuetext, title and alt attributes, <option> text, form-field values,
# CSS ::before/::after content (an attr() there is resolved), SVG text, and
# the same inside open shadow roots. The pieces go through the split-aware card
# check; a card number anywhere refuses the capture and no file is written. A
# frame that cannot be read refuses it as well, except one already detached.
# Not read: text drawn into a canvas or an image, closed shadow roots, and a
# change to the page between this read and the capture.
_PAGE_TEXT_JS = r"""() => {
  const out = [document.body ? document.body.innerText : ''];
  const ATTRS = ['placeholder', 'value', 'aria-label', 'aria-placeholder',
                 'aria-valuetext', 'title', 'alt'];
  const pseudo = (el, which) => {
    const c = getComputedStyle(el, which).content;
    if (!c || c === 'none' || c === 'normal') return;
    out.push(c.replace(/attr\(([^)]+)\)/g, (_, n) => el.getAttribute(n.trim()) || ''));
  };
  const visit = (root) => {
    for (const el of root.querySelectorAll('*')) {
      // A field's live value replaces its value attribute: reading both would
      // repeat each group and hide a segmented card from the split check.
      const field = el.matches('input, textarea, select');
      for (const a of ATTRS) {
        const v = a === 'value' && field ? null : el.getAttribute(a);
        if (v) out.push(v);
      }
      if (field) out.push(String(el.value || ''));
      if (el.matches('option')) out.push(el.text || '');
      if (el instanceof SVGElement && el.matches('text, tspan')) out.push(el.textContent || '');
      pseudo(el, '::before');
      pseudo(el, '::after');
      if (el.shadowRoot) {
        for (const child of el.shadowRoot.children) out.push(child.innerText || '');
        visit(el.shadowRoot);
      }
    }
  };
  visit(document);
  return out.join('\n');
}"""
_SCREENSHOT_FRAME_READ_S: float = 5.0
_REFUSE_CARD_SCREENSHOT = (
    "Refused: the page shows what looks like a payment card number, so no "
    "screenshot was taken. Use browser_snapshot, which redacts it."
)
_REFUSE_UNREAD_SCREENSHOT = (
    "Refused: a frame of the page could not be read to check it for a payment "
    "card number, so no screenshot was taken."
)


async def _screenshot_refusal(page) -> str | None:
    """A fixed refusal when the page may show a card number, else None."""
    texts = []
    for frame in list(page.frames):
        try:
            text = await asyncio.wait_for(
                frame.evaluate(_PAGE_TEXT_JS), timeout=_SCREENSHOT_FRAME_READ_S
            )
        except Exception:
            if frame.is_detached():
                continue
            logger.warning("Screenshot card check could not read a frame", exc_info=True)
            return _REFUSE_UNREAD_SCREENSHOT
        texts.append(text if isinstance(text, str) else str(text))
    if not texts:
        return _REFUSE_UNREAD_SCREENSHOT
    if contains_card_text("\n".join(texts)):
        return _REFUSE_CARD_SCREENSHOT
    return None


@_redacted
async def _impl_browser_screenshot() -> dict:
    """Take a screenshot of the current page."""
    _touch()
    async with _browser_lock:
        if _active_page is None:
            return {"error": "No page open. Call browser_navigate first."}
        health = _detach_dead_remote()
        if health:
            return health
        page = _active_page
    try:
        refusal = await _screenshot_refusal(page)
        if refusal:
            return {"error": refusal, "url": page.url}
        _SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        # Unique per call: consecutive captures must not overwrite one another
        # (a session capturing 8 pages kept only the last one). The timestamp
        # makes a capture SEQUENCE sortable at MICROSECOND resolution — a
        # 1-second stamp ties an 8-capture burst (measured). The full uuid4 hex,
        # not a truncation, keeps collisions negligible across the 7-day ~/tmp
        # retention window. Sibling writer: scripts/browser.py — the stamp
        # FORMAT is asserted on both sides, see the _STAMP regex in each test.
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        screenshot_path = (
            _SCREENSHOT_DIR
            / f"genesis_browser_screenshot_{stamp}_{uuid.uuid4().hex}.png"
        )
        await page.screenshot(path=str(screenshot_path))
        return {
            "path": str(screenshot_path),
            "url": page.url,
            "title": await page.title(),
        }
    except Exception as e:
        return {"error": f"Screenshot failed: {e}"}


@_redacted
async def _impl_browser_snapshot() -> dict:
    """Return the accessibility tree snapshot of the current page."""
    global _remote_last_url
    _touch()
    async with _browser_lock:
        if _active_page is None:
            return {"error": "No page open. Call browser_navigate first."}
        health = _detach_dead_remote()
        if health:
            return health
        page = _active_page
    try:
        url_before = page.url
        snapshot = await _snapshot_page(page)
        result = {"url": page.url, "title": await page.title(), "snapshot": snapshot}
        # Remote: the caller is about to see this page, so it becomes the
        # drift baseline. This is what the drift advisory's "call
        # browser_snapshot()" recommendation relies on. It moves only once
        # the whole response is built (a failure after this point would show
        # the caller nothing), only for a REAL snapshot (a timed-out or
        # unavailable one shows nothing), and only if the URL held still
        # throughout: a navigation in between means the snapshot may describe
        # the old page. The baseline is THIS page's URL, the one returned.
        if (
            _is_remote_active()
            and page is _active_page
            and not snapshot.startswith(_SNAPSHOT_PLACEHOLDERS)
            and result["url"] == url_before
        ):
            _remote_last_url = result["url"]
        return result
    except Exception as e:
        return {"error": f"Snapshot failed: {e}"}


def _is_patchright_page(page) -> bool:
    return type(page).__module__.startswith("patchright")


async def _evaluate_main_world(page, expression: str):
    """``page.evaluate`` in the page's own JavaScript world. patchright evaluates
    in an isolated world by default (``isolated_context=True``), where the page's
    own globals are invisible; browser_run_js is the DevTools console, so it asks
    for the main world on patchright pages. DOM reads elsewhere work in either."""
    if _is_patchright_page(page):
        return await page.evaluate(expression, isolated_context=False)
    return await page.evaluate(expression)


@_redacted
async def _impl_browser_run_js(expression: str) -> dict:
    """Execute JavaScript on the current page and return the result.

    Runs JS in the browser's V8 engine via Playwright page.evaluate().
    Equivalent to Chrome DevTools console. Expressions are logged for audit,
    so one containing a card number is refused before that log line.

    Known limit (a documented residual, by owner decision): the check reads the
    expression's TEXT, so a script that computes a number at runtime
    (``'4242'+'4242'+…``) is not caught. No text check can close that for an
    arbitrary evaluator; the guard catches the accidental literal, and the
    planned card vault (#3172) keeps real numbers out of the agent's context.
    """
    if contains_card_number(expression):
        return {"error": _REFUSE_CARD_RUN_JS}
    _touch()
    async with _browser_lock:
        if _active_page is None:
            return {"error": "No page open. Call browser_navigate first."}
        health = _detach_dead_remote()
        if health:
            return health
        page = _active_page
    async with _page_action(page) as refused:  # a script may open a tab
        if refused:
            return refused
        try:
            logger.info("browser_run_js: %s", expression[:200])
            result = await _evaluate_main_world(page, expression)
            _update_remote_url()  # JS may cause navigation
            return {"result": result, "url": page.url}
        except Exception as e:
            return {"error": f"JS execution failed: {e}"}


def _cookie_profiles() -> tuple[tuple[str, Path], ...]:
    """The two local browser profiles the cookie tools cover, labelled."""
    return (("camoufox", _PROFILE_DIR), ("chromium", _CHROMIUM_PROFILE_DIR))


def _live_cookie_context(kind: str):
    """See :func:`_live_cookie_context_unstamped`; also refreshes that layer's
    idle clock when a live context is returned, so a session using only the
    cookie tools keeps the browser whose jar it is reading. Only that layer:
    the active page's layer is not touched by a cookie call."""
    ctx = _live_cookie_context_unstamped(kind)
    if ctx is not None:
        _touch(BrowserLayer.CAMOUFOX if kind == "camoufox" else BrowserLayer.CHROMIUM)
    return ctx


def _live_cookie_context_unstamped(kind: str):
    """This process's live browser context for a profile, or None.

    While the browser runs, its cookie jar lives in memory and is written back
    to the file, so the live context's cookie API is the only correct way to
    read or change it. Camoufox's persistent context IS the browser object.

    Liveness is the CONTEXT's, not the remembered page's: cookies belong to the
    context, and the user closing one tab leaves the context (and its lock on
    the profile) in place. A context this process holds counts until cleanup
    clears it; a crashed one makes the cookie call fail, which is reported as
    an error, never as an empty result. Callers hold ``_browser_lock`` so a
    browser that is still starting is waited for, not missed.
    """
    if kind == "camoufox":
        return _stealth_browser if _stealth_cm is not None else None
    return _context


# Bound on one cookie call to a live browser context. Camoufox is the reason:
# a Playwright call into it has hung for 22 minutes (see _TOOL_TIMEOUT_S), and
# these two tools have no tool-level timeout. A cookie read or clear on a
# healthy browser returns in well under a second, so 30 s means a hung browser,
# and the profile then reports an error instead of blocking the tool forever.
# The tools also wait for _browser_lock first; every holder of that lock runs
# under its own tool timeout, so that wait ends when the holder's does.
_COOKIE_CALL_TIMEOUT_S: float = 30.0


async def _cookie_call(awaitable):
    return await asyncio.wait_for(awaitable, timeout=_COOKIE_CALL_TIMEOUT_S)


def _expired_copy(cookie: dict) -> dict:
    """The same cookie (name, domain, path, partition) already expired.

    Setting it deletes that one cookie in place. Playwright's filtered
    clear_cookies() instead clears the WHOLE jar and re-adds the rest
    (server/browserContext.js clearCookies, 1.58.0), so a failed re-add would
    log the profile out of every site. Every identity field is kept, including
    Chromium's ``_crHasCrossSiteAncestor``, which Playwright otherwise defaults
    to true and so would name a different partition.
    """
    keep = (
        "name", "domain", "path", "secure", "httpOnly", "sameSite",
        "partitionKey", "_crHasCrossSiteAncestor",
    )
    return {**{k: cookie[k] for k in keep if k in cookie}, "value": "deleted", "expires": 1}


def _cookie_key(cookie: dict) -> tuple:
    """A cookie's identity: the fields :func:`_expired_copy` keeps that name
    WHICH cookie, including Chromium's ancestor bit (part of the partition)."""
    return (
        cookie.get("name"), cookie.get("domain"), cookie.get("path"),
        cookie.get("partitionKey"), cookie.get("_crHasCrossSiteAncestor"),
    )


@_redacted
async def _impl_browser_sessions() -> dict:
    """List cookie counts per domain in both local browser profiles.

    Does NOT launch a browser. A profile whose browser runs in this process is
    read through the live context; otherwise the cookie file is read
    read-only. Each entry says which source it used. Holds ``_browser_lock``
    (see :func:`_impl_browser_clear_domain`).
    """
    from collections import Counter

    from genesis.browser.profile import BrowserProfileManager

    profiles = []
    async with _browser_lock:
        for kind, pdir in _cookie_profiles():
            entry: dict = {"browser": kind, "profile_path": str(pdir)}
            try:
                ctx = _live_cookie_context(kind)
                if ctx is not None:
                    counts = Counter(
                        (c.get("domain") or "").lstrip(".")
                        for c in await _cookie_call(ctx.cookies())
                    )
                    entry.update(
                        source="live browser",
                        exists=True,
                        sessions=[
                            {"domain": d, "cookie_count": n} for d, n in sorted(counts.items())
                        ],
                    )
                else:
                    mgr = BrowserProfileManager(pdir, browser=kind)
                    info = mgr.get_info()
                    entry.update(
                        source="profile file",
                        exists=info.exists,
                        size_mb=info.size_mb,
                        sessions=[
                            {"domain": s.domain, "cookie_count": s.cookie_count}
                            for s in info.sessions
                        ],
                    )
                    if info.error:
                        entry["error"] = info.error
                    pid = mgr.running_pid()
                    if pid is not None:
                        entry["note"] = (
                            f"open in another browser process (pid {pid}); the file "
                            "can lag that browser's live cookies"
                        )
            except Exception as e:
                entry["error"] = f"Failed to read {kind} sessions: {e!r}"
            profiles.append(entry)
    return {"profiles": profiles}


@_redacted
async def _impl_browser_clear_domain(domain: str) -> dict:
    """Clear the cookies of a domain and its subdomains in both profiles.

    Exact label matching: ``x.com`` clears ``x.com`` and ``*.x.com``, never
    ``netflix.com``. Does NOT launch a browser: a profile whose browser runs in
    this process is cleared through the live context, a closed one in its
    cookie file, and one open in another process is refused (that browser
    would write its cookies back) with the reason in its entry.

    Holds ``_browser_lock``, which browser startup and stale-page restarts also
    hold: mid-startup the context is still unset, so an unlocked call would
    edit the profile FILE the browser is opening, and two concurrent clears
    would both count the same cookies. A live context's layer has its idle
    clock refreshed, so a session using only these keeps that browser.
    """
    from genesis.browser.profile import (
        BrowserProfileManager,
        ProfileInUse,
        domain_matches,
        normalize_domain,
    )

    try:
        d = normalize_domain(domain)
    except ValueError as e:
        return {"error": str(e)}

    total = 0
    profiles = []
    async with _browser_lock:
        for kind, pdir in _cookie_profiles():
            entry: dict = {"browser": kind}
            try:
                ctx = _live_cookie_context(kind)
                if ctx is not None:
                    matched = [
                        c for c in await _cookie_call(ctx.cookies())
                        if domain_matches(c.get("domain", ""), d)
                    ]
                    failed = None
                    if matched:
                        # Only the matching cookies are touched; nothing else
                        # in the jar is cleared or re-added.
                        try:
                            await _cookie_call(
                                ctx.add_cookies([_expired_copy(c) for c in matched])
                            )
                        except Exception as e:
                            failed = e  # re-read below: report what was removed
                    try:
                        after = {
                            _cookie_key(c) for c in await _cookie_call(ctx.cookies())
                            if domain_matches(c.get("domain", ""), d)
                        }
                    except Exception as e:
                        raise RuntimeError(
                            f"re-reading the jar failed ({e!r}) after the delete "
                            f"{'failed: ' + repr(failed) if failed else 'succeeded'}; "
                            "removed count unknown"
                        ) from e
                    # By identity, not a net difference: a cookie a page sets
                    # meanwhile must not cancel one that was really removed.
                    n = sum(_cookie_key(c) not in after for c in matched)
                    entry.update(source="live browser", removed=n)
                    if failed is not None:
                        entry["error"] = f"Failed to clear {kind} cookies: {failed!r}"
                    elif after:
                        entry["error"] = f"{len(after)} matching cookies remain after the clear"
                else:
                    n = BrowserProfileManager(pdir, browser=kind).clear_domain(d)
                    entry.update(source="profile file", removed=n)
                total += n
            except ProfileInUse as e:
                entry["error"] = str(e)
            except Exception as e:
                entry["error"] = f"Failed to clear {kind} cookies: {e!r}"
            profiles.append(entry)
    return {"domain": d, "cookies_removed": total, "profiles": profiles}


@_redacted
async def _impl_browser_press_key(key: str, count: int = 1) -> dict:
    """Press a keyboard key on the current page."""
    _touch()
    async with _browser_lock:
        if _active_page is None:
            return {"error": "No page open. Call browser_navigate first."}
        health = _detach_dead_remote()
        if health:
            return health
        page = _active_page
    count = max(1, min(count, 50))
    async with _page_action(page) as refused:  # Enter on a link may open a tab
        if refused:
            return refused
        try:
            for i in range(count):
                if i > 0:
                    await asyncio.sleep(random.uniform(0.05, 0.15))
                # Before every press: an Enter can move focus to the next control.
                refusal = await _relay_key_refusal(page, key)
                if refusal:
                    return {**refusal, "pressed_before_refusal": i}
                approval = _relay_approval.get()
                if approval is not None and not approval.used:
                    # The press that asked no longer reads as the approved purchase.
                    return {
                        "error": _RELAY_CHANGED,
                        "code": "relay_purchase_changed",
                        "pressed_before_refusal": i,
                    }
                await page.keyboard.press(key)
                if approval is not None and approval.used:
                    # The approved press is made: one tap moves one action.
                    return {"pressed": key, "count": i + 1, "url": page.url}
            return {"pressed": key, "count": count, "url": page.url}
        except Exception as e:
            return {"error": f"Key press failed for '{key}': {e}"}


# ---------------------------------------------------------------------------
# browser_fill_card: the flow is payment_context's; this is the entry point
# ---------------------------------------------------------------------------


async def _close_browser_for_payment(ctx) -> None:
    """The payment context would not close: close Camoufox, and it with it, if
    it is still the launch the payment ran on (not one started since)."""
    async with _browser_lock:
        if _stealth_browser is ctx:
            await _cleanup_camoufox()


@_redacted
async def _impl_browser_fill_card(
    card_ref: str = "",
    amount: str = "",
    fields: dict | None = None,
    pay: str | dict | None = None,
    expiry_format: str = "MM/YY",
    extra_fields: dict | None = None,
    steps: list | None = None,
    consent: list | None = None,
    save: str | dict | None = None,
    amount_max: str | None = None,
    total: str | dict | None = None,
    success: str | None = None,
    report=None,
) -> dict:
    """Pay with a vault card in an isolated browser context. See browser_fill_card."""
    try:
        if not card_fill.card_fill_enabled():
            return card_fill.result("card_fill_disabled")
        if card_fill.playwright_debug_on():
            return card_fill.result("playwright_debug_on")
        args = card_fill.validate(
            card_ref,
            amount,
            fields,
            pay,
            expiry_format,
            extra_fields,
            steps,
            consent,
            save,
            amount_max,
            total,
            success,
        )
        # Short hold: every browser tool waits on this lock, and the flow waits minutes.
        async with _browser_lock:
            page, ctx = _active_page, _stealth_browser
            if page is None or not _is_page_alive(page):
                return card_fill.result("no_page")
            if _layer_of(page) is not BrowserLayer.CAMOUFOX or ctx is None:
                return card_fill.result("not_camoufox")
            if card_fill.origin_of(page.url) is None:
                return card_fill.result("not_http")
            if not payment_context.prefs_pinned():
                return card_fill.result("prefs_not_pinned")
            if packages.stale_loaded_modules(_layer_dists(BrowserLayer.CAMOUFOX)):
                return card_fill.result("browser_packages_changed")
        _touch(BrowserLayer.CAMOUFOX)
        hooks = payment_context.Hooks(
            alive=lambda: _stealth_browser is ctx,
            touch=lambda: _touch(BrowserLayer.CAMOUFOX),
            interstitial=_detect_interstitial,
            close_browser=lambda: _close_browser_for_payment(ctx),
        )
        return await payment_context.fill_card(args, ctx, page, hooks, report)
    except card_fill.Refused as r:
        return card_fill.result(r.code)
    except Exception as e:  # noqa: BLE001 - never an exception's text: it may quote the page
        logger.error("browser_fill_card failed (%s)", type(e).__name__)
        return card_fill.result("internal_error")


# ---------------------------------------------------------------------------
# MCP tool registrations
# ---------------------------------------------------------------------------


@mcp.tool()
async def browser_navigate(
    url: str,
    stealth: bool = True,
    remote: bool = False,
    cdp_url: str | None = None,
    tinyfish: bool = False,
) -> dict:
    """Navigate to a URL and return an accessibility tree snapshot.

    Uses Camoufox (anti-detection Firefox) by default with a persistent profile
    at ~/.genesis/camoufox-profile/ so cookies and logins survive across calls.

    IMPORTANT: When using Camoufox for stealth browsing (the default), load the
    stealth-browser skill for anti-detection behavioral rules. The skill covers
    timing, interaction patterns, honeypot avoidance, and per-site guidance.

    Set stealth=False to use Chromium fallback for sites incompatible with
    Camoufox (rare). Chromium uses a separate profile at ~/.genesis/browser-profile/.

    Set remote=True to drive the user's real Chrome over CDP/Tailscale.
    This connects to Chrome running on the user's machine with
    --remote-debugging-port=9222 and works in a tab of its own (one per
    session, reused on reconnect, never closed; the user's tabs are not
    touched). Real Chrome fingerprint and the user's IP, but not invisible:
    CDP control is itself detectable and clicks are not humanized. Remote
    clicks, fills and uploads wait 0.5-2 s first (collaborate timing);
    navigation, key presses and run_js are not paced. The collaborate setting
    is untouched.
    Use when fingerprint scoring blocks Camoufox and the user is available.

    Set tinyfish=True for a cloud-hosted browser via TinyFish Browser API.
    Fresh isolated Chromium on each session. Paid: 1 credit per 4 minutes.
    Use when local browsers fail anti-bot or you need a clean isolated session.

    cdp_url: Override the CDP endpoint. Default: GENESIS_CDP_URL env var.
    Example: browser_navigate("https://jobs.ashbyhq.com/...", remote=True)

    NOTE: On a Cloudflare challenge (Camoufox and Chromium) this call works on
    it before returning (steps: stealth-browser skill); it does not wait for a
    person. If unresolved, it sends a Telegram alert (when configured) and
    returns turnstile.status == "blocked". If the challenge handling itself
    errors, the result has no turnstile field though a challenge may remain,
    so check the page title. This can take most of the 300 s timeout.
    """
    # Remote CDP: 60s for the connect (at most 30s), the tab lookup and the
    # goto (at most 30s). A timeout cancels the call; its shielded cleanup
    # finishes on its own.
    # Camoufox / Chromium: challenge handling can take most of 300 s.
    timeout = _TOOL_TIMEOUT_S if remote else 300.0
    return await _with_tool_timeout(
        _impl_browser_navigate(url, stealth, remote=remote, cdp_url=cdp_url, tinyfish=tinyfish),
        timeout,
        "browser_navigate",
    )


@mcp.tool()
async def browser_click(selector: str, ctx: Context | None = None) -> dict:
    """Click an element on the current page by CSS selector or text.

    Examples: '#submit-btn', 'text=Sign In', '[data-testid="login"]'

    For form controls (radios, checkboxes): prefer specific selectors like
    'input[name="sponsorship"][value="no"]' over ambiguous 'text=No'.
    If a text= selector matches multiple elements, the click fails with
    an ambiguity error listing the matches.

    The target is scrolled into view and hit-tested before the click. If
    another element covers it (cookie banner, modal, sticky header), the
    click fails with "Click blocked: an element covers '<selector>'", naming
    the covering element's markup: dismiss that element and click again.

    On the default Camoufox browser, a styled checkbox or radio whose <input>
    is hidden or covered by its own decoration is clicked through its <label>.

    Keyboard fallback (Camoufox only): if the click fails for another reason
    before any click was sent, the tool tries keyboard activation (focus + Space/Enter). A
    click Playwright may have sent is not repeated by a fallback; the keyboard
    and script fallbacks are not hit-tested, so verify what they did.
    For manual keyboard navigation, use browser_press_key with Tab/Space.

    New tab or popup (target=_blank, window.open): the tools switch to it;
    url and snapshot are its own, "new_page" names it, and the original stays
    open. If it closes itself, the tools go back. It must open within 10 s
    (a declared target) or 1 s, or it is not followed. Several: the first
    still open is followed, "new_page.also_opened" lists the rest. A
    "warning" holds an error raised after the click had opened its tab.

    Ref indexed element refs: prepend [eN] to click the Nth interactive element
    from the last browser_snapshot (e.g. [e1], [e2]). Selectors work as before.
    Refs are scoped to the snapshot that issued them; after navigation a stale
    ref returns "stale ref, re-snapshot" error.

    Returns the updated page snapshot after clicking. "clicked" means the
    click was sent; confirm the page changed. An error that says the click
    may already have taken effect is not a failed click: call browser_snapshot
    and check before clicking again. A timeout also resets the page: do not
    click again until the effect is confirmed where it persists.

    Relayed session: a purchase waits for the owner's Telegram tap (10 min a call).
    """
    # Handle indexed element refs [eN]
    n = _parse_ref_selector(selector)
    if n is not None:
        if _last_snapshot_token["element_count"] < n:
            return {"error": "stale ref, re-snapshot"}
        # Also check URL hash for staleness: if the page URL changed, the ref is stale
        if _is_camoufox_active() and _active_page is not None:
            try:
                current_url_hash = hash(_active_page.url) % (2**31)
            except Exception:
                current_url_hash = 0
            if current_url_hash != _last_snapshot_token["url_hash"]:
                return {"error": "stale ref, re-snapshot"}
        # Find the Nth interactive element and click it
        try:
            element = await _nth_interactive_element(_active_page, n)
            if element is None:
                return {"error": f"ref [e{n}]: no interactive element found"}
            await _stealth_click(element, "", timeout=10000)
            return {"clicked": f"[e{n}]"}
        except Exception as e:
            return {"error": f"click by ref [e{n}] failed: {e}"}

    return await _relay_driven(lambda: _timed_click(selector), ctx)


def _timed_click(selector: str):
    return _with_tool_timeout(
        _impl_browser_click(selector),
        _TOOL_TIMEOUT_S,
        f"browser_click('{selector}')",
        # The hang this timeout exists for can come after the click events
        # were sent (Playwright's post-action wait), and the cancellation
        # discards the call log that would say so. The reset below drops the
        # page, so a snapshot cannot check it, and a navigate loads a fresh
        # copy that shows only what the click saved server-side.
        note=(
            "The click may already have been delivered, and its page can no longer "
            "be read. Do not click again until its effect is confirmed where it "
            "persists (for a submit: the confirmation, order or account page it "
            "leads to) or by the user: a reloaded form is empty whether or not "
            "the submit went through. "
        ),
    )


@mcp.tool()
async def browser_fill(selector: str, value: str, ctx: Context | None = None) -> dict:
    """Fill a form field on the current page.

    Examples: browser_fill('#email', 'user@example.com')

    Per-keystroke typing is active for Camoufox and CDP remote — long
    strings take proportionally longer (about 0.24 s per character after a
    pre-delay of up to 15 s). There is no overall deadline: besides ordinary
    browser errors (selector not found, element detached), the call stops
    early only if one browser step (clearing, focusing, or a single
    keystroke) makes no progress for 30 s, and then the page is reset if it
    is still the active page. Progress is reported as the fill advances, so
    the MCP client's idle timeout does not cancel a long fill.

    A value containing a payment card number is refused; card entry is handed
    to the user.

    Ref indexed element refs: prepend [eN] to fill the Nth interactive element
    from the last browser_snapshot (e.g. [e1], [e2]). Selectors work as before.
    Refs are scoped to the snapshot that issued them; after navigation a stale
    ref returns "stale ref, re-snapshot" error.
    """
    # Handle indexed element refs [eN]
    n = _parse_ref_selector(selector)
    if n is not None:
        if _last_snapshot_token["element_count"] < n:
            return {"error": "stale ref, re-snapshot"}
        # Also check URL hash for staleness: if the page URL changed, the ref is stale
        if _is_camoufox_active() and _active_page is not None:
            try:
                current_url_hash = hash(_active_page.url) % (2**31)
            except Exception:
                current_url_hash = 0
            if current_url_hash != _last_snapshot_token["url_hash"]:
                return {"error": "stale ref, re-snapshot"}
        # Find the Nth interactive element and fill it
        try:
            element = await _nth_interactive_element(_active_page, n)
            if element is None:
                return {"error": f"ref [e{n}]: no interactive element found"}
            await _human_type(element, value)
            return {"filled": f"[e{n}]"}
        except Exception as e:
            return {"error": f"fill by ref [e{n}] failed: {e}"}

    steps = 0
    last_sent = time.monotonic()
    report_failed = False

    async def report(what: str) -> None:
        nonlocal steps, last_sent, report_failed
        steps += 1
        if ctx is None or time.monotonic() - last_sent < _FILL_PROGRESS_EVERY_S:
            return
        last_sent = time.monotonic()
        try:
            await asyncio.wait_for(
                ctx.report_progress(steps, message=what),
                timeout=_FILL_PROGRESS_SEND_S,
            )
        except Exception:  # best effort: a lost report must not fail typing
            # TimeoutError included: wait_for has cancelled the send, and the
            # next report retries in 5 s.
            if not report_failed:  # once per fill, not every 5 s after
                logger.warning("browser_fill progress report failed", exc_info=True)
            report_failed = True

    token = _fill_progress.set(report)
    try:
        # A relayed purchase (a line break that submits one, or typing into a
        # purchase control) asks the owner's tap, as browser_click does.
        return await _relay_driven(lambda: _impl_browser_fill(selector, value), ctx)
    finally:
        _fill_progress.reset(token)


@mcp.tool()
async def browser_upload(selector: str, file_path: str) -> dict:
    """Upload a file to a file input element on the current page.

    Use for <input type="file"> elements (resume uploads, document attachments).
    The file must exist at the given path.

    Examples: browser_upload('input[type=file]', '/path/to/resume.pdf')
    """
    return await _with_tool_timeout(
        _impl_browser_upload(selector, file_path),
        _TOOL_TIMEOUT_S,
        f"browser_upload('{selector}')",
    )


@mcp.tool()
async def browser_screenshot() -> dict:
    """Take a screenshot of the current page.

    Saves to a uniquely-named, timestamp-prefixed file under ~/tmp/ (each
    call gets its own file, so consecutive screenshots don't overwrite one
    another and sort chronologically) and returns the path. Always read the
    returned "path" — never reconstruct it. Use the Read tool to view it.

    Refused, with no file written, when the text the page renders in any
    frame (visible text, form values, placeholders, labels, titles, alt text,
    CSS-generated content) shows a payment card number, or a frame cannot be
    read to check.
    """
    return await _with_tool_timeout(
        _impl_browser_screenshot(), 30.0, "browser_screenshot"
    )


@mcp.tool()
async def browser_snapshot() -> dict:
    """Return the accessibility tree of the current page.

    Token-efficient alternative to screenshots. Returns structured text
    showing all interactive elements, headings, and content.
    """
    return await _with_tool_timeout(
        _impl_browser_snapshot(), 30.0, "browser_snapshot"
    )


@mcp.tool()
async def browser_run_js(expression: str) -> dict:
    """Execute JavaScript in the browser's console on the current page.

    Runs the expression in the page's V8 engine context, equivalent to
    Chrome DevTools console. Returns the expression result.

    Example: browser_run_js('document.title')

    An expression containing a payment card number is refused.
    """
    return await _with_tool_timeout(
        _impl_browser_run_js(expression), _TOOL_TIMEOUT_S, "browser_run_js"
    )


@mcp.tool()
async def browser_sessions() -> dict:
    """List logged-in sessions in both local browser profiles.

    Covers Camoufox (~/.genesis/camoufox-profile) and Chromium
    (~/.genesis/browser-profile), one labelled entry each, with cookie counts
    per domain. Never launches a browser: a browser running in this session is
    read live, otherwise the profile's cookie file is read.
    """
    return await _impl_browser_sessions()


@mcp.tool()
async def browser_clear_domain(domain: str) -> dict:
    """Clear cookies for a domain and its subdomains (selective logout).

    Matches whole labels: 'x.com' clears x.com and api.x.com, never
    netflix.com. Covers both local profiles and returns the number removed,
    per profile and in total. Never launches a browser. A profile open in
    another session's browser is refused for that profile (its entry says
    why), because that browser would write its cookies back.
    Example: browser_clear_domain('github.com')
    """
    return await _impl_browser_clear_domain(domain)


@mcp.tool()
async def browser_press_key(key: str, count: int = 1, ctx: Context | None = None) -> dict:
    """Press a keyboard key on the current page.

    Supports Playwright key names: Tab, Enter, Space, ArrowDown, ArrowUp,
    ArrowLeft, ArrowRight, Escape, Backspace, Delete, and combinations
    like Shift+Tab, Control+a.

    Use count > 1 for repeated presses (e.g., Tab 3 times to advance focus).
    Useful as a fallback when click-based interaction fails on form controls.

    Examples: browser_press_key('Tab', 3), browser_press_key('Space'),
              browser_press_key('ArrowDown'), browser_press_key('Shift+Tab')

    Ref indexed element refs: prepend [eN] to press the Nth interactive element
    from the last browser_snapshot (e.g. [e1], [e2]). Selectors work as before.
    Refs are scoped to the snapshot that issued them; after navigation a stale
    ref returns "stale ref, re-snapshot" error.

    In a relayed session, a press that would submit a purchase asks the owner's
    tap, as browser_click does; after the approval only the presses not yet
    made are made.
    """

    # Handle indexed element refs [eN]
    n = _parse_ref_selector(key)
    if n is not None:
        if _last_snapshot_token["element_count"] < n:
            return {"error": "stale ref, re-snapshot"}
        # Also check URL hash for staleness: if the page URL changed, the ref is stale
        if _is_camoufox_active() and _active_page is not None:
            try:
                current_url_hash = hash(_active_page.url) % (2**31)
            except Exception:
                current_url_hash = 0
            if current_url_hash != _last_snapshot_token["url_hash"]:
                return {"error": "stale ref, re-snapshot"}
            # Find the Nth interactive element and press it
        try:
            element = await _nth_interactive_element(_active_page, n)
            if element is None:
                return {"error": f"ref [e{n}]: no interactive element found"}
            # Press the key on the element
            await element.keyboard.press(key)
            return {"pressed": f"[e{n} {key}]"}
        except Exception as e:
            return {"error": f"press key by ref [e{n}] failed: {e}"}

    def timed(n: int):
        return _with_tool_timeout(
            _impl_browser_press_key(key, n), 30.0, f"browser_press_key('{key}')"
        )

    async def after_grant(first: dict) -> dict:
        made = int(first.get("pressed_before_refusal", 0))
        result = await timed(max(1, min(count, 50)) - made)
        if isinstance(result, dict) and isinstance(result.get("count"), int):
            result["count"] += made  # every press this call made
        return result

    return await _relay_driven(lambda: timed(count), ctx, after_grant)


@mcp.tool()
async def browser_fill_card(
    card_ref: str = "",
    amount: str = "",
    fields: dict | None = None,
    pay: str | dict | None = None,
    expiry_format: str = "MM/YY",
    extra_fields: dict | None = None,
    steps: list | None = None,
    consent: list | None = None,
    save: str | dict | None = None,
    amount_max: str | None = None,
    total: str | dict | None = None,
    success: str | None = None,
    ctx: Context | None = None,
) -> dict:
    """Pay with a vault card on the open Camoufox checkout after the owner's
    Telegram tap; fills in a separate window and clicks Pay itself. Card values
    never reach you. Usage and limits: the browser-automation skill, "Money".

    card_ref: card_ + 12 hex. amount: the total as the page shows it, digits
    included; with save, the subtotal before the card, one price with its
    currency symbol. fields: kind -> CSS selector or {"selector", "frames":
    [iframe selector, ...]}; kinds number (required), expiry or exp_month +
    exp_year, cvc, name or first_name + last_name, postal_code. pay: the Pay
    button, same shape. Selectors: printable plain CSS (no ``>>``, engine=
    prefix, quoted text or XPath), each in the frame its chain names.
    expiry_format: MM/YY, MM / YY, MM-YY, MMYY, MM/YYYY or MMYYYY.
    extra_fields: name -> {"selector", "value"} (+ "frames": the top document
    or a frame holding a card field); names email, name, phone, address_line1,
    address_line2, city, region, postal_code, country, company. No "value":
    read from card_fill.billing in the payments config.
    steps: up to 8 clicks, same shape, before anything is read; no checkbox.
    consent: up to 2 checkboxes, ticked only after the tap.
    save: the control that stores the card, clicked before Pay. amount_max
    (needs save): the ceiling the tap approves, amount's currency; Pay only if
    amount <= total <= amount_max. total (needs save): the total's element;
    default Pay's label. success: a top-document selector for a result the
    checkout shows in place after Pay (no page change); shown and steady with
    Pay gone, it gives submitted_in_place.

    Returns {code, status, host} (+ filled, field, reason where they apply).
    submitted_unverified: check the order. submitted_in_place, challenge, card_url_blocked,
    card_url_leaked, pay_click_unknown, outcome_unknown, moved_while_filling,
    card_url_before_pay, card_value_in_request, and any code after a save: do
    NOT retry; tell the owner. Refused while card fill is off or another
    payment runs.
    """
    last_sent, sent = 0.0, 0

    async def report(message: str) -> None:
        nonlocal last_sent, sent
        if ctx is None or time.monotonic() - last_sent < _FILL_PROGRESS_EVERY_S:
            return
        last_sent, sent = time.monotonic(), sent + 1  # MCP progress must increase
        with contextlib.suppress(Exception):  # best effort: a lost report changes nothing
            await asyncio.wait_for(
                ctx.report_progress(sent, message=message), timeout=_FILL_PROGRESS_SEND_S
            )

    return await _impl_browser_fill_card(
        card_ref,
        amount,
        fields,
        pay,
        expiry_format,
        extra_fields,
        steps,
        consent,
        save,
        amount_max,
        total,
        success,
        report=report,
    )


@mcp.tool()
async def browser_collaborate(enable: bool = True) -> dict:
    """Toggle collaborative timing mode.

    The browser always runs headed on VNC display :99 — it's always observable.
    This tool controls the TIMING profile, not visibility:

    - enable=True (collaborate): faster timing (0.5-2s between actions).
      Use when a human is actively watching via VNC.
    - enable=False (background): stealth timing (1-15s between actions).
      Use when nobody is watching — maximally human-like pace.

    No browser restart. No page state loss. Just a timing change.
    """
    return _impl_browser_collaborate(enable)


@_redacted
def _impl_browser_collaborate(enable: bool = True) -> dict:
    """Set the timing profile explicitly (see browser_collaborate)."""
    global _collaborate_mode

    _collaborate_mode = enable

    vnc_url = _get_vnc_url()
    result = {
        "mode": "collaborate" if enable else "background",
        "timing": "fast (0.5-2s)" if enable else "stealth (1-15s)",
        "vnc_url": vnc_url,
        "note": "Browser is always headed on VNC. Open the URL above to watch/interact.",
    }
    if _is_remote_active():
        result["remote_note"] = (
            "Remote CDP session active — remote clicks, fills and uploads "
            "always use collaborate timing, regardless of this setting."
        )
    return result


def _get_vnc_url() -> str:
    """Derive the noVNC URL from Tailscale IP or fall back to localhost."""
    import subprocess

    try:
        result = subprocess.run(
            ["tailscale", "ip", "-4"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if result.returncode == 0 and result.stdout.strip():
            ip = result.stdout.strip().split("\n")[0]
            return f"http://{ip}:6080/vnc_scaled.html"
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return "http://localhost:6080/vnc_scaled.html"
