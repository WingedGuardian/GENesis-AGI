"""A relayed purchase asks the owner's tap instead of refusing (browser.py, PR C).

The vault client is faked (``FakeVault``); the page is a mock, as in
test_browser_relay_purchase.py. The vault's own rules are tested in
tests/test_payments/test_action_approval.py.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.caller_context import CallerContext, request_caller
from genesis.mcp.health import browser
from genesis.payments import release_client

_REAL_REQUEST_ACTION = release_client.request_action  # before the rig fakes it
_REAL_FILL = browser._fill  # likewise
RELAYED = CallerContext(owner_relay=True, relay_peer="muse")
HOST = "shop.example"


class FakeVault:
    """release_client's action ops: one pending slot, the tap set by the test."""

    def __init__(self, outcome: str = "granted") -> None:
        self.outcome = outcome  # the state status reads once the tap is in
        self.requests: list[dict] = []
        self.consumes: list[tuple] = []
        self.cancels: list[str] = []
        self.statuses = 0
        self.consume_reply: dict | None = None
        self.during_hold = None  # an async callable run on the first status poll
        self._open: dict | None = None

    async def request_action(self, host, title, label, action, *, focus=False, relay_peer=None):
        if not host:
            return {"ok": False, "error": "bad host"}
        binding = (host, action, label, focus)
        if self._open is not None and self._open["binding"] == binding:
            return {"ok": True, "nonce": self._open["nonce"], "attached": True}
        if self._open is not None:
            o_host, o_action = self._open["binding"][:2]
            return {"ok": False, "error": "approval_pending", "pending": [o_action, o_host]}
        self.requests.append(
            {
                "host": host,
                "title": title,
                "label": label,
                "action": action,
                "focus": focus,
                "relay_peer": relay_peer,
            }
        )
        self._open = {"nonce": f"n{len(self.requests)}", "binding": binding}
        return {"ok": True, "nonce": self._open["nonce"]}

    async def action_status(self, nonce):
        self.statuses += 1
        if self.during_hold is not None:
            hook, self.during_hold = self.during_hold, None
            await hook()
        state = self.outcome
        if state not in ("pending", "granted"):
            self._open = None
        return {"ok": True, "state": state, "expires_in_s": 0}

    async def consume_action(self, nonce, host, label, action, *, focus=False):
        self.consumes.append((nonce, host, label, action, focus))
        self._open = None
        if self.consume_reply is not None:
            return self.consume_reply
        return {"ok": True, "state": "consumed"}

    async def cancel_action(self, nonce):
        self.cancels.append(nonce)
        return {"ok": True}


def _page(label="Buy now", focused="Buy now", submit="", title="Shop"):
    page = MagicMock()
    page.url = f"https://{HOST}:8443/checkout"
    page.is_closed = MagicMock(return_value=False)
    page.title = AsyncMock(return_value=title)
    target = MagicMock()
    target.count = AsyncMock(return_value=1)
    target.evaluate = AsyncMock(
        side_effect=lambda script: submit if script == browser._NEWLINE_SUBMIT_LABEL_JS else label
    )
    page.locator = MagicMock(return_value=MagicMock(first=target))
    page.evaluate = AsyncMock(return_value=focused)
    page.keyboard = MagicMock(press=AsyncMock())
    page.mouse = MagicMock(move=AsyncMock())
    return page


@pytest.fixture
def rig(monkeypatch):
    vault = FakeVault()
    for name in ("request_action", "action_status", "consume_action", "cancel_action"):
        monkeypatch.setattr(browser.release_client, name, getattr(vault, name))
    monkeypatch.setattr(browser, "_is_remote_active", lambda: False)
    monkeypatch.setattr(browser, "_detach_dead_remote", lambda: None)
    monkeypatch.setattr(browser, "_touch", lambda *a: None)
    monkeypatch.setattr(browser.payment_context, "POLL_S", 0.01)
    monkeypatch.setattr(browser.card_fill, "relay_purchase_approval_enabled", lambda: True)
    click = AsyncMock(return_value={"clicked": "#go"})
    monkeypatch.setattr(browser, "_click_and_follow", click)
    fill = AsyncMock(return_value={"filled": "#f"})
    monkeypatch.setattr(browser, "_fill", fill)
    browser._relay_open.clear()
    browser._relay_revoked.clear()
    browser._relay_asked.clear()

    def use(page):
        monkeypatch.setattr(browser, "_active_page", page)
        return page

    yield vault, click, fill, use
    browser._relay_open.clear()  # module state: never left to a later test file
    browser._relay_revoked.clear()
    browser._relay_asked.clear()


async def test_a_purchase_click_asks_then_clicks_once_on_approve(rig):
    vault, click, _fill, use = rig
    use(_page())
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    assert result == {"clicked": "#go", "approved": True, "nonce": "n1"}
    assert vault.requests == [
        {
            "host": HOST,
            "title": "Shop",
            "label": "Buy now",
            "action": "click",
            "focus": False,
            "relay_peer": "muse",
        }
    ]
    assert vault.consumes == [("n1", HOST, "Buy now", "click", False)]
    click.assert_awaited_once()
    assert browser._relay_open == {}


async def test_the_approval_receipt_reaches_the_mcp_client(rig):
    from fastmcp import Client

    from genesis.mcp.health import mcp

    vault, click, _fill, use = rig
    use(_page())
    with request_caller(RELAYED):
        async with Client(mcp, mode="legacy") as client:
            response = await client.call_tool("browser_click", {"selector": "#go"})
    (consume,) = vault.consumes
    assert json.loads(response.content[0].text) == {
        "clicked": "#go",
        "approved": True,
        "nonce": consume[0],
    }
    click.assert_awaited_once()


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        ("denied", "relay_purchase_denied"),
        ("expired", "relay_purchase_refused"),
        ("refused", "relay_purchase_refused"),
        ("cancelled", "relay_purchase_refused"),
        ("consumed", "relay_purchase_done"),
    ],
)
async def test_every_ending_but_a_grant_does_not_click(rig, outcome, code):
    vault, click, _fill, use = rig
    vault.outcome = outcome
    use(_page())
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    assert result["code"] == code
    assert "approved" not in result and "nonce" not in result
    assert "_relay_ask" not in result
    click.assert_not_awaited()
    assert vault.consumes == []


async def test_a_ten_minute_hold_returns_approval_pending_and_a_repeat_reattaches(rig, monkeypatch):
    vault, click, _fill, use = rig
    vault.outcome = "pending"
    monkeypatch.setattr(browser, "_RELAY_HOLD_S", 0.05)
    use(_page())
    with request_caller(RELAYED):
        first = await browser.browser_click("#go")
        assert (first["code"], first["nonce"]) == ("approval_pending", "n1")
        assert "approved" not in first
        vault.outcome = "granted"  # the owner taps while the session re-calls
        second = await browser.browser_click("#go")
    assert second == {"clicked": "#go", "approved": True, "nonce": first["nonce"]}
    assert len(vault.requests) == 1, "the repeat attached: no second message"
    click.assert_awaited_once()


async def test_another_action_while_one_is_pending_names_it(rig, monkeypatch):
    vault, click, _fill, use = rig
    vault.outcome = "pending"
    monkeypatch.setattr(browser, "_RELAY_HOLD_S", 0.05)
    use(_page())
    with request_caller(RELAYED):
        await browser.browser_click("#go")
        other = await browser.browser_press_key("Enter")
    assert other["code"] == "approval_pending"
    assert f"click on {HOST}" in other["error"]


async def test_the_hold_outlives_the_tool_timeout_without_a_page_reset(rig, monkeypatch):
    vault, click, _fill, use = rig
    page = use(_page())
    monkeypatch.setattr(browser, "_TOOL_TIMEOUT_S", 0.2)

    async def slow_tap():
        await asyncio.sleep(0.5)  # longer than the tool timeout

    vault.during_hold = slow_tap
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    assert result == {"clicked": "#go", "approved": True, "nonce": "n1"}
    assert browser._active_page is page


async def test_other_tools_run_on_the_page_during_the_hold(rig):
    vault, click, _fill, use = rig
    page = use(_page(focused="Search"))
    seen = {}

    async def other_tool():
        # A different tool on the same page while the purchase waits for the tap.
        seen["key"] = await browser._impl_browser_press_key("Tab")

    vault.during_hold = other_tool
    with request_caller(RELAYED):
        await browser.browser_click("#go")
    assert seen["key"]["pressed"] == "Tab"
    page.keyboard.press.assert_awaited()


async def test_a_label_changed_after_the_grant_does_not_click(rig):
    vault, click, _fill, use = rig
    page = use(_page())
    vault.consume_reply = {"ok": False, "error": "changed", "state": "refused"}

    async def change():
        page.locator.return_value.first.evaluate.side_effect = lambda s: "Buy 3 now"

    vault.during_hold = change
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    assert result["code"] == "relay_purchase_changed"
    assert vault.consumes[0][2] == "Buy 3 now", "consumed with what the page reads now"
    click.assert_not_awaited()


async def test_two_purchase_clicks_ask_two_taps(rig):
    vault, click, _fill, use = rig
    use(_page())
    with request_caller(RELAYED):
        await browser.browser_click("#go")
        await browser.browser_click("#go")
    assert len(vault.requests) == 2
    assert click.await_count == 2


async def test_with_the_setting_off_it_is_the_refusal_exactly(rig, monkeypatch):
    vault, click, _fill, use = rig
    monkeypatch.setattr(browser.card_fill, "relay_purchase_approval_enabled", lambda: False)
    use(_page())
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    assert result == {"error": browser._REFUSE_PURCHASE, "code": "relay_purchase_refused"}
    assert vault.requests == []


async def test_a_session_that_is_not_relayed_is_untouched(rig):
    vault, click, _fill, use = rig
    use(_page())
    with request_caller(CallerContext()):
        assert await browser.browser_click("#go") == {"clicked": "#go"}
    assert vault.requests == []


async def test_a_vault_that_is_down_gives_the_refusal(rig, monkeypatch):
    vault, click, _fill, use = rig

    async def down(*a, **k):
        raise browser.release_client.ReleaseClientError("vault_unavailable")

    monkeypatch.setattr(browser.release_client, "request_action", down)
    use(_page())
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    assert result["code"] == "relay_purchase_refused"
    click.assert_not_awaited()


async def test_a_line_break_that_submits_a_purchase_asks_as_fill_enter(rig, monkeypatch):
    vault, click, fill, use = rig
    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: True)  # typed key by key
    use(_page(label="Address", submit="Place order"))
    with request_caller(RELAYED):
        result = await browser.browser_fill("#f", "a\n")
    assert result == {"filled": "#f", "approved": True, "nonce": "n1"}
    assert [(r["action"], r["label"]) for r in vault.requests] == [("fill_enter", "Place order")]
    assert vault.consumes[0][3] == "fill_enter"
    fill.assert_awaited_once()


async def test_typing_into_a_purchase_control_asks_as_a_focus_click(rig):
    vault, click, fill, use = rig
    use(_page(label="Buy now"))
    with request_caller(RELAYED):
        result = await browser.browser_fill("#f", "x")
    assert result == {"filled": "#f", "approved": True, "nonce": "n1"}
    assert (vault.requests[0]["action"], vault.requests[0]["focus"]) == ("click", True)
    assert vault.consumes[0][3:] == ("click", True)


async def test_a_key_press_asks_and_then_makes_only_the_presses_left(rig):
    vault, click, _fill, use = rig
    page = use(_page())
    page.evaluate.side_effect = ["Continue", "Buy now", "Buy now", "Buy now"]
    with request_caller(RELAYED):
        result = await browser.browser_press_key("Enter", count=2)
    assert result["pressed"] == "Enter"
    assert result["approved"] is True
    assert result["nonce"] == vault.consumes[0][0]
    assert page.keyboard.press.await_count == 2, "one before the ask, one after it"
    assert vault.consumes[0][3] == "key"


async def test_one_grant_lets_one_purchase_read_through_in_a_call(rig):
    """The approval binds one consume: a second purchase read in the same call refuses."""
    vault, click, _fill, use = rig
    page = use(_page())
    refusal = {"error": "r", "code": "relay_purchase_refused"}
    token = browser._relay_approval.set(browser._RelayApproval("n9"))
    try:
        with request_caller(RELAYED):
            first = await browser._relay_gate(page, "Buy now", "click", refusal)
            second = await browser._relay_gate(page, "Pay now", "click", refusal)
    finally:
        browser._relay_approval.reset(token)
    assert first is None and second == refusal
    assert len(vault.consumes) == 1


async def test_the_keyboard_fallback_asks_and_presses_after_the_grant(rig, monkeypatch):
    """An ask raised by the click's keyboard fallback is re-read by that same
    fallback after the grant, and the press lands."""
    vault, _click, _fill, use = rig
    page = use(_page(label="Continue", focused="Buy now"))
    stealth = MagicMock(wait_for=AsyncMock(side_effect=RuntimeError("stealth click failed")))
    page.locator = MagicMock(return_value=MagicMock(first=stealth))
    el = MagicMock(focus=AsyncMock(), evaluate=AsyncMock(side_effect=lambda s: "button"))
    page.wait_for_selector = AsyncMock(return_value=el)
    page.click = AsyncMock(side_effect=RuntimeError("Timeout 10000ms exceeded"))
    monkeypatch.setattr(browser, "_click_in_shadow_dom", AsyncMock(return_value=False))
    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: True)
    monkeypatch.setattr(browser, "_blocked_click", AsyncMock(return_value=None))
    monkeypatch.setattr(browser, "_click_was_sent", lambda err, selector: False)
    with request_caller(RELAYED):
        with pytest.raises(browser.RelayPurchaseRefused) as asked:
            await browser._stealth_click(page, "#go", timeout=10)
        ask = asked.value.result["_relay_ask"]
        assert (ask["action"], ask["label"]) == ("click", "Buy now")
        page.keyboard.press.assert_not_awaited()
        token = browser._relay_approval.set(browser._RelayApproval("n1"))
        try:
            await browser._stealth_click(page, "#go", timeout=10)
        finally:
            browser._relay_approval.reset(token)
    page.keyboard.press.assert_awaited_once_with("Enter")
    assert vault.consumes == [("n1", HOST, "Buy now", "click", False)]


async def test_the_shadow_fallback_asks_with_the_label_it_would_click(rig):
    vault, _click, _fill, use = rig
    page = use(_page())
    page.evaluate = AsyncMock(side_effect=["Buy now", "Buy now", True])
    with request_caller(RELAYED):
        with pytest.raises(browser.RelayPurchaseRefused) as asked:
            await browser._click_in_shadow_dom(page, "text=Buy")
        assert asked.value.result["_relay_ask"]["label"] == "Buy now"
        token = browser._relay_approval.set(browser._RelayApproval("n1"))
        try:
            assert await browser._click_in_shadow_dom(page, "text=Buy") is True
        finally:
            browser._relay_approval.reset(token)
    assert vault.consumes[0][2] == "Buy now"


@pytest.mark.parametrize("layer", ["_cleanup_camoufox", "_cleanup_chromium"])
async def test_closing_a_browser_layer_ends_the_asks_whose_page_is_gone(rig, monkeypatch, layer):
    vault, _click, _fill, _use = rig
    gone, open_ = MagicMock(), MagicMock()
    gone.is_closed.return_value, open_.is_closed.return_value = True, False
    browser._relay_open.update({"n1": gone, "n2": open_, "n3": None})
    for name in ("_stealth_cm", "_playwright", "_context"):
        monkeypatch.setattr(browser, name, None)
    await getattr(browser, layer)()
    assert sorted(vault.cancels) == ["n1", "n3"]
    assert browser._relay_open == {"n2": open_}


def test_the_setting_is_on_unless_exactly_false(monkeypatch):
    from genesis.payments import card_fill

    for cfg, on in [
        ({}, True),
        ({"relay_purchase_approval": {"enabled": True}}, True),
        ({"relay_purchase_approval": {"enabled": "false"}}, True),
        ({"relay_purchase_approval": {"enabled": False}}, False),
    ]:
        monkeypatch.setattr(card_fill, "_payments_config", lambda c=cfg: c)
        assert card_fill.relay_purchase_approval_enabled() is on


_SHOP = (
    "<title>Example Shop</title><form onsubmit='event.preventDefault(); window.subs++'>"
    "<input id=q><button id=buy type=button onclick='window.clicks++'>Buy now</button>"
    "<button id=next type=button onclick='window.nexts++'>Next</button>"
    "<button type=submit>Place order</button></form>"
    "<script>window.clicks=0; window.nexts=0; window.subs=0;</script>"
)


async def test_real_browser_deny_approve_and_a_second_click(monkeypatch):
    """A real page through the real click path: Deny clicks nothing, Approve
    clicks once, the next asks again, a non-purchase control is never asked
    about, and Enter on the purchase form asks."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        pytest.skip("playwright is not installed")
    vault = FakeVault()
    for name in ("request_action", "action_status", "consume_action", "cancel_action"):
        monkeypatch.setattr(browser.release_client, name, getattr(vault, name))
    monkeypatch.setattr(browser, "_is_remote_active", lambda: False)
    monkeypatch.setattr(browser, "_detach_dead_remote", lambda: None)
    monkeypatch.setattr(browser, "_touch", lambda *a: None)
    monkeypatch.setattr(browser.payment_context, "POLL_S", 0.01)
    monkeypatch.setattr(browser.card_fill, "relay_purchase_approval_enabled", lambda: True)
    async with async_playwright() as p:
        try:
            chromium = await p.chromium.launch(headless=True)
        except Exception as e:  # noqa: BLE001 - no browser binary here
            pytest.skip(f"no Playwright Chromium ({type(e).__name__})")
        try:
            page = await chromium.new_page()
            await page.route(
                f"https://{HOST}/**", lambda r: r.fulfill(body=_SHOP, content_type="text/html")
            )
            await page.goto(f"https://{HOST}/checkout")
            monkeypatch.setattr(browser, "_active_page", page)

            async def count(var):
                return await page.evaluate(f"window.{var}")

            with request_caller(RELAYED):
                vault.outcome = "denied"
                denied = await browser.browser_click("#buy")
                vault.outcome = "granted"
                first = await browser.browser_click("#buy")
                second = await browser.browser_click("#buy")
                ungated = await browser.browser_click("#next")
                await page.focus("#q")
                pressed = await browser.browser_press_key("Enter")
            assert denied["code"] == "relay_purchase_denied"
            assert "approved" not in denied and "nonce" not in denied
            assert "approved" not in ungated and "nonce" not in ungated
            for result, consume in zip((first, second, pressed), vault.consumes, strict=True):
                assert result["approved"] is True
                assert result["nonce"] == consume[0]
            assert first["nonce"] != second["nonce"]
            assert (await count("clicks"), await count("nexts"), await count("subs")) == (2, 1, 1)
            assert [(r["action"], r["label"].strip()) for r in vault.requests] == [
                ("click", "Buy now"),
                ("click", "Buy now"),
                ("click", "Buy now"),
                ("key", "Place order"),
            ]
            assert vault.requests[0]["title"] == "Example Shop"
        finally:
            await chromium.close()


_SHADOW_SHOP = (
    "<title>Example Shop</title><shop-form></shop-form><script>window.subs=0;"
    "customElements.define('shop-form', class extends HTMLElement { connectedCallback() {"
    "const root = this.attachShadow({mode: 'open'});"
    'root.innerHTML = "<form><input id=q><button type=submit>Place order</button></form>";'
    "root.querySelector('form').onsubmit = e => { e.preventDefault(); window.subs++; };"
    "} });</script>"
)


async def test_real_browser_an_approved_fill_enter_inside_a_shadow_root_submits(monkeypatch):
    """A checkout field in an open shadow root: after the grant, the fill types
    its value, still finds the field focused, and presses the one Enter."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        pytest.skip("playwright is not installed")
    vault = FakeVault()
    for name in ("request_action", "action_status", "consume_action", "cancel_action"):
        monkeypatch.setattr(browser.release_client, name, getattr(vault, name))
    monkeypatch.setattr(browser, "_is_remote_active", lambda: False)
    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: True)  # typed key by key
    monkeypatch.setattr(browser, "_detach_dead_remote", lambda: None)
    monkeypatch.setattr(browser, "_touch", lambda *a: None)
    monkeypatch.setattr(browser, "_human_delay", AsyncMock())
    monkeypatch.setattr(browser.payment_context, "POLL_S", 0.01)
    monkeypatch.setattr(browser.card_fill, "relay_purchase_approval_enabled", lambda: True)
    async with async_playwright() as p:
        try:
            chromium = await p.chromium.launch(headless=True)
        except Exception as e:  # noqa: BLE001 - no browser binary here
            pytest.skip(f"no Playwright Chromium ({type(e).__name__})")
        try:
            page = await chromium.new_page()
            await page.route(
                f"https://{HOST}/**",
                lambda r: r.fulfill(body=_SHADOW_SHOP, content_type="text/html"),
            )
            await page.goto(f"https://{HOST}/checkout")
            monkeypatch.setattr(browser, "_active_page", page)
            with request_caller(RELAYED):
                result = await browser.browser_fill("#q", "2\n")
            assert result["filled"] == "#q"
            assert result["approved"] is True
            assert result["nonce"] == vault.consumes[0][0]
            assert await page.evaluate("window.subs") == 1
            assert [r["action"] for r in vault.requests] == ["fill_enter"]
            assert len(vault.consumes) == 1
            # The check itself: the field and its host are on the focus chain,
            # and a field outside it is not.
            await page.evaluate("document.body.insertAdjacentHTML('beforeend', '<input id=o>')")
            await page.focus("#q")
            still = browser._STILL_FOCUSED_JS
            assert await page.locator("#q").evaluate(still) is True
            assert await page.locator("shop-form").evaluate(still) is True
            assert await page.locator("#o").evaluate(still) is False
            await page.focus("#o")
            assert await page.locator("#q").evaluate(still) is False
        finally:
            await chromium.close()


# -- final review: one tap, one action, in every tool ---------------------------------


async def test_the_clicks_own_fallback_passes_for_the_same_control_after_the_grant(rig):
    """The primary read consumes; the keyboard fallback then reads the same
    control in the same call and acts. Any other control still refuses."""
    vault, _click, _fill, use = rig
    page = use(_page())
    refusal = {"error": "r", "code": "relay_purchase_refused"}
    token = browser._relay_approval.set(browser._RelayApproval("n1"))
    try:
        with request_caller(RELAYED):
            first = await browser._relay_gate(page, "Buy now", "click", refusal)
            again = await browser._relay_gate(page, "Buy  now ", "click", refusal)
            other = await browser._relay_gate(page, "Place order", "click", refusal)
            as_key = await browser._relay_gate(page, "Buy now", "key", refusal)
    finally:
        browser._relay_approval.reset(token)
    assert (first, again) == (None, None)
    assert other == refusal and as_key == refusal
    assert len(vault.consumes) == 1


async def test_an_approved_click_through_the_keyboard_fallback_lands(rig, monkeypatch):
    """Through browser_click: the primary read asks, the click then falls back
    to the keyboard, and after the grant the fallback presses once."""
    vault, _click, _fill, use = rig
    page = use(_page(label="Buy now", focused="Buy now"))
    stealth = MagicMock(wait_for=AsyncMock(side_effect=RuntimeError("stealth click failed")))
    stealth.count = AsyncMock(return_value=1)
    stealth.evaluate = AsyncMock(return_value="Buy now")
    page.locator = MagicMock(return_value=MagicMock(first=stealth))
    el = MagicMock(focus=AsyncMock(), evaluate=AsyncMock(side_effect=lambda s: "button"))
    page.wait_for_selector = AsyncMock(return_value=el)
    page.click = AsyncMock(side_effect=RuntimeError("Timeout 10000ms exceeded"))
    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: True)
    monkeypatch.setattr(browser, "_blocked_click", AsyncMock(return_value=None))
    monkeypatch.setattr(browser, "_click_was_sent", lambda err, selector: False)
    token = browser._relay_approval.set(browser._RelayApproval("n1"))
    try:
        with request_caller(RELAYED):
            assert await browser._relay_purchase_refusal(page, "#go") is None
            await browser._stealth_click(page, "#go", timeout=10)
    finally:
        browser._relay_approval.reset(token)
    page.keyboard.press.assert_awaited_once_with("Enter")
    assert len(vault.consumes) == 1


async def test_a_fill_with_more_than_one_submitting_line_break_is_refused_unasked(
    rig, monkeypatch
):
    vault, _click, fill, use = rig
    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: True)  # typed key by key
    use(_page(label="Qty", submit="Buy now"))
    with request_caller(RELAYED):
        for value in ("1\n\n", "a\nb", "a\nb\n", "\r\n\r\n", "2\r\n", "\n2", "\r2"):
            result = await browser.browser_fill("#f", value)
            assert result["code"] == "relay_purchase_refused", value
            assert "exactly one line break" in result["error"]
        assert vault.requests == []
        result = await browser.browser_fill("#f", "2\r")
        assert result == {"filled": "#f", "approved": True, "nonce": "n1"}
    assert [r["action"] for r in vault.requests] == ["fill_enter"]
    fill.assert_awaited_once()


async def test_an_approved_key_press_stops_after_the_approved_press(rig):
    vault, _click, _fill, use = rig
    page = use(_page())  # every press reads "Buy now"
    with request_caller(RELAYED):
        result = await browser.browser_press_key("Enter", count=3)
    assert (result["pressed"], result["count"]) == ("Enter", 1)
    assert page.keyboard.press.await_count == 1
    assert len(vault.consumes) == 1


async def test_the_count_after_a_grant_includes_the_presses_before_it(rig):
    vault, _click, _fill, use = rig
    page = use(_page())
    page.evaluate.side_effect = ["Continue", "Buy now", "Buy now"]
    with request_caller(RELAYED):
        result = await browser.browser_press_key("Enter", count=3)
    assert result["count"] == 2  # one before the ask, the approved one, then stop
    assert page.keyboard.press.await_count == 2


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        ({"ok": False, "error": "changed", "state": "refused"}, "relay_purchase_changed"),
        ({"ok": False, "error": "not granted", "state": "expired"}, "relay_purchase_refused"),
        ({"ok": False, "error": "not granted", "state": "consumed"}, "relay_purchase_done"),
    ],
)
async def test_a_failed_consume_maps_to_the_spec_results(rig, reply, code):
    vault, click, _fill, use = rig
    use(_page())
    vault.consume_reply = reply
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    assert result["code"] == code
    assert "approved" not in result and "nonce" not in result
    click.assert_not_awaited()


@pytest.mark.parametrize("completed", [False, True])
async def test_a_result_after_consume_keeps_its_error_or_warning(rig, completed):
    vault, click, _fill, use = rig
    use(_page())
    click.return_value = (
        {"clicked": "#go", "warning": "Popup opened before click timed out"}
        if completed else {"error": "Click may already have taken effect"}
    )
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    (consume,) = vault.consumes
    if completed:
        assert result == {
            "clicked": "#go",
            "warning": "Popup opened before click timed out",
            "approved": True,
            "nonce": consume[0],
        }
    else:
        assert result == {"error": "Click may already have taken effect"}
    click.assert_awaited_once()


async def test_the_keep_alive_touches_only_the_page_that_asked(rig, monkeypatch):
    vault, _click, _fill, use = rig
    asked = use(_page())
    other = _page()
    moved = []

    async def keep_alive(pages):
        moved.extend(pages)

    monkeypatch.setattr(browser.payment_context, "keep_alive", keep_alive)
    monkeypatch.setattr(browser.payment_context, "KEEPALIVE_S", 0.0)
    vault.outcome = "pending"
    monkeypatch.setattr(browser, "_RELAY_HOLD_S", 0.05)
    with request_caller(RELAYED):
        await browser.browser_click("#go")
    assert moved and all(p is asked for p in moved)
    moved.clear()

    async def navigate_away():
        monkeypatch.setattr(browser, "_active_page", other)

    vault.during_hold = navigate_away
    with request_caller(RELAYED):
        await browser.browser_click("#go")
    assert moved == [], "the page that asked is no longer driven: nothing is touched"


# -- Codex round 1 ------------------------------------------------------------


async def test_long_page_text_is_cut_so_the_ask_fits_the_vaults_line(rig, monkeypatch):
    """The vault reads one line of at most 4096 bytes: a long title or label
    still reaches the owner, and the consume carries the same cut label."""
    import json

    from genesis.payments import vault_service

    vault, click, _fill, use = rig
    label = "Buy now " + "\U0001f6d2" * 5000  # each escapes to 12 bytes of JSON
    long_host = "a" * 63 + "." + "b" * 63 + "." + "c" * 63 + "." + "d" * 56 + ".shop"
    page = use(_page(label=label, focused=label, title="\U0001f6d2" * 5000))
    page.url = f"https://{long_host}/checkout"
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    assert result == {"clicked": "#go", "approved": True, "nonce": "n1"}
    (sent,) = vault.requests
    assert len(sent["label"]) == len(sent["title"]) == browser._RELAY_TEXT_CHARS
    assert sent["host"] == long_host and len(long_host) == 253
    wire = []  # the real client's request line, as release_client._ask writes it

    async def ask(payload, *_a):
        wire.append((json.dumps(payload) + "\n").encode())
        return {"ok": True}

    monkeypatch.setattr(release_client, "_ask", ask)
    peer = "m" * 64  # the longest peer id identifier() admits
    await _REAL_REQUEST_ACTION(
        sent["host"], sent["title"], sent["label"], "fill_enter", focus=True, relay_peer=peer
    )
    assert len(wire[0]) <= vault_service._MAX_REQUEST, len(wire[0])
    assert vault.consumes == [("n1", long_host, sent["label"], "click", False)]
    click.assert_awaited_once()


@pytest.mark.parametrize("host", ["a" * 250 + ".shop", "bücher.shop"])
async def test_a_host_the_vault_cannot_take_is_refused(rig, host):
    vault, click, _fill, use = rig
    page = use(_page())
    page.url = f"https://{host}/checkout"
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    assert result["code"] == "relay_purchase_refused"  # the vault refuses it: bad host
    click.assert_not_awaited()


async def test_a_page_that_closes_during_the_hold_ends_its_ask(rig, monkeypatch):
    vault, click, _fill, use = rig
    page = use(_page())
    vault.outcome = "pending"
    monkeypatch.setattr(browser, "_RELAY_HOLD_S", 5.0)

    async def close_popup():
        page.is_closed.return_value = True

    vault.during_hold = close_popup
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    assert result["code"] == "relay_purchase_refused"
    assert vault.cancels == ["n1"]
    assert browser._relay_open == {}
    click.assert_not_awaited()


async def test_a_new_ask_first_ends_an_earlier_ask_whose_page_has_closed(rig, monkeypatch):
    vault, _click, _fill, use = rig
    gone = _page()
    gone.is_closed.return_value = True
    browser._relay_open["n0"] = gone
    use(_page())
    with request_caller(RELAYED):
        await browser.browser_click("#go")
    assert vault.cancels == ["n0"]
    assert "n0" not in browser._relay_open


async def test_a_padded_label_is_collapsed_before_the_cut(rig):
    vault, _click, _fill, use = rig
    label = "\n" + " " * 300 + "Place   order\n" + " " * 300
    use(_page(label=label, focused=label))
    with request_caller(RELAYED):
        await browser.browser_click("#go")
    assert vault.requests[0]["label"] == "Place order"
    assert vault.consumes[0][2] == "Place order"


async def test_an_ask_whose_cancel_fails_stays_tracked_for_the_next_sweep(rig, monkeypatch):
    vault, _click, _fill, _use = rig
    gone = _page()
    gone.is_closed.return_value = True
    browser._relay_open["n0"] = gone
    monkeypatch.setattr(
        browser.release_client,
        "cancel_action",
        AsyncMock(side_effect=browser.release_client.ReleaseClientError("down")),
    )
    await browser._cancel_open_relay_asks()
    assert "n0" in browser._relay_open
    monkeypatch.setattr(browser.release_client, "cancel_action", vault.cancel_action)
    await browser._cancel_open_relay_asks()
    assert vault.cancels == ["n0"] and "n0" not in browser._relay_open


async def test_an_approved_fill_types_exactly_one_enter(rig, monkeypatch):
    """Through the real key-by-key typing: one approval, one Enter key down."""
    vault, _click, _fill, use = rig
    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: True)
    monkeypatch.setattr(browser, "_fill", _REAL_FILL)
    monkeypatch.setattr(browser.asyncio, "sleep", AsyncMock())
    page = use(_page(label="Qty", submit="Buy now"))
    page.fill, page.click = AsyncMock(), AsyncMock()
    page.keyboard.down, page.keyboard.up = AsyncMock(), AsyncMock()
    with request_caller(RELAYED):
        assert (await browser.browser_fill("#f", "2\n"))["filled"] == "#f"
        refused = await browser.browser_fill("#f", "2\r\n")
    assert refused["code"] == "relay_purchase_refused"
    downs = [c.args[0] for c in page.keyboard.down.await_args_list]
    assert downs == ["2"]  # typed without its break; the CRLF value typed nothing
    page.keyboard.press.assert_awaited_once_with("Enter")  # the one approved Enter
    assert len(vault.consumes) == 1


@pytest.mark.parametrize("key", ["Enter+Enter", "\n+\r", "Enter+a", "Space+Enter", " +Enter"])
async def test_a_key_string_pressing_more_than_one_submit_or_one_early_is_refused_unasked(
    rig, key
):
    """keyboard.press keys down every "+" token: one approval covers one
    submitting key, pressed last."""
    vault, _click, _fill, use = rig
    page = use(_page())
    with request_caller(RELAYED):
        result = await browser.browser_press_key(key)
    assert result["code"] == "relay_purchase_refused"
    assert "single submitting key" in result["error"]
    assert vault.requests == []
    page.keyboard.press.assert_not_awaited()


async def test_a_modifier_then_enter_still_asks_and_a_plain_page_is_untouched(rig):
    vault, _click, _fill, use = rig
    page = use(_page())
    with request_caller(RELAYED):
        assert (await browser.browser_press_key("Shift+Enter"))["pressed"] == "Shift+Enter"
    assert [r["action"] for r in vault.requests] == ["key"]
    page = use(_page(focused="Search"))
    with request_caller(RELAYED):
        assert (await browser.browser_press_key("Enter+a"))["pressed"] == "Enter+a"
    page.keyboard.press.assert_awaited_once_with("Enter+a")


def test_key_tokens_matches_playwrights_split():
    assert browser._key_tokens("Control+Shift+Enter") == ["Control", "Shift", "Enter"]
    assert browser._key_tokens("+") == ["+"]
    assert browser._key_tokens("Control++") == ["Control", "+"]
    assert browser._key_tokens("\n+\r") == ["\n", "\r"]


# -- round 2: act right after the check the owner approved ----------------------------


async def test_an_approved_click_delays_before_the_consume_not_after(rig, monkeypatch):
    vault, click, _fill, use = rig
    use(_page())
    events = []
    monkeypatch.setattr(browser, "_human_delay", AsyncMock(side_effect=lambda: events.append("delay")))
    consume = vault.consume_action

    async def consume_logged(*a, **k):
        events.append("consume")
        return await consume(*a, **k)

    monkeypatch.setattr(browser.release_client, "consume_action", consume_logged)
    click.side_effect = lambda *a, **k: events.append("click") or {"clicked": "#go"}
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
        assert result == {"clicked": "#go", "approved": True, "nonce": "n1"}
    assert events == ["delay", "consume", "click"]
    assert click.await_args_list[-1].kwargs == {"delay": False}


async def test_an_approved_fill_types_then_consumes_then_presses_enter(rig, monkeypatch):
    vault, _click, fill, use = rig
    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: True)
    page = use(_page(label="Qty", submit="Buy now"))
    events = []
    fill.side_effect = lambda p, sel, value: events.append(("type", value)) or {"filled": sel}
    consume = vault.consume_action

    async def consume_logged(*a, **k):
        events.append("consume")
        return await consume(*a, **k)

    monkeypatch.setattr(browser.release_client, "consume_action", consume_logged)
    page.keyboard.press.side_effect = lambda key: events.append(("press", key))
    with request_caller(RELAYED):
        result = await browser.browser_fill("#f", "2\n")
        assert result == {"filled": "#f", "approved": True, "nonce": "n1"}
    assert events == [("type", "2"), "consume", ("press", "Enter")]


async def test_an_approved_fill_whose_form_changed_after_typing_presses_nothing(rig, monkeypatch):
    vault, _click, _fill, use = rig
    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: True)
    page = use(_page(label="Qty", submit="Buy now"))
    vault.consume_reply = {"ok": False, "error": "changed", "state": "refused"}
    with request_caller(RELAYED):
        result = await browser.browser_fill("#f", "2\n")
    assert result["code"] == "relay_purchase_changed"
    page.keyboard.press.assert_not_awaited()


async def test_switching_off_during_the_hold_ends_the_grant_unused(rig, monkeypatch):
    vault, click, _fill, use = rig
    use(_page())

    async def switch_off():
        monkeypatch.setattr(browser.card_fill, "relay_purchase_approval_enabled", lambda: False)

    vault.during_hold = switch_off
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    assert result["code"] == "relay_purchase_refused"
    assert vault.cancels == ["n1"] and vault.consumes == []
    click.assert_not_awaited()


async def test_a_grant_for_a_page_the_tools_left_does_not_act_on_the_new_one(rig, monkeypatch):
    vault, click, _fill, use = rig
    use(_page())
    other = _page()

    async def move():
        monkeypatch.setattr(browser, "_active_page", other)

    vault.during_hold = move
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    assert result["code"] == "relay_purchase_changed"
    assert vault.cancels == ["n1"] and vault.consumes == []
    click.assert_not_awaited()


async def test_a_pending_key_ask_reports_the_presses_already_made(rig, monkeypatch):
    vault, _click, _fill, use = rig
    page = use(_page())
    page.evaluate.side_effect = ["Continue", "Buy now"]
    vault.outcome = "pending"
    monkeypatch.setattr(browser, "_RELAY_HOLD_S", 0.05)
    with request_caller(RELAYED):
        result = await browser.browser_press_key("Enter", count=3)
    assert result["code"] == "approval_pending"
    assert result["pressed_before_refusal"] == 1


async def test_an_unanswered_vault_keeps_the_ask_tracked(rig, monkeypatch):
    vault, click, _fill, use = rig
    use(_page())
    monkeypatch.setattr(
        browser.release_client,
        "action_status",
        AsyncMock(side_effect=browser.release_client.ReleaseClientError("down")),
    )
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    assert result["code"] == "relay_purchase_refused"
    assert "n1" in browser._relay_open
    click.assert_not_awaited()


async def test_tinyfish_cleanup_deletes_the_remote_session_before_the_ask_sweep(monkeypatch):
    import sys
    import types

    events = []
    fake = types.ModuleType("genesis.providers.tinyfish_client")

    async def delete(session_id):
        events.append("delete")

    fake.browser_session_delete = delete
    monkeypatch.setitem(sys.modules, "genesis.providers.tinyfish_client", fake)
    monkeypatch.setattr(browser, "_cancel_open_relay_asks", AsyncMock(side_effect=lambda: events.append("sweep")))
    for name in ("_tinyfish_pw", "_tinyfish_browser", "_tinyfish_page"):
        monkeypatch.setattr(browser, name, None)
    monkeypatch.setattr(browser, "_tinyfish_session_id", "s" * 16)
    await browser._cleanup_tinyfish()
    assert events == ["delete", "sweep"]


# -- round 2 review: only a consumed grant acts --------------------------------------


async def test_an_approved_fill_whose_form_no_longer_reads_as_a_purchase_presses_nothing(
    rig, monkeypatch
):
    vault, _click, fill, use = rig
    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: True)
    page = use(_page(label="Qty", submit="Buy now"))

    async def checkout_gone():
        page.locator.return_value.first.evaluate.side_effect = (
            lambda script: "Next" if script == browser._NEWLINE_SUBMIT_LABEL_JS else "Qty"
        )

    vault.during_hold = checkout_gone
    with request_caller(RELAYED):
        result = await browser.browser_fill("#f", "2\n")
    assert result["code"] == "relay_purchase_changed"
    page.keyboard.press.assert_not_awaited()
    assert vault.consumes == [] and vault.cancels == ["n1"]  # the grant ends unused


async def test_an_approved_fill_whose_focus_moved_after_typing_presses_nothing(rig, monkeypatch):
    vault, _click, _fill, use = rig
    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: True)
    page = use(_page(label="Qty", submit="Buy now"))
    target = page.locator.return_value.first

    def read(script):
        if script == browser._NEWLINE_SUBMIT_LABEL_JS:
            return "Buy now"
        return False if "activeElement" in script else "Qty"

    target.evaluate.side_effect = read
    with request_caller(RELAYED):
        result = await browser.browser_fill("#f", "2\n")
    assert result["code"] == "relay_purchase_changed"
    page.keyboard.press.assert_not_awaited()
    assert vault.consumes == [] and vault.cancels == ["n1"]


async def test_a_field_and_a_submit_that_both_read_as_a_purchase_is_refused_unasked(
    rig, monkeypatch
):
    vault, _click, fill, use = rig
    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: True)
    use(_page(label="Buy now", submit="Buy now"))
    with request_caller(RELAYED):
        result = await browser.browser_fill("#f", "2\n")
    assert result["code"] == "relay_purchase_refused"
    assert "both read as a purchase" in result["error"]
    assert vault.requests == []
    fill.assert_not_awaited()


@pytest.mark.parametrize("key", ["Tab+Enter", "Tab+Space", "a+Enter"])
async def test_a_key_before_the_submit_is_refused_whatever_the_focus_reads(rig, key):
    vault, _click, _fill, use = rig
    page = use(_page(focused="Search"))
    with request_caller(RELAYED):
        result = await browser.browser_press_key(key)
    assert result["code"] == "relay_purchase_refused"
    assert vault.requests == []
    page.keyboard.press.assert_not_awaited()


async def test_an_approved_press_that_no_longer_reads_as_a_purchase_presses_nothing(rig):
    vault, _click, _fill, use = rig
    page = use(_page())
    page.evaluate.side_effect = ["Buy now", "Continue"]  # the ask, then the re-read
    with request_caller(RELAYED):
        result = await browser.browser_press_key("Enter")
    assert result["code"] == "relay_purchase_changed"
    page.keyboard.press.assert_not_awaited()
    assert vault.consumes == [] and vault.cancels == ["n1"]


async def test_a_click_rerun_that_consumed_nothing_ends_its_grant(rig):
    vault, click, _fill, use = rig
    page = use(_page())
    target = page.locator.return_value.first

    async def relabel():
        target.evaluate.side_effect = lambda script: "Continue"

    vault.during_hold = relabel
    with request_caller(RELAYED):
        result = await browser.browser_click("#go")
    assert result["code"] == "relay_purchase_changed"  # the main read asked: it must consume
    assert "approved" not in result and "nonce" not in result
    click.assert_not_awaited()
    assert vault.consumes == [] and vault.cancels == ["n1"]


async def test_a_grant_whose_cancel_failed_is_never_reattached(rig, monkeypatch):
    vault, click, _fill, use = rig
    use(_page())
    other = _page()

    async def move():
        monkeypatch.setattr(browser, "_active_page", other)

    vault.during_hold = move
    monkeypatch.setattr(
        browser.release_client,
        "cancel_action",
        AsyncMock(side_effect=browser.release_client.ReleaseClientError("down")),
    )
    with request_caller(RELAYED):
        assert (await browser.browser_click("#go"))["code"] == "relay_purchase_changed"
        # The vault still holds the grant: a re-call re-attaches to it.
        vault._open = {"nonce": "n1", "binding": (HOST, "click", "Buy now", False)}
        again = await browser.browser_click("#go")
    assert again["code"] == "relay_purchase_refused"
    assert vault.consumes == []
    click.assert_not_awaited()


# -- round 3 ---------------------------------------------------------------------------


async def test_a_deny_between_calls_reaches_the_repeat(rig, monkeypatch):
    """The call returned approval_pending; the owner denied before the repeat."""
    vault, click, _fill, use = rig
    use(_page())
    vault.outcome = "pending"
    monkeypatch.setattr(browser, "_RELAY_HOLD_S", 0.05)
    with request_caller(RELAYED):
        assert (await browser.browser_click("#go"))["code"] == "approval_pending"
        vault.outcome, vault._open = "denied", None  # the vault ended it on the Deny
        again = await browser.browser_click("#go")
    assert again["code"] == "relay_purchase_denied"
    assert len(vault.requests) == 1  # no second prompt to the owner
    assert "n1" not in browser._relay_open
    click.assert_not_awaited()


async def test_a_repeat_after_an_expired_ask_asks_again(rig, monkeypatch):
    vault, _click, _fill, use = rig
    use(_page())
    vault.outcome = "pending"
    monkeypatch.setattr(browser, "_RELAY_HOLD_S", 0.05)
    with request_caller(RELAYED):
        await browser.browser_click("#go")
        vault.outcome, vault._open = "expired", None

        async def grant():
            vault.outcome = "granted"

        vault.during_hold = grant
        result = await browser.browser_click("#go")
    assert result == {"clicked": "#go", "approved": True, "nonce": "n2"}
    assert len(vault.requests) == 2


async def test_an_approved_focus_click_whose_field_changed_types_nothing(rig):
    """The fill's focus click asked; in the re-run its read no longer sees the
    purchase: nothing is clicked or typed, and the grant ends unused."""
    vault, _click, fill, use = rig
    page = use(_page(label="Buy now"))
    target = page.locator.return_value.first

    async def relabel():
        target.evaluate.side_effect = lambda script: "Qty"

    vault.during_hold = relabel
    with request_caller(RELAYED):
        result = await browser.browser_fill("#f", "2")
    assert result["code"] == "relay_purchase_changed"
    fill.assert_not_awaited()
    assert vault.consumes == [] and vault.cancels == ["n1"]
