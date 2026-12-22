"""Browser E2E for the Files tab under both auth configurations (#4221, completing #2267).

#2267 shipped the file routes' auth gate and credential vocabulary and proved
them with Flask ``test_client`` cases, but its declared acceptance also named
the actual browser workflow: log in, browse the Files tab, log out, and be
refused. A ``session_transaction`` probe proves the handler/session contract;
it does not prove a browser rendered the tab, listed a file, opened it, or
reached the login page again on logout. These tests close that gap against
the harness in ``conftest.py``: a real headless Chromium, the real dashboard
app on an ephemeral localhost port, and an isolated tmp home, so no real
``~/genesis`` tree, credential file, dashboard password or live session is
touched and no operator install has its authentication removed to create
the passwordless arm.

Arms (mirroring #4221's acceptance):

1. Password configured: log in through the UI, open the Files tab, list an
   ordinary owned file and read it in the viewer.
2. Log out through the UI button, land back on the login page, then confirm
   the list/read/download routes answer 403 with ``authentication required``
   specifically. A containment refusal (``Path not allowed``) or a 404 would
   not be evidence the auth gate ran, so the error string is asserted, not
   just the status.
3. Passwordless disposable instance: the same Files tab lists and reads an
   ordinary owned file with no login at all.
4. A fake credential-named fixture (``service_creds.env``, clearly fake
   contents) in the same owned root: read and download are refused while
   the ordinary twin still reads and downloads.

Runtime-only, like the rest of this directory: Playwright + Chromium are in
the ``.[browser]`` extra and are not installed in CI. Run locally with::

    pip install -e '.[browser]' && playwright install chromium
    pytest tests/test_ui/test_files_tab_e2e.py -v
"""

from __future__ import annotations

import json
from pathlib import Path

TAB_BAR = "nav.genesis-tabs"
STORE = "Alpine.store('genesisDashboard')"

ORDINARY_NAME = "ordinary-owned-note.md"
ORDINARY_MARKER = "ordinary-owned-marker-4221"
FAKE_CRED_NAME = "service_creds.env"
FAKE_CRED_VALUE = "FAKE_VALUE_NOT_A_REAL_CREDENTIAL"


def _assert_no_files_tab_page_errors(page_errors):
    """No uncaught JS errors, excusing the known unrelated zero-drop one.

    The zero-drop panel dereferences its null view on every load (#1995,
    open) — that error is not this tab's, the same carve-out the board-tab
    E2E makes (``test_board_tab_e2e.board_errors``).
    """
    new = [e for e in page_errors if "reading 'gaps'" not in e]
    assert new == [], f"uncaught JS errors: {new}"


def _files_panel(page):
    return page.locator("div.panel", has_text="File Browser").first


def _open_files_tab(page, base):
    """Load the dashboard, click Files, and wait for its first listing."""
    resp = page.goto(f"{base}/genesis", wait_until="load")
    assert resp is not None and resp.status == 200, f"GET /genesis: {resp}"
    page.wait_for_selector(".genesis-dashboard", state="visible", timeout=15_000)
    page.locator(f"{TAB_BAR} button", has_text="Files").first.click()
    page.wait_for_function(
        f"() => {{ const f = {STORE}.fileBrowser; return !!f.path && !f.loading; }}",
        timeout=15_000,
    )


def _listed_root(page) -> Path:
    """The directory the Files tab is actually showing (the isolated root)."""
    shown = page.evaluate(f"() => {STORE}.fileBrowser.path")
    assert shown, "Files tab never reported a listed path"
    return Path(shown)


def _click_entry(page, name):
    """Click one directory-listing row in the Files sidebar, by exact name.

    The row is picked by its index in the store's ``entries`` — the order the
    rows render in — because a text filter is a substring match: looking for
    ``genesis`` also matches the sibling ``.genesis`` row, and the click then
    navigates into the wrong folder. The click itself is on the real DOM row.
    """
    entries = page.evaluate(f"() => {STORE}.fileBrowser.entries.map((e) => e.name)")
    assert name in entries, f"{name} not listed: {entries}"
    sidebar = _files_panel(page).locator('[x-ref="fileBrowserSidebar"]')
    sidebar.locator("> div").nth(entries.index(name)).click()


def _wait_listed(page, name):
    page.wait_for_function(
        """(name) => Alpine.store('genesisDashboard').fileBrowser.entries
             .some((e) => e.name === name)""",
        arg=name,
        timeout=15_000,
    )


def _plant_and_relist(page, name: str, content: str) -> Path:
    """Create *name* in the listed root, then relist through the tab's own UI.

    The plant is a plain filesystem write into the harness's isolated root
    (the qualification owns that root; nothing real is pointed at). The
    relist clicks Up and back into the folder, which is the navigation a
    user performs — not a store call injected behind the tab's back.
    """
    root = _listed_root(page)
    target = root / name
    target.write_text(content, encoding="utf-8")

    _files_panel(page).locator("button", has_text="Up").first.click()
    page.wait_for_function(
        f"() => {{ const f = {STORE}.fileBrowser;"
        f" return f.path !== {json.dumps(str(root))} && !f.loading; }}",
        timeout=15_000,
    )
    _click_entry(page, root.name)
    page.wait_for_function(
        f"() => {STORE}.fileBrowser.path === {json.dumps(str(root))}",
        timeout=15_000,
    )
    _wait_listed(page, name)
    return target


def _read_via_ui(page, name: str, marker: str):
    """Click the entry and assert the viewer textarea shows *marker*."""
    _click_entry(page, name)
    page.wait_for_function(
        """(marker) => {
             const f = Alpine.store('genesisDashboard').fileBrowser;
             return typeof f.fileContent === 'string' && f.fileContent.includes(marker);
           }""",
        arg=marker,
        timeout=15_000,
    )
    selected = page.evaluate(f"() => {STORE}.fileBrowser.selectedFile")
    assert selected and selected.endswith(name), f"viewer selected {selected!r}, not {name}"
    shown = _files_panel(page).locator("textarea").first.input_value()
    assert marker in shown, f"viewer textarea does not show the file: {shown!r}"


def _fetch(page, url: str):
    """GET *url* from the browser page itself (cookies ride along)."""
    return page.evaluate(
        """async (url) => {
             const r = await fetch(url, {credentials: 'same-origin'});
             return {status: r.status, text: await r.text()};
           }""",
        arg=url,
    )


def _fetch_json(page, url: str):
    result = _fetch(page, url)
    return result["status"], json.loads(result["text"] or "{}")


def _login_via_ui(page, base, password):
    page.goto(f"{base}/genesis", wait_until="load")
    assert "/genesis/login" in page.url, "password-configured load should hit login"
    page.wait_for_selector("#pw", timeout=15_000)
    page.fill("#pw", password)
    page.click("#btn")
    page.wait_for_url(f"{base}/genesis", timeout=15_000)
    page.wait_for_selector(".genesis-dashboard", state="visible", timeout=15_000)


def test_files_tab_login_list_read_then_logout_refuses_with_auth_error(
    serve_dashboard, browser_page, page_errors
):
    """Arms 1+2: logged-in browsing works; UI logout is refused as auth."""
    password = "e2e-files-tab-pw"  # noqa: S105 - synthetic test credential
    base = serve_dashboard(password=password)
    _login_via_ui(browser_page, base, password)

    # Arm 1: the actual Files tab lists and reads an ordinary owned file.
    _open_files_tab(browser_page, base)
    ordinary = _plant_and_relist(browser_page, ORDINARY_NAME, f"{ORDINARY_MARKER}\n")
    _read_via_ui(browser_page, ORDINARY_NAME, ORDINARY_MARKER)

    # Paired route evidence while the cookie session is live.
    status, body = _fetch_json(
        browser_page, f"/api/genesis/files/read?path={ordinary}"
    )
    assert status == 200 and ORDINARY_MARKER in body.get("content", ""), (status, body)

    # Arm 2: log out through the UI, then the file routes refuse for auth
    # specifically. The error string is the evidence: _is_allowed answers the
    # same 403 for a containment refusal, so a bare status would certify
    # containment, not the gate.
    browser_page.locator('button[title="Logout"]').click()
    browser_page.wait_for_url("**/genesis/login", timeout=15_000)
    for url in (
        f"/api/genesis/files?path={ordinary.parent}",
        f"/api/genesis/files/read?path={ordinary}",
        f"/api/genesis/files/download?path={ordinary}",
    ):
        status, body = _fetch_json(browser_page, url)
        assert status == 403 and body.get("error") == "authentication required", (
            url,
            status,
            body,
        )
    _assert_no_files_tab_page_errors(page_errors)


def test_files_tab_passwordless_lists_reads_and_refuses_fake_credential(
    serve_dashboard, browser_page, page_errors
):
    """Arms 3+4: passwordless browsing works; the fake credential is refused."""
    base = serve_dashboard(password=None)
    _open_files_tab(browser_page, base)

    # No login happened and none is offered on a passwordless install.
    assert browser_page.locator('button[title="Logout"]').count() == 0

    ordinary = _plant_and_relist(browser_page, ORDINARY_NAME, f"{ORDINARY_MARKER}\n")
    fake = _plant_and_relist(browser_page, FAKE_CRED_NAME, f"FAKE_CRED={FAKE_CRED_VALUE}\n")

    # Arm 3: the actual Files tab lists and reads the ordinary owned file.
    _read_via_ui(browser_page, ORDINARY_NAME, ORDINARY_MARKER)

    # Arm 4: read and download of the fake credential-named fixture are
    # refused by the credential vocabulary (``Path not allowed`` — distinct
    # from the auth refusal above), and its contents never cross the wire.
    for route in ("read", "download"):
        result = _fetch(browser_page, f"/api/genesis/files/{route}?path={fake}")
        body = json.loads(result["text"] or "{}")
        assert result["status"] == 403, (route, result)
        assert body.get("error") == "Path not allowed", (route, body)
        assert FAKE_CRED_VALUE not in result["text"], route

    # The positive twin still works after those refusals, by read and download.
    status, body = _fetch_json(browser_page, f"/api/genesis/files/read?path={ordinary}")
    assert status == 200 and ORDINARY_MARKER in body.get("content", ""), (status, body)
    result = _fetch(browser_page, f"/api/genesis/files/download?path={ordinary}")
    assert result["status"] == 200 and ORDINARY_MARKER in result["text"], result
    _assert_no_files_tab_page_errors(page_errors)
