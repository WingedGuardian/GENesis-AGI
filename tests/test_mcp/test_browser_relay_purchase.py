"""Relayed sessions refuse purchase-like browser controls (browser.py)."""

import os
from dataclasses import replace

import pytest

from genesis import caller_context as cc
from genesis.caller_context import CallerContext, request_caller
from genesis.cc.direct_session import DirectSessionRequest
from genesis.cc.managed_session import fingerprint
from genesis.mcp.health import browser

RELAYED = CallerContext(owner_relay=True)


@pytest.mark.parametrize(
    ("label", "purchase"),
    [
        ("Place order", True),
        ("Place your order", True),
        ("Buy now", True),
        ("Pay $12.99", True),
        ("Proceed to checkout", True),
        ("Submit order", True),
        ("Complete purchase", True),
        ("Start your free trial", True),
        ("Subscribe", True),
        ("Sign in with PayPal", False),
        ("Payment details", False),
        ("Sign in", False),
        ("Add to list", False),
        ("Next", False),
    ],
)
def test_purchase_words(label, purchase):
    assert bool(browser._PURCHASE_WORDS.search(label)) is purchase


class _Target:
    def __init__(self, label="", count=1, error=None, late=False, wait_error=None):
        self.label, self.n, self.error, self.read = label, count, error, False
        self.late, self.waited, self.wait_error = late, None, wait_error

    async def count(self):
        return self.n

    async def wait_for(self, state="attached", timeout=None):
        self.waited = timeout
        if self.wait_error:
            raise self.wait_error
        if not self.n and not self.late:
            raise TimeoutError("not attached")

    async def evaluate(self, script):
        self.read = True
        if self.error:
            raise self.error
        return self.label


class _Page:
    def __init__(self, target=None, focused=""):
        self.target, self.focused = target, focused

    def locator(self, selector):
        return type("L", (), {"first": self.target})()

    async def evaluate(self, script, *args):
        if isinstance(self.focused, Exception):
            raise self.focused
        return self.focused


@pytest.mark.asyncio
async def test_a_relayed_click_on_a_purchase_control_is_refused():
    with request_caller(RELAYED):
        refused = await browser._relay_purchase_refusal(_Page(_Target("Place order")), "#go")
        allowed = await browser._relay_purchase_refusal(_Page(_Target("Sign in")), "#go")
    assert refused["code"] == "relay_purchase_refused" and allowed is None


@pytest.mark.asyncio
async def test_a_control_that_renders_late_is_still_read():
    """The click waits for its target to attach, so the check waits too."""
    target = _Target("Place order", count=0, late=True)
    with request_caller(RELAYED):
        refused = await browser._relay_purchase_refusal(_Page(target), "#go")
    assert refused["code"] == "relay_purchase_refused"
    assert target.waited == 10000  # the click's own attach timeout


@pytest.mark.asyncio
async def test_the_shadow_dom_fallback_reads_what_it_would_click():
    from unittest.mock import AsyncMock, MagicMock

    page = MagicMock(evaluate=AsyncMock(return_value="Place order"))
    with request_caller(RELAYED), pytest.raises(browser.RelayPurchaseRefused):
        await browser._click_in_shadow_dom(page, "button.go")
    assert page.evaluate.await_count == 1  # read, never clicked
    page.evaluate = AsyncMock(side_effect=["Continue", True])
    with request_caller(RELAYED):
        assert await browser._click_in_shadow_dom(page, "button.go") is True
    assert page.evaluate.await_args.args[1] == ["button.go", False]


@pytest.mark.asyncio
async def test_outside_a_relay_nothing_is_read_or_refused():
    target = _Target("Place order")
    with request_caller(CallerContext()):
        assert await browser._relay_purchase_refusal(_Page(target), "#go") is None
        assert await browser._relay_key_refusal(_Page(focused="Pay"), "Enter") is None
        assert await browser._relay_fill_refusal(_Page(target), "#f", "a\nb") is None
    assert not target.read


@pytest.mark.asyncio
async def test_a_target_that_never_attaches_is_not_clicked_unread():
    """The click would keep waiting after the check gave up, and click what
    attaches later unread: so a relayed click on a target that has not appeared
    stops here instead, with a refusal that says it can be retried."""
    with request_caller(RELAYED):
        # The shadow-DOM read finds nothing either (None).
        result = await browser._relay_purchase_refusal(_Page(_Target(count=0), focused=None), "#x")
    assert result is not None and result["code"] == "relay_target_missing"
    assert "retry" in result["error"].lower()


@pytest.mark.asyncio
async def test_a_wait_that_fails_without_timing_out_is_allowed():
    """Only a timeout means the target is missing; any other error is unreadable."""
    target = _Target(count=0, wait_error=RuntimeError("page closed"))
    with request_caller(RELAYED):
        assert await browser._relay_purchase_refusal(_Page(target, focused=None), "#x") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("shadow", "code"),
    [
        ("Place order", "relay_purchase_refused"),  # found by the shadow walk: read
        ("Continue", None),  # found and benign: the shadow fallback may click it
        (None, "relay_target_missing"),  # found nowhere
        (RuntimeError("detached"), None),  # the walk failed: unreadable, allowed
    ],
)
async def test_a_target_only_the_shadow_walk_finds_is_read(shadow, code):
    with request_caller(RELAYED):
        result = await browser._relay_purchase_refusal(
            _Page(_Target(count=0), focused=shadow), "#x"
        )
    assert (result or {}).get("code") == code


@pytest.mark.asyncio
async def test_browser_fill_reads_a_target_only_the_shadow_walk_finds(tool_page, monkeypatch):
    from unittest.mock import AsyncMock

    fill = AsyncMock(return_value={"filled": "#f"})
    monkeypatch.setattr(browser, "_fill", fill)
    page = tool_page(_tool_page(focused="Place order"))
    target = page.locator.return_value.first
    target.count = AsyncMock(return_value=0)
    target.wait_for = AsyncMock(side_effect=TimeoutError("not attached"))
    with request_caller(RELAYED):
        result = await browser._impl_browser_fill("#f", "anything")
    assert result["code"] == "relay_purchase_refused"
    fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_best_effort_a_missing_or_unreadable_control_is_allowed():
    """Functionality first: the check refuses only on a positive match, and a
    target that is there but cannot be read is allowed."""
    with request_caller(RELAYED):
        assert (
            await browser._relay_purchase_refusal(
                _Page(_Target(error=RuntimeError("detached"))), "#x"
            )
            is None
        )
        assert await browser._relay_purchase_refusal(_Page(_Target(None)), "iframe") is None
        assert (
            await browser._relay_key_refusal(_Page(focused=RuntimeError("gone")), "Enter") is None
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "focused", "refused"),
    [
        ("Enter", "email Place order", True),
        ("Control+Enter", "Place order", True),
        ("Space", "Buy now", True),
        ("\n", "Place order", True),
        ("\r", "Place order", True),
        ("Enter", "Search", False),
        ("a", "Place order", False),
        ("Tab", "Place order", False),
    ],
)
async def test_a_relayed_submitting_key_press_on_a_purchase_form_is_refused(key, focused, refused):
    with request_caller(RELAYED):
        result = await browser._relay_key_refusal(_Page(focused=focused), key)
    assert (result is not None) is refused


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "submits", "refused"),
    [
        ("line one\nline two", "Place order", True),
        ("line one\nline two", "Search", False),
        ("line one\nline two", "", False),
        ("line one\nline two", RuntimeError("detached"), False),
        ("one line", "Place order", False),
    ],
)
async def test_a_relayed_line_break_is_refused_only_where_it_submits_a_purchase(
    value, submits, refused, monkeypatch
):
    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: True)  # typed key by key
    target = _Target(submits) if not isinstance(submits, Exception) else _Target(error=submits)
    with request_caller(RELAYED):
        result = await browser._relay_fill_refusal(_Page(target), "#f", value)
    assert (result is not None) is refused


def test_the_flag_is_read_from_the_environment_and_cleared_for_a_shared_service(monkeypatch):
    monkeypatch.setenv(cc.OWNER_RELAY_ENV, "1")
    assert cc.caller_context_from_env().owner_relay is True
    monkeypatch.setenv(cc.OWNER_RELAY_ENV, "0")
    assert cc.caller_context_from_env().owner_relay is False
    assert cc.OWNER_RELAY_ENV in cc.IDENTITY_ENV_VARS
    # A caller of unknown scope is treated as relayed: purchases are refused.
    assert cc._LOST_SCOPE_CALLER.owner_relay is True


def test_the_relay_peer_is_read_from_the_environment_and_cleared_for_a_shared_service(
    monkeypatch,
):
    monkeypatch.setenv(cc.RELAY_PEER_ENV, "muse")
    assert cc.caller_context_from_env().relay_peer == "muse"
    monkeypatch.setenv(cc.RELAY_PEER_ENV, "")
    assert cc.caller_context_from_env().relay_peer is None
    assert cc.RELAY_PEER_ENV in cc.IDENTITY_ENV_VARS


def _managed(**changes):
    return DirectSessionRequest(
        prompt="p",
        profile="interact",
        source_tag="agent_api",
        caller_context="agent_api:x",
        timeout_s=60,
        managed=True,
        notify=False,
        **changes,
    )


def test_owner_relay_is_validated_and_kept_out_of_the_default_fingerprint():
    plain = _managed()
    relayed = replace(plain, owner_relay=True)
    assert fingerprint(plain) != fingerprint(relayed)
    for bad in ({"owner_relay": 1}, {"owner_relay": True, "managed": False}):
        with pytest.raises(ValueError):
            replace(plain, **bad) if "managed" not in bad else DirectSessionRequest(
                prompt="p", owner_relay=True
            )


def test_relay_peer_needs_owner_relay_and_a_peer_identifier():
    plain = _managed()
    assert fingerprint(plain) == fingerprint(replace(plain, relay_peer=None))
    relayed = replace(plain, owner_relay=True, relay_peer="muse")
    assert fingerprint(relayed) != fingerprint(replace(plain, owner_relay=True))
    with pytest.raises(ValueError):
        replace(plain, relay_peer="muse")  # no owner_relay
    with pytest.raises(ValueError):
        replace(plain, owner_relay=True, relay_peer="Muse!")


def test_a_relayed_invocation_carries_the_relay_peer():
    from tests.test_cc.test_direct_session_profiles import _make_runner

    runner = _make_runner()
    relayed = runner._build_invocation(_managed(owner_relay=True, relay_peer="muse"), "s")
    assert relayed.env_overrides == {cc.OWNER_RELAY_ENV: "1", cc.RELAY_PEER_ENV: "muse"}


def test_only_a_relayed_request_sets_the_flag_on_its_invocation():
    from tests.test_cc.test_direct_session_profiles import _make_runner

    runner = _make_runner()
    plain = runner._build_invocation(_managed(), "s")
    relayed = runner._build_invocation(_managed(owner_relay=True), "s")
    assert not (plain.env_overrides or {}).get(cc.OWNER_RELAY_ENV)
    assert relayed.env_overrides == {cc.OWNER_RELAY_ENV: "1"}
    assert os.environ.get(cc.OWNER_RELAY_ENV) != "1"


def test_the_health_mcp_entry_has_no_env_block_to_replace_the_inherited_flag():
    """The flag reaches the browser tool because stdio MCP servers inherit the
    session environment; an explicit env block could override or drop it."""
    import json
    from pathlib import Path

    template = json.loads(Path("config/mcp.json.template").read_text())
    servers = template.get("mcpServers", template)
    assert "env" not in servers["genesis-health"]


# --- the tools themselves, so removing a call site fails a test ---


def _tool_page(label="Place order", focused="Place order", submit=""):
    from unittest.mock import AsyncMock, MagicMock

    page = MagicMock()
    page.url = "https://shop.example/checkout"
    page.is_closed = MagicMock(return_value=False)
    target = MagicMock()
    target.count = AsyncMock(return_value=1)
    target.evaluate = AsyncMock(
        side_effect=lambda script: submit if script == browser._NEWLINE_SUBMIT_LABEL_JS else label
    )
    page.locator = MagicMock(return_value=MagicMock(first=target))
    page.evaluate = AsyncMock(return_value=focused)
    page.keyboard = MagicMock(press=AsyncMock())
    return page


@pytest.fixture
def tool_page(monkeypatch):
    monkeypatch.setattr(browser, "_is_remote_active", lambda: False)
    monkeypatch.setattr(browser, "_detach_dead_remote", lambda: None)
    monkeypatch.setattr(browser, "_touch", lambda: None)

    def use(page):
        monkeypatch.setattr(browser, "_active_page", page)
        return page

    return use


@pytest.mark.asyncio
async def test_browser_click_refuses_a_purchase_before_clicking(tool_page, monkeypatch):
    from unittest.mock import AsyncMock

    click = AsyncMock(return_value={"clicked": "#go"})
    monkeypatch.setattr(browser, "_click_and_follow", click)
    tool_page(_tool_page())
    with request_caller(RELAYED):
        result = await browser._impl_browser_click("#go")
    assert result["code"] == "relay_purchase_refused"
    click.assert_not_awaited()
    with request_caller(CallerContext()):
        await browser._impl_browser_click("#go")
    click.assert_awaited_once()


@pytest.mark.asyncio
async def test_browser_press_key_refuses_enter_on_a_purchase_form(tool_page):
    page = tool_page(_tool_page())
    with request_caller(RELAYED):
        result = await browser._impl_browser_press_key("Enter")
    assert result["code"] == "relay_purchase_refused"
    page.keyboard.press.assert_not_awaited()


@pytest.mark.asyncio
async def test_browser_press_key_checks_before_every_press(tool_page):
    page = tool_page(_tool_page())
    page.evaluate.side_effect = ["Continue", "Place order"]
    with request_caller(RELAYED):
        result = await browser._impl_browser_press_key("Enter", count=2)
    assert result["code"] == "relay_purchase_refused"
    assert page.keyboard.press.await_count == 1
    assert result["pressed_before_refusal"] == 1


@pytest.mark.asyncio
async def test_browser_fill_refuses_a_line_break_that_submits_a_purchase(tool_page, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: True)  # typed key by key

    fill = AsyncMock(return_value={"filled": "#f"})
    monkeypatch.setattr(browser, "_fill", fill)
    tool_page(_tool_page(label="About you", submit="Place order"))
    with request_caller(RELAYED):
        result = await browser._impl_browser_fill("#f", "a\nb")
    assert result["code"] == "relay_purchase_refused"
    fill.assert_not_awaited()
    tool_page(_tool_page(label="About you", submit="Send message"))
    with request_caller(RELAYED):
        await browser._impl_browser_fill("#f", "a\nb")
    fill.assert_awaited_once()


# --- the page scripts, in a real DOM (skipped where Chromium is absent) ---


@pytest.fixture(scope="module")
def real_page():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        pytest.skip("playwright is not installed")
    with sync_playwright() as p:
        try:
            chromium = p.chromium.launch(headless=True)
        except Exception as e:  # noqa: BLE001 - no browser binary here
            pytest.skip(f"no Playwright Chromium ({type(e).__name__})")
        yield chromium.new_page()
        chromium.close()


@pytest.mark.parametrize(
    ("html", "selector", "purchase"),
    [
        ("<button><span>Blue shoe</span><span>Buy now $19</span></button>", "button", True),
        ("<input type=submit value='Place order'>", "input", True),
        ("<a href=#><img alt='Checkout'></a>", "img", True),
        ("<span id=l>Pay</span><button aria-labelledby=l>&rarr;</button>", "button", True),
        ("<button>Sign in with PayPal</button>", "button", False),
        ("<input value='buy groceries'>", "input", False),
        ("<label>Pay <input type=text></label>", "input", False),
        ("<textarea>Place order notes</textarea>", "textarea", False),
        ("<div contenteditable>Buy now</div>", "div", False),
        ("<div contenteditable><button>Buy now</button></div>", "button", True),
        ("<button>Buy now <span contenteditable>x</span></button>", "span", True),
        # #5023 item 2: a toggle or a choice is never refused for its label.
        ("<label><input type=checkbox> Subscribe</label>", "input", False),
        ("<label><input type=radio name=p> Subscribe &amp; save</label>", "input", False),
        ("<label><input type=checkbox> <span id=t>Subscribe</span></label>", "#t", False),
        ("<label for=c>Subscribe</label><input id=c type=checkbox>", "label", False),
        ("<button role=switch aria-checked=false>Subscribe</button>", "button", False),
        ("<div role=switch tabindex=0>Subscribe</div>", "div", False),
        ("<select><option>Subscribe monthly</option></select>", "select", False),
        (
            "<div role=listbox><div role=option>Subscribe &amp; save</div></div>",
            "[role=option]",
            False,
        ),
        # A plain menu item acts: saved-card and one-click sites buy from one.
        ("<ul role=menu><li role=menuitem>Buy now</li></ul>", "li", True),
        ("<ul role=menu><li role=menuitemcheckbox>Subscribe</li></ul>", "li", False),
        ("<ul role=menu><li role=menuitemradio>Subscribe monthly</li></ul>", "li", False),
        # A label on a typing field, and the container around an editor (#5023).
        ("<label>Purchase order number <input></label>", "label", False),
        ("<label for=p>Purchase order number</label><input id=p>", "label", False),
        (
            "<div class=ql-container><div contenteditable>Buy now for the team</div></div>",
            "div",
            False,
        ),
        # A choice whose click point lands on a Buy button inside it.
        (
            "<div role=option style='position:relative;width:300px;height:40px'>Pro plan"
            "<button style='position:absolute;inset:0'>Buy now</button></div>",
            "[role=option]",
            True,
        ),
        (
            "<div role=option style='width:400px'>Pro plan <button style='width:60px'>Buy now</button></div>",
            "[role=option]",
            True,
        ),
        # Any purchase control inside an exempt target is read: the humanized
        # click lands anywhere in 20-80% of the box, not at its centre.
        ("<div class=w><div contenteditable>notes</div><button>Buy now</button></div>", ".w", True),
        ("<div class=w><div contenteditable>notes</div><button>Bold</button></div>", ".w", False),
        (
            "<label><input type=checkbox> Pro <input type=submit value='Place order'></label>",
            "label",
            True,
        ),
        ("<div role=option>Pro <input type=image alt='Buy now' src='data:,'></div>", "div", True),
        # A menu container is a choice, and its "Buy now" item is read (item 2).
        ("<ul role=menu><li role=menuitem>Buy now</li></ul>", "ul", True),
        ("<ul role=menu><li role=menuitemcheckbox>Subscribe</li></ul>", "ul", False),
        # The control around the target names it, for every role a click acts on.
        ("<div role=link aria-label='Buy now'><span>&rarr;</span></div>", "span", True),
        ("<div role=menuitem aria-label='Buy now'><span>&rarr;</span></div>", "span", True),
        ("<input type=submit value='Place order'>", "input", True),
        # Every control around the target, not only the nearest (round-1 audit).
        (
            "<button aria-label='Buy now'><div role=menuitem><span id=t>&rarr;</span></div></button>",
            "#t",
            True,
        ),
        (
            "<a href=# aria-label='Buy now'><span role=link><span id=t>&rarr;</span></span></a>",
            "#t",
            True,
        ),
        (
            "<button aria-label='Save'><div role=menuitem><span id=t>Edit</span></div></button>",
            "#t",
            False,
        ),
        # A control inside a control: the outer ones give only their names.
        ("<a href=#>Widget $9 Buy now <button id=t>Add to wishlist</button></a>", "#t", False),
        # Text inside a control: the nearest is read whole, the rest by name.
        ("<button>Buy now <span id=t>x</span></button>", "#t", True),
        ("<button>Buy now <a><span id=t>x</span></a></button>", "#t", True),
        ("<label for=b>Continue</label><button id=b>Buy now</button>", "label", True),
        ("<label for=b>Continue</label><button id=b>Next</button>", "label", False),
        # Text or an icon inside a choice is that choice (Codex, #5167 round 2).
        ("<button type=button role=switch><span id=t>Subscribe</span></button>", "#t", False),
        ("<div role=option><span id=t>Subscribe &amp; save</span></div>", "#t", False),
        (
            "<ul role=menu><li role=menuitemcheckbox><span id=t>Subscribe</span></li></ul>",
            "#t",
            False,
        ),
        ("<div role=option><a href=#><span id=t>Buy now</span></a></div>", "#t", True),
        ("<ul role=menu><li><span id=t>Buy now</span></li></ul>", "#t", True),
        ("<ul role=listbox><li><span id=t>Buy now</span></li></ul>", "#t", True),
        (
            "<a href=# aria-label='Buy now'><div role=option><span id=t>Pro</span></div></a>",
            "#t",
            True,
        ),
        ("<form><button role=switch><span id=t>Buy now</span></button></form>", "#t", True),
        # A control's HTML labels name it.
        ("<label for=b>Buy now</label><button id=b>&rarr;</button>", "#b", True),
        ("<label for=c>Subscribe</label><input type=checkbox id=c>", "#c", False),
        ("<label for=b>Continue</label><button id=b disabled>Buy now</button>", "label", False),
        # A button that submits its form is not a choice, whatever its role.
        ("<form><button role=menuitemcheckbox>Buy now</button></form>", "button", True),
        (
            "<form><ul role=menu><li><button role=menuitemcheckbox>Buy now</button></li></ul></form>",
            "ul",
            True,
        ),
        (
            "<form><ul role=menu><li><button type=button role=menuitemcheckbox>Buy now</button>"
            "</li></ul></form>",
            "ul",
            False,
        ),
        (
            "<ul role=menu><li><button role=menuitemcheckbox>Subscribe</button></li></ul>",
            "ul",
            False,
        ),
        (
            "<ul role=menu><li><button role=menuitemcheckbox>Subscribe</button></li>"
            "<li role=menuitem>Buy now</li></ul>",
            "ul",
            True,
        ),
        ("<button>Buy now <label><span id=t>x</span></label></button>", "#t", True),
        (
            "<div role=button aria-label='Card'><a href=#>Buy now <span id=t>x</span></a></div>",
            "#t",
            True,
        ),
        (
            "<div role=button>Buy now plans <a href=#>Details <span id=t>x</span></a></div>",
            "#t",
            False,
        ),
        # Still read: a choice inside a button or link, or a button in a label.
        ("<button>Buy now <input type=checkbox></button>", "input", True),
        ("<a href=#><span role=option>Checkout</span></a>", "span", True),
        ("<label><input type=checkbox><button>Buy now</button></label>", "button", True),
        ("<label for=b>Buy now</label><button id=b>&rarr;</button>", "label", True),
        # #5023 item 5: a contenteditable button, and a field in a checkout link.
        ("<div role=button contenteditable>Buy now</div>", "div", True),
        ("<button contenteditable>Buy now</button>", "button", True),
        ("<a href=/checkout>Checkout <input></a>", "input", True),
        ("<input type=image alt='Place order' src='data:,'>", "input", True),
        ("<button>" + "x " * 1500 + "Pay now</button>", "button", True),
    ],
)
def test_the_label_script_reads_what_a_shopper_sees(real_page, html, selector, purchase):
    real_page.set_content(html)
    text = real_page.locator(selector).first.evaluate(browser._CONTROL_LABEL_JS)
    assert bool(browser._PURCHASE_WORDS.search(text)) is purchase


def test_the_focus_script_reads_the_form_submit_shadow_roots_and_frames(real_page):
    real_page.set_content("<form><input id=q><button>Place order</button></form>")
    real_page.focus("#q")
    assert browser._PURCHASE_WORDS.search(real_page.evaluate(browser._FOCUSED_LABEL_JS, "enter"))
    real_page.set_content("<div id=h></div>")
    real_page.evaluate(
        "() => { const r = document.getElementById('h').attachShadow({mode: 'open'});"
        " r.innerHTML = '<button>Pay now</button>'; r.querySelector('button').focus(); }"
    )
    assert browser._PURCHASE_WORDS.search(real_page.evaluate(browser._FOCUSED_LABEL_JS, "enter"))
    real_page.set_content(
        "<form><textarea id=t></textarea><input id=i><button>Place order</button></form>"
    )
    textarea = real_page.locator("#t").first.evaluate(browser._NEWLINE_SUBMIT_LABEL_JS)
    field = real_page.locator("#i").first.evaluate(browser._NEWLINE_SUBMIT_LABEL_JS)
    assert textarea == "" and browser._PURCHASE_WORDS.search(field)


def test_the_click_fallbacks_stay_on_and_the_key_fallback_is_checked():
    """Functionality first: both fallbacks run for a relayed session too; the
    keyboard one is checked like a key press before it presses."""
    import inspect

    source = inspect.getsource(browser._stealth_click)
    assert "if _relayed():" not in source
    assert "refused = await _relay_key_refusal(page, key, action=\"click\")" in source
    assert "if await _click_in_shadow_dom(page, selector):" in source


def test_place_a_bid_and_image_submits_are_covered(real_page):
    assert browser._PURCHASE_WORDS.search("Place a bid")
    real_page.set_content(
        "<form><input id=q><input type=image alt='Place order' src='data:,'></form>"
    )
    real_page.focus("#q")
    assert browser._PURCHASE_WORDS.search(real_page.evaluate(browser._FOCUSED_LABEL_JS, "enter"))


@pytest.mark.asyncio
async def test_browser_fill_refuses_typing_into_a_purchase_control(tool_page, monkeypatch):
    from unittest.mock import AsyncMock

    fill = AsyncMock(return_value={"filled": "#f"})
    monkeypatch.setattr(browser, "_fill", fill)
    tool_page(_tool_page(label="Place order"))
    with request_caller(RELAYED):
        result = await browser._impl_browser_fill("#f", "anything")
    assert result["code"] == "relay_purchase_refused"
    fill.assert_not_awaited()


def test_the_form_submit_follows_tree_order_and_dropdowns_are_free(real_page):
    real_page.set_content(
        "<form><input id=q><input type=image alt='Pay now' src='data:,'>"
        "<button>Save for later</button></form>"
    )
    real_page.focus("#q")
    assert browser._PURCHASE_WORDS.search(real_page.evaluate(browser._FOCUSED_LABEL_JS, "enter"))
    real_page.set_content(
        "<form><select id=s><option>Small</option></select><button>Place order</button></form>"
    )
    real_page.focus("#s")
    assert not browser._PURCHASE_WORDS.search(
        real_page.evaluate(browser._FOCUSED_LABEL_JS, "enter")
    )


def test_the_enclosing_buttons_own_labels_are_read(real_page):
    real_page.set_content(
        "<span id=l>Place order</span><button aria-labelledby=l><span id=i>&rarr;</span></button>"
    )
    text = real_page.locator("#i").first.evaluate(browser._CONTROL_LABEL_JS)
    assert browser._PURCHASE_WORDS.search(text)


@pytest.mark.asyncio
async def test_a_refused_keyboard_fallback_stops_the_click(monkeypatch):
    """The fallback's refusal ends the click: neither the press nor the shadow-DOM
    click runs, and the caller gets the refusal (#5014 review)."""
    from unittest.mock import AsyncMock, MagicMock

    page = MagicMock()
    stealth = MagicMock(wait_for=AsyncMock(side_effect=RuntimeError("stealth click failed")))
    page.locator = MagicMock(return_value=MagicMock(first=stealth))
    el = MagicMock(focus=AsyncMock(), evaluate=AsyncMock(side_effect=["button", ""]))
    page.wait_for_selector = AsyncMock(return_value=el)
    page.click = AsyncMock(side_effect=RuntimeError("Timeout 10000ms exceeded"))
    page.keyboard = MagicMock(press=AsyncMock())
    page.evaluate = AsyncMock(return_value="Place order")
    shadow = AsyncMock(return_value=True)
    monkeypatch.setattr(browser, "_click_in_shadow_dom", shadow)
    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: True)
    monkeypatch.setattr(browser, "_blocked_click", AsyncMock(return_value=None))
    monkeypatch.setattr(browser, "_click_was_sent", lambda err, selector: False)
    with request_caller(RELAYED), pytest.raises(browser.RelayPurchaseRefused):
        await browser._stealth_click(page, "#go", timeout=10)
    page.keyboard.press.assert_not_awaited()
    shadow.assert_not_awaited()


_COMBO = (
    "<form><input id=f role=combobox {}><div role=listbox><div id=o role=option>Pay monthly"
    "</div></div><button>Place order</button></form>"
)


@pytest.mark.parametrize(
    ("html", "focus", "kind", "purchase"),
    [
        ("<form><input id=f><button>Place order</button></form>", "#f", "enter", True),
        ("<form><input id=f><button>Place order</button></form>", "#f", "space", False),
        (
            "<form><textarea id=f></textarea><button>Place order</button></form>",
            "#f",
            "enter",
            False,
        ),
        ("<form><input id=f type=checkbox><button>Pay</button></form>", "#f", "space", False),
        ("<form><button id=f>Pay now</button></form>", "#f", "space", True),
        (
            "<form id=c><input id=f></form><input type=image form=c alt='Pay now' src='data:,'>",
            "#f",
            "enter",
            True,
        ),
        ("<form><input id=f type=checkbox><button>Pay</button></form>", "#f", "enter", True),
        (
            "<form><div id=f role=option tabindex=0>Pay by card</div><button>Next</button></form>",
            "#f",
            "enter",
            False,
        ),
        ("<div id=f tabindex=0>Subscribe to our list</div>", "#f", "space", False),
        ("<a id=f href=#>Buy now</a>", "#f", "enter", True),
        (
            "<form id=a><input id=f><input type=image form=b alt=Continue src='data:,'>"
            "<button>Pay</button></form><form id=b></form>",
            "#f",
            "enter",
            True,
        ),
        ("<form><input id=f form=nowhere><button>Pay</button></form>", "#f", "enter", False),
        # #5023 item 4: Enter on a text-input combobox picks an option only when
        # its list is open with an active option; otherwise it submits the form.
        (_COMBO.format("aria-expanded=true aria-activedescendant=o"), "#f", "enter", False),
        (
            _COMBO.format("type=search aria-expanded=true aria-activedescendant=o"),
            "#f",
            "enter",
            False,
        ),
        (_COMBO.format("aria-expanded=false aria-activedescendant=o"), "#f", "enter", True),
        (_COMBO.format("aria-expanded=true"), "#f", "enter", True),
        (_COMBO.format("aria-expanded=true aria-activedescendant=gone"), "#f", "enter", True),
        (_COMBO.format(""), "#f", "enter", True),
        (_COMBO.format("aria-expanded=true aria-activedescendant=o"), "#f", "space", False),
        ("<div id=f role=link tabindex=0>Checkout</div>", "#f", "enter", True),
        ("<label for=f>Buy now</label><button id=f>&rarr;</button>", "#f", "enter", True),
        (
            "<form><input id=f><label for=s>Place order</label><button id=s>&rarr;</button></form>",
            "#f",
            "enter",
            True,
        ),
        ("<form><button id=f role=menuitemcheckbox>Buy now</button></form>", "#f", "space", True),
        ("<button id=f type=button role=menuitemcheckbox>Buy now</button>", "#f", "space", False),
        (
            "<form><input id=f><button disabled>Pay now</button><button>Save</button></form>",
            "#f",
            "enter",
            False,
        ),
        (
            "<form><input id=f><button disabled>Save</button><button>Pay now</button></form>",
            "#f",
            "enter",
            False,
        ),
        (
            "<ul id=f role=menu tabindex=0 aria-activedescendant=b><li id=b role=menuitem>Buy now</li></ul>",
            "#f",
            "enter",
            True,
        ),
        (
            "<div id=f role=menubar tabindex=0 aria-activedescendant=b><a id=b role=menuitem>Buy now</a></div>",
            "#f",
            "enter",
            True,
        ),
        (
            "<ul id=f role=listbox tabindex=0 aria-activedescendant=b><li id=b role=option>Buy now plan</li></ul>",
            "#f",
            "enter",
            False,
        ),
        ("<ul id=f role=menu tabindex=0><li role=menuitem>Buy now</li></ul>", "#f", "enter", False),
        ("<ul role=menu><li id=f role=menuitem tabindex=0>Buy now</li></ul>", "#f", "enter", True),
        (
            "<ul role=menu><li id=f role=menuitemcheckbox tabindex=0>Subscribe</li></ul>",
            "#f",
            "enter",
            False,
        ),
        ("<div id=f role=link tabindex=0>Checkout</div>", "#f", "space", False),
    ],
)
def test_what_a_key_press_would_activate(real_page, html, focus, kind, purchase):
    real_page.set_content(html)
    real_page.focus(focus)
    text = real_page.evaluate(browser._FOCUSED_LABEL_JS, kind)
    assert bool(browser._PURCHASE_WORDS.search(text)) is purchase


def test_a_key_press_is_checked_in_the_focused_frame(real_page):
    real_page.set_content(
        "<iframe srcdoc='<form><input id=f><button>Pay now</button></form>'></iframe>"
    )
    real_page.frame_locator("iframe").locator("#f").focus()
    text = real_page.evaluate(browser._FOCUSED_LABEL_JS, "enter")
    assert browser._PURCHASE_WORDS.search(text)


@pytest.mark.asyncio
async def test_a_fallback_refusal_reaches_the_caller_as_a_refusal(tool_page, monkeypatch):
    from unittest.mock import AsyncMock

    async def refuse(page, selector, timeout=10000):
        raise browser.RelayPurchaseRefused()

    monkeypatch.setattr(browser, "_stealth_click", refuse)
    monkeypatch.setattr(browser, "_human_delay", AsyncMock())
    monkeypatch.setattr(browser, "_declares_new_tab", AsyncMock(return_value=False))
    tool_page(_tool_page(label="Continue"))
    with request_caller(RELAYED):
        result = await browser._impl_browser_click("#go")
    assert result["code"] == "relay_purchase_refused"


_SLOTTED = (
    "<script>customElements.define('buy-btn', class extends HTMLElement {"
    " constructor() { super(); this.attachShadow({mode: 'open'}).innerHTML ="
    " '<button><slot></slot></button>'; } });"
    "customElements.define('icon-btn', class extends HTMLElement {"
    " constructor() { super(); this.attachShadow({mode: 'open'}).innerHTML ="
    " '<button>&#9733;</button>'; } });"
    "customElements.define('checkout-panel', class extends HTMLElement {"
    " constructor() { super(); this.attachShadow({mode: 'open'}).innerHTML ="
    " '<button>Back</button><button>Apply coupon</button>'; } });"
    "customElements.define('cart-btn', class extends HTMLElement {"
    " constructor() { super(); this.attachShadow({mode: 'open'}).innerHTML ="
    " '<button><span>add_shopping_cart</span></button>'; } });"
    "customElements.define('pay-btn', class extends HTMLElement {"
    " constructor() { super(); this.attachShadow({mode: 'open'}).innerHTML ="
    " '<button><span class=material-icons>payment</span></button>'; } });"
    "customElements.define('next-btn', class extends HTMLElement {"
    " constructor() { super(); this.attachShadow({mode: 'open'}).innerHTML ="
    " '<button>next</button>'; } });"
    "customElements.define('my-app', class extends HTMLElement {"
    " constructor() { super(); this.attachShadow({mode: 'open'}).innerHTML ="
    " '<button>Next</button><slot></slot>'; } });</script>"
)


@pytest.mark.parametrize(
    ("html", "purchase"),
    [
        ("<buy-btn>Buy now</buy-btn>", True),
        ("<icon-btn aria-label='Buy now'></icon-btn>", True),
        # A large component's own light text is not its inner button's label.
        ("<my-app>Buy now banner</my-app>", False),
        # B: an icon-font ligature is letters, but it names nothing.
        ("<cart-btn aria-label='Buy now'></cart-btn>", True),
        ("<pay-btn aria-label='Buy now'></pay-btn>", True),
        ("<next-btn aria-label='Checkout'></next-btn>", False),
        ("<checkout-panel aria-label='Checkout'></checkout-panel>", False),
    ],
)
def test_a_web_component_button_is_read_with_its_slot_and_host(real_page, html, purchase):
    real_page.set_content(_SLOTTED + html)
    button = real_page.locator("button").first
    clicked = button.evaluate(browser._CONTROL_LABEL_JS)
    button.focus()
    pressed = real_page.evaluate(browser._FOCUSED_LABEL_JS, "enter")
    assert bool(browser._PURCHASE_WORDS.search(clicked)) is purchase
    assert bool(browser._PURCHASE_WORDS.search(pressed)) is purchase


@pytest.mark.asyncio
async def test_real_browser_a_button_inserted_after_a_delay_is_refused():
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        pytest.skip("playwright is not installed")
    async with async_playwright() as p:
        try:
            chromium = await p.chromium.launch(headless=True)
        except Exception as e:  # noqa: BLE001 - no browser binary here
            pytest.skip(f"no Playwright Chromium ({type(e).__name__})")
        page = await chromium.new_page()
        await page.set_content(
            "<div id=x></div><script>setTimeout(() => {"
            " x.innerHTML = '<button id=go>Place order</button>'; }, 500)</script>"
        )
        with request_caller(RELAYED):
            result = await browser._relay_purchase_refusal(page, "#go")
        await chromium.close()
    assert result is not None and result["code"] == "relay_purchase_refused"


@pytest.mark.parametrize(
    ("html", "purchase"),
    [
        ("<div role=option>Pro plan <buy-btn>Buy now</buy-btn></div>", True),
        ("<div role=option>Pro plan <icon-btn aria-label='Buy now'></icon-btn></div>", True),
        ("<div role=option>Pro plan <my-app>details</my-app></div>", False),
    ],
)
def test_a_choice_is_read_through_the_shadow_roots_inside_it(real_page, html, purchase):
    """A: the click point follows into a descendant's open shadow root."""
    real_page.set_content(_SLOTTED + html)
    text = real_page.locator("[role=option]").first.evaluate(browser._CONTROL_LABEL_JS)
    assert bool(browser._PURCHASE_WORDS.search(text)) is purchase


def test_the_label_and_the_click_share_one_control_set():
    """The ancestor that names a target and the controls a click acts on are one
    list (Codex, #5167 round 1): a role missing from either lets a click through."""
    assert "const CLICKABLE = " in browser._LABEL_FN
    assert "const sel = CLICKABLE + " in browser._LABEL_FN
    # Every control ancestor is read, not only the nearest (round-1 audit).
    assert "x.parentElement.closest(sel)" in browser._LABEL_FN
    for script in (browser._CONTROL_LABEL_JS, browser._FOCUSED_LABEL_JS):
        assert script.count("const CLICKABLE = ") == 1
    for role in ("[role=button]", "[role=link]", "[role=menuitem]", "input[type=submit]"):
        assert role in browser._LABEL_FN


@pytest.mark.asyncio
@pytest.mark.parametrize(("per_key", "refused"), [(False, False), (True, True)])
async def test_a_line_break_is_checked_only_where_the_fill_types_key_by_key(
    per_key, refused, monkeypatch
):
    """Chromium's atomic page.fill inserts a line break and presses no Enter."""
    monkeypatch.setattr(browser, "_is_camoufox_active", lambda: per_key)
    monkeypatch.setattr(browser, "_is_remote_active", lambda: False)
    with request_caller(RELAYED):
        result = await browser._relay_fill_refusal(_Page(_Target("Pay now")), "#f", "Alice\n")
    assert (result is not None) is refused


@pytest.mark.asyncio
async def test_a_refusal_before_any_press_says_none_went_through(tool_page):
    page = tool_page(_tool_page())
    with request_caller(RELAYED):
        result = await browser._impl_browser_press_key("Enter", count=2)
    assert result["code"] == "relay_purchase_refused"
    assert result["pressed_before_refusal"] == 0
    page.keyboard.press.assert_not_awaited()
