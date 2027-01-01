"""GET /api/genesis/deployed-state: detail goes to the same callers as the
dashboard's terminal (the internal bearer, or whoever is_authenticated admits:
everyone the network gate admits when no password is set, a logged-in session
when one is; owner ruling 2026-12-30); everyone else gets counts only."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
from flask import Flask

from genesis.dashboard import auth as auth_mod
from genesis.dashboard.api import blueprint
from genesis.dashboard.routes import deployed_state as route

ds = importlib.import_module("genesis.observability.snapshots.deployed_state")
#: The collector's own identity reader, before any fixture stubs it.
_REAL_IDENTITY = getattr(ds, "identity", lambda repo, home: None)

READING = {
    "read_at": "2026-12-30T23:00:00+00:00",
    "serving": {"commit": "a" * 40, "in_step": False, "detail": ["PENDING: src/x.py"]},
    "checkout": {
        "branch": "live",
        "behind": 2,
        "ahead": 3,
        "origin_read_at": None,
        "origin_read_age_s": None,
    },
    "live": {
        "branch_tip": "b" * 40,
        "checked_out": True,
        "listed": [{"branch": "feat/private-name", "held": True}],
    },
    "dirty": {"status": "dirty", "count": 1, "paths": ["src/private_file.py"]},
    "host_guardian": {"status": "ok"},
    "not_on_main": [
        {
            "sha": "c" * 40,
            "subject": "private subject",
            "where": "both",
            "sources": ["local commit"],
        }
    ],
}


def _settled(repo, home) -> dict:
    """READING as the collector returns it: under the identity it read."""
    identity = getattr(ds, "identity", lambda r, h: None)(repo, home)
    return {**READING, "identity": identity, "settled": True}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    token_file = tmp_path / "internal_api_token"
    monkeypatch.setattr("genesis.env.internal_api_token_path", lambda: token_file)
    auth_mod._internal_token_cache = None
    calls = []

    def collect(repo, home):
        calls.append(1)
        return _settled(repo, home)

    monkeypatch.setattr(ds, "collect", collect)
    # What the kept reading describes does not move unless a test says so.
    monkeypatch.setattr(ds, "identity", lambda repo, home: ("unchanged",), raising=False)
    route.invalidate()
    app = Flask(__name__)
    app.secret_key = "test-secret-key"  # pragma: allowlist secret
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True
    c = app.test_client()
    c.calls = calls
    yield c
    route.invalidate()
    auth_mod._internal_token_cache = None


def _is_detail(body: dict) -> bool:
    return (
        body.get("detail_hidden") is False
        and body["not_on_main"][0]["subject"] == "private subject"
    )


def test_with_a_password_and_no_session_only_counts_are_served(client, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    body = client.get("/api/genesis/deployed-state").get_json()
    assert body["detail_hidden"] is True
    assert body["facts"]["not_on_main"]["n"] == 1 and body["facts"]["behind"]["n"] == 2
    text = str(body)
    for private in (
        "private subject",
        "feat/private-name",
        "src/private_file.py",
        "PENDING",
        "a" * 40,
    ):
        assert private not in text, private


def test_a_logged_in_session_gets_detail(client, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    with client.session_transaction() as sess:
        sess["authenticated"] = True
    assert _is_detail(client.get("/api/genesis/deployed-state").get_json())


def test_the_internal_bearer_gets_detail(client, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    token = auth_mod.get_or_create_internal_api_token()
    r = client.get("/api/genesis/deployed-state", headers={"Authorization": f"Bearer {token}"})
    assert _is_detail(r.get_json())


def test_with_no_password_set_detail_is_served_like_the_terminal(client, monkeypatch):
    """The owner's ruling: same door as the terminal, which opens to every caller
    the network gate admits when no dashboard password is set."""
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    assert _is_detail(client.get("/api/genesis/deployed-state").get_json())


def test_a_wrong_bearer_gets_counts_only(client, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    auth_mod.get_or_create_internal_api_token()
    r = client.get("/api/genesis/deployed-state", headers={"Authorization": "Bearer nope"})
    assert r.get_json()["detail_hidden"] is True


def test_the_reading_is_shared_for_30_seconds_and_invalidate_drops_it(client, monkeypatch):
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    client.get("/api/genesis/deployed-state")
    client.get("/api/genesis/deployed-state")
    assert len(client.calls) == 1
    route.invalidate()
    client.get("/api/genesis/deployed-state")
    assert len(client.calls) == 2


def test_invalidate_never_waits_for_a_reading_in_progress(client, monkeypatch):
    """The update check's invalidate() must not queue behind a slow reading; a
    reading that began before it is not kept."""
    import threading

    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)

    def slow(repo, home):
        client.calls.append(1)
        done = threading.Event()
        threading.Thread(target=lambda: (route.invalidate(), done.set()), daemon=True).start()
        assert done.wait(5), "invalidate() waited for the reading"
        return dict(READING)

    monkeypatch.setattr(ds, "collect", slow)
    client.get("/api/genesis/deployed-state")
    monkeypatch.setattr(ds, "collect", lambda repo, home: (client.calls.append(1), dict(READING))[1])
    client.get("/api/genesis/deployed-state")
    assert len(client.calls) == 2  # the first reading was retired while it ran


def test_a_key_added_to_the_reading_later_stays_out_of_the_summary():
    reading = {**READING, "new_private_field": "should not leave"}
    assert "new_private_field" not in str(ds.summary(reading))


def test_the_route_is_not_open_from_any_network():
    """It sits behind the network gate like every /api/genesis/ route except the
    few the host-side supervisor needs."""
    assert ("GET", "/api/genesis/deployed-state") not in auth_mod._OPEN_FROM_ANY_NETWORK


def test_the_update_check_drops_the_cached_reading():
    from pathlib import Path

    src = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "genesis"
        / "dashboard"
        / "routes"
        / "updates.py"
    )
    text = src.read_text()
    check = text[text.index("def update_check") : text.index("def update_apply")]
    fetch_failed = check.index('return jsonify({"error": "git fetch failed"}), 502')
    assert check.index("deployed_state.invalidate()") > fetch_failed


def test_the_card_renders_commit_text_as_text_only():
    from pathlib import Path

    tabs = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "genesis"
        / "dashboard"
        / "templates"
        / "partials"
        / "tabs"
    )
    card = (tabs / "backup.html").read_text()
    start = card.index("What this machine runs")
    block = card[start : card.index("<!-- Updating overlay -->")]
    assert "x-html" not in block
    assert 'x-text="c.subject"' in block
    assert "s.deployedLine()" in (tabs / "overview.html").read_text()
    # Every row's mark comes from the server's verdict; the page decides no green.
    assert "'✔'" not in block
    for row in ("server", "not_on_main", "behind", "live", "dirty", "host_guardian"):
        assert f"s.deployedMark('{row}').text" in block, row


def test_the_backup_tab_keeps_the_card_fresh_and_an_update_refreshes_it():
    from pathlib import Path

    js = (Path(__file__).resolve().parents[2] / "src" / "genesis" / "dashboard" / "webui" / "js" / "dashboard.js").read_text()
    intervals = js[js.index("_TAB_INTERVALS: {") :][:1500]
    backup_line = next(line for line in intervals.splitlines() if line.strip().startswith("backup:"))
    assert "_deployedStateInterval" in backup_line
    case = js[js.index('case "backup":') :][:600]
    assert "this._deployedStateInterval = setInterval(() => this.fetchDeployedState()" in case
    apply_ = js[js.index("async applyUpdate(") :][:6000]
    assert apply_.count("this.fetchDeployedState()") >= 3, "every way an update ends refreshes the card"


def test_the_page_drops_a_reading_it_could_not_refresh():
    from pathlib import Path

    js = (Path(__file__).resolve().parents[2] / "src" / "genesis" / "dashboard" / "webui" / "js" / "dashboard.js").read_text()
    fetch = js[js.index("async fetchDeployedState()") : js.index("deployedFacts()")]
    # Both failures become an error reading, applied like any reply (round 3: the
    # sequence guard applies success and error alike).
    assert fetch.count("next = ") >= 2 and fetch.count("error:") >= 2
    assert "this.deployedState = next" in fetch
    green = js[js.index("deployedAllGreen()") :][:400]
    assert '=== "ok"' in green


# --- round 2: the counts-only summary carries each count with its unknown part ------


def _summary_of(**changes) -> dict:
    return ds.summary({**READING, **changes})["facts"]


def test_m3_the_summary_never_sums_an_unread_held_set_to_zero():
    facts = _summary_of(
        live={
            "branch_tip": None,
            "checked_out": False,
            "listed": [{"branch": "feat/x", "held": None}, {"branch": "feat/y", "held": None}],
            "held_unlisted": None,
        }
    )
    assert (facts["held"]["n"], facts["held"]["unknown"]) == (None, 2)
    assert facts["live"]["words"] == "2 listed, ? on live, ? held but no longer listed"


def test_m5_the_summary_carries_no_count_for_an_unread_tree():
    facts = _summary_of(dirty={"status": "unknown", "count": 0, "paths": [], "reason": "private why"})
    assert (facts["dirty"]["n"], facts["dirty"]["unknown"]) == (None, None)
    assert facts["dirty"]["words"] == "? tracked file(s) (unknown)"
    assert facts["dirty"]["reason"] is None  # reasons stay with the detail
    assert " · edits ? · " in facts["line"]


def test_m7_the_summary_marks_a_disk_only_count_as_a_lower_bound():
    facts = _summary_of(running_reason="the serving commit is unknown")
    nom = facts["not_on_main"]
    assert (nom["n"], nom["unknown"], nom["reason"]) == (1, None, None)
    assert nom["words"] == "≥1 commit(s) (running side unread)"
    assert "≥1 commit(s) not on origin/main (running side unread)" in facts["line"]


def test_the_summary_is_facts_and_verdicts_only():
    body = ds.summary(READING)
    assert set(body) == {"read_at", "facts", "verdict", "detail_hidden"}
    for fact in body["facts"].values():
        if isinstance(fact, dict):
            assert fact.get("reason") is None


def test_m15_a_kept_reading_is_recomputed_when_what_it_describes_moved(client, monkeypatch):
    """HEAD, origin/main, the server's invocation or an update's state changed
    since the reading: it is read again, whatever the TTL says. A fingerprint that
    cannot be read leaves the kept reading to the TTL alone."""
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    current = {"id": ("a",)}
    monkeypatch.setattr(ds, "identity", lambda repo, home: current["id"])
    for now in [("a",), ("a",), ("b",), ("b",), None, None]:
        current["id"] = now
        client.get("/api/genesis/deployed-state")
    assert len(client.calls) == 2
    monkeypatch.setattr(route, "_CACHE_TTL_S", 0.0)
    client.get("/api/genesis/deployed-state")
    assert len(client.calls) == 3  # past the TTL, an unreadable identity keeps nothing


class _CountingLock:
    """route._lock that counts the callers waiting on it, so a test can release a
    reading only once every caller has reached the lock (review 827)."""

    def __init__(self):
        import threading

        self._lock = threading.Lock()
        self.arrived = 0
        self.changed = threading.Condition()

    def __enter__(self):
        with self.changed:
            self.arrived += 1
            self.changed.notify_all()
        self._lock.acquire()
        return self

    def __exit__(self, *exc):
        self._lock.release()

    def wait_for(self, n: int) -> bool:
        with self.changed:
            return self.changed.wait_for(lambda: self.arrived >= n, timeout=10)


def _queue_behind_one_reading(client, monkeypatch, identity):
    """One reading in progress and four requests queued behind it; the reading
    ends only after all five callers reached the lock."""
    import threading

    lock = _CountingLock()
    monkeypatch.setattr(route, "_lock", lock)
    release = threading.Event()

    def slow(repo, home):
        client.calls.append(1)
        if len(client.calls) == 1:
            assert release.wait(10)
        return {**READING, "identity": identity(), "settled": True}

    monkeypatch.setattr(ds, "collect", slow)
    monkeypatch.setattr(ds, "identity", lambda repo, home: identity())
    threads = [threading.Thread(target=route._reading) for _ in range(5)]
    threads[0].start()
    assert lock.wait_for(1)
    for t in threads[1:]:
        t.start()
    assert lock.wait_for(5), "the queued callers never reached the lock"
    release.set()
    for t in threads:
        t.join(10)


def test_queued_requests_share_one_reading_when_the_fingerprint_cannot_be_read(client, monkeypatch):
    """A wedged git or systemd is when a reading is slowest: requests queued behind
    one reading take it, instead of each running its own under the lock."""
    _queue_behind_one_reading(client, monkeypatch, lambda: None)
    assert len(client.calls) == 1


def test_queued_requests_share_a_reading_whose_identity_still_holds(client, monkeypatch):
    _queue_behind_one_reading(client, monkeypatch, lambda: ("same",))
    assert len(client.calls) == 1


def test_r5_a_queued_request_never_takes_a_reading_the_checkout_has_moved_past(client, monkeypatch):
    """The reading began before the move; a request queued behind it reads again
    rather than take a reading of what no longer holds (audit R5)."""
    import threading

    state = {"id": ("before",)}
    lock = _CountingLock()
    monkeypatch.setattr(route, "_lock", lock)
    monkeypatch.setattr(ds, "identity", lambda repo, home: state["id"])
    release = threading.Event()

    def slow(repo, home):
        client.calls.append(1)
        read = state["id"]
        if len(client.calls) == 1:
            assert release.wait(10)
        return {**READING, "identity": read, "settled": True}

    monkeypatch.setattr(ds, "collect", slow)
    first = threading.Thread(target=route._reading)
    first.start()
    assert lock.wait_for(1)
    queued = threading.Thread(target=route._reading)
    queued.start()
    assert lock.wait_for(2)
    state["id"] = ("after",)  # the checkout moves while the first reading is in progress
    release.set()
    for t in (first, queued):
        t.join(10)
    assert len(client.calls) == 2


def test_a_kept_reading_is_not_served_after_the_manifest_live_ref_or_host_state_changes(
    client, tmp_path, monkeypatch
):
    """The identity covers the manifest, refs/heads/live and refs/heads/main and
    the host's state file, not only HEAD and origin/main (audit R6)."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()

    def git(*args):
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
            check=True,
            capture_output=True,
        )

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "one")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    monkeypatch.setattr("genesis.env.repo_root", lambda: repo)
    monkeypatch.setattr("genesis.env.genesis_home", lambda: home)
    monkeypatch.setattr(ds, "_server_invocation", lambda: "inv-1", raising=False)
    monkeypatch.setattr(ds, "_manifest_path", lambda: home / "deploy_manifest.json", raising=False)
    monkeypatch.setattr(ds, "identity", _REAL_IDENTITY, raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    client.get("/api/genesis/deployed-state")
    client.get("/api/genesis/deployed-state")
    assert len(client.calls) == 1
    (home / "deploy_manifest.json").write_text('{"candidates": []}')
    client.get("/api/genesis/deployed-state")
    assert len(client.calls) == 2, "a manifest change kept the reading"
    git("branch", "live", "HEAD")
    client.get("/api/genesis/deployed-state")
    assert len(client.calls) == 3, "a new live branch kept the reading"
    (home / "host_gateway_state.json").write_text("{}")
    client.get("/api/genesis/deployed-state")
    assert len(client.calls) == 4, "a new host report kept the reading"


def test_an_unsettled_reading_is_served_once_and_never_kept(client, monkeypatch):
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)

    def unsettled(repo, home):
        client.calls.append(1)
        return {**READING, "identity": ("unchanged",), "settled": False}

    monkeypatch.setattr(ds, "collect", unsettled)
    client.get("/api/genesis/deployed-state")
    client.get("/api/genesis/deployed-state")
    assert len(client.calls) == 2


def test_no_name_in_a_reason_or_a_field_reaches_the_summary():
    """The summary carries facts and fixed words only: a name from any reason,
    branch, subject or path in the reading never reaches a counts-only caller."""
    import json

    mark = "zqprivatemark"
    reading = json.loads(json.dumps(READING))
    reading["serving"].update({"reason": f"{mark} serving", "not_in_step_because": f"{mark} step"})
    reading["checkout"].update({"branch": f"{mark}-branch", "reason": f"{mark} checkout"})
    reading["live"].update(
        {"reason": f"{mark} live", "branch_tip_reason": f"{mark} tip", "held_unlisted": [f"{mark}-held"]}
    )
    reading["live"]["listed"][0]["branch"] = f"{mark}-candidate"
    reading["dirty"].update({"reason": f"{mark} dirty", "paths": [f"{mark}/file.py"]})
    reading["host_guardian"].update({"reason": f"{mark} host"})
    reading["not_on_main"][0].update({"subject": f"{mark} subject", "sources": [f"{mark}-source"]})
    reading.update({"not_on_main_reason": f"{mark} nom", "running_reason": f"{mark} running"})
    assert mark not in json.dumps(ds.summary(reading))


def test_the_route_keeps_no_fingerprint_of_its_own():
    """The reading's identity is read by the collector, before and after it reads
    (tests/test_observability/test_deployed_state.py); the route compares it."""
    assert not hasattr(route, "_fingerprint")
    assert callable(getattr(ds, "identity", None))


def test_the_card_js_and_template_read_counts_from_the_facts_block():
    """Every count is computed once, in Python: the page formats the facts block
    and derives no count from the raw reading."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "src" / "genesis" / "dashboard"
    js = (root / "webui" / "js" / "dashboard.js").read_text()
    card_js = js[js.index("deployedFacts() {") : js.index("deployedAllGreen()")]
    assert ".filter(" not in card_js and ".length" not in card_js
    assert "d.facts" in card_js
    line = js[js.index("deployedLine() {") : js.index("deployedAllGreen()")]
    assert "f.line" in line
    card = (root / "templates" / "partials" / "tabs" / "backup.html").read_text()
    block = card[card.index("What this machine runs") : card.index("<!-- Updating overlay -->")]
    assert "?? '?'" not in block and "running_reason" not in block
    for key in ("server", "not_on_main", "behind", "live", "dirty", "host_guardian", "origin_read"):
        assert f"s.deployedWords('{key}')" in block, key
# --- round 3: the page shows the reading's time and applies only the newest reply ----

_ROOT = Path(__file__).resolve().parents[2] / "src" / "genesis" / "dashboard"
_JS = _ROOT / "webui" / "js" / "dashboard.js"

_SEQ_HARNESS = r"""
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
const pending = [];
globalThis.fetchApi = () => new Promise(resolve => pending.push(resolve));
const store = { deployedState: null, _deployedSeq: 0, _deployedApplied: 0 };
store.fetchDeployedState = new AsyncFunction(BODY).bind(store);
const reply = (body) => ({ok: true, json: async () => body});
const out = {};
(async () => {
  // An older poll answers after a newer refresh: the newer reading stays.
  const older = store.fetchDeployedState(); const newer = store.fetchDeployedState();
  pending[1](reply({read_at: "new"})); await newer;
  pending[0](reply({read_at: "old"})); await older;
  out.olderAfterNewer = store.deployedState.read_at;
  // A newer error replaces an older reading.
  const a = store.fetchDeployedState(); const b = store.fetchDeployedState();
  pending[3]({ok: false}); await b;
  pending[2](reply({read_at: "stale"})); await a;
  out.newerError = store.deployedState.error || null;
  // An older error never replaces a newer reading.
  const c = store.fetchDeployedState(); const d = store.fetchDeployedState();
  pending[5](reply({read_at: "fresh"})); await d;
  pending[4]({ok: false}); await c;
  out.olderError = store.deployedState.read_at;
  // A completed error applies while an older request is still pending.
  const e = store.fetchDeployedState(); const f = store.fetchDeployedState();
  pending[7]({ok: false}); await f;
  out.errorWhilePending = store.deployedState.error || null;
  pending[6](reply({read_at: "late"})); await e;
  out.afterIt = store.deployedState.error ? "error" : store.deployedState.read_at;
  console.log(JSON.stringify(out));
})().catch(err => { console.error(err); process.exitCode = 1; });
"""


def test_r4_only_the_newest_reply_is_applied():
    """Review 801: each fetch has a sequence number; a reply, success or error,
    applies only when newer than the last one applied, judged after its body."""
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    js = _JS.read_text()
    sig = "async fetchDeployedState() {"
    start = js.index(sig) + len(sig)
    body = js[start : js.index("\n        },", start)]
    script = f"const BODY = {json.dumps(body)};\n" + _SEQ_HARNESS
    ran = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=10)
    assert ran.returncode == 0, ran.stderr
    out = json.loads(ran.stdout)
    assert out["olderAfterNewer"] == "new"
    assert out["newerError"]
    assert out["olderError"] == "fresh"
    assert out["errorWhilePending"]
    assert out["afterIt"] == "error"
    # Judged after the body is parsed: the check follows resp.json().
    assert body.index("await resp.json()") < body.index("_deployedApplied")


def test_r3_every_overview_activation_fetches_the_deployed_state():
    """Review 797: leaving Overview stops its interval; returning must read again,
    as the Backup tab does, not show the kept reading until the next tick."""
    js = _JS.read_text()
    case = js[js.index('case "overview":') : js.index('case "internals":')]
    lines = [
        ln.strip()
        for ln in case.splitlines()
        if "fetchDeployedState()" in ln and "setInterval" not in ln
    ]
    assert lines == ["this.fetchDeployedState();"], lines


def test_r3_the_card_and_the_line_show_the_readings_time():
    js = _JS.read_text()
    as_of = js[js.index("deployedAsOf() {") :][:600]
    assert "read_at" in as_of and "as of " in as_of
    # An unchecked or moved reading says so beside its time (review LOW 4).
    assert "facts.reading" in as_of and ".words" in as_of
    card = (_ROOT / "templates" / "partials" / "tabs" / "backup.html").read_text()
    block = card[card.index("What this machine runs") : card.index("<!-- Updating overlay -->")]
    assert "s.deployedAsOf()" in block
    assert (
        "s.deployedAsOf()"
        in (_ROOT / "templates" / "partials" / "tabs" / "overview.html").read_text()
    )


def test_793_the_overview_shortcut_is_a_keyboard_button():
    overview = (_ROOT / "templates" / "partials" / "tabs" / "overview.html").read_text()
    start = overview.index("What this machine runs vs origin/main")
    block = overview[start : overview.index("</template>", start)]
    assert '<button type="button"' in block and "deployed-shortcut" in block
    assert "@click=\"s.navigateTo('backup')\"" in block
    css = (_ROOT / "webui" / "css" / "dashboard.css").read_text()
    assert ".deployed-shortcut:focus-visible" in css


def test_r12_the_card_says_how_many_edited_files_are_not_named():
    card = (_ROOT / "templates" / "partials" / "tabs" / "backup.html").read_text()
    block = card[card.index("What this machine runs") : card.index("<!-- Updating overlay -->")]
    assert "omitted_words" in block


def test_r9_the_card_labels_a_commit_whose_running_side_is_unread():
    card = (_ROOT / "templates" / "partials" / "tabs" / "backup.html").read_text()
    assert "disk_running_unread: 'on disk (running side unread)'" in card
