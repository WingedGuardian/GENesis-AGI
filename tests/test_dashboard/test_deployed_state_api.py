"""GET /api/genesis/deployed-state: detail goes to the same callers as the
dashboard's terminal (the internal bearer, or whoever is_authenticated admits:
everyone the network gate admits when no password is set, a logged-in session
when one is; owner ruling 2026-12-30); everyone else gets counts only."""

from __future__ import annotations

import importlib

import pytest
from flask import Flask

from genesis.dashboard import auth as auth_mod
from genesis.dashboard.api import blueprint
from genesis.dashboard.routes import deployed_state as route

ds = importlib.import_module("genesis.observability.snapshots.deployed_state")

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


@pytest.fixture()
def client(tmp_path, monkeypatch):
    token_file = tmp_path / "internal_api_token"
    monkeypatch.setattr("genesis.env.internal_api_token_path", lambda: token_file)
    auth_mod._internal_token_cache = None
    calls = []

    def collect(repo, home):
        calls.append(1)
        return dict(READING)

    monkeypatch.setattr(ds, "collect", collect)
    # What the kept reading describes does not move unless a test says so.
    monkeypatch.setattr(route, "_fingerprint", lambda: ("unchanged",), raising=False)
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
    assert fetch.count("this.deployedState = ") >= 2 and "error:" in fetch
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
    prints = iter([("a",), ("a",), ("b",), ("b",), None, None])
    monkeypatch.setattr(route, "_fingerprint", lambda: next(prints))
    for _ in range(6):
        client.get("/api/genesis/deployed-state")
    assert len(client.calls) == 2
    monkeypatch.setattr(route, "_CACHE_TTL_S", 0.0)
    monkeypatch.setattr(route, "_fingerprint", lambda: None)
    client.get("/api/genesis/deployed-state")
    assert len(client.calls) == 3  # past the TTL, an unreadable fingerprint keeps nothing


def test_queued_requests_share_one_reading_when_the_fingerprint_cannot_be_read(client, monkeypatch):
    """A wedged git or systemd is when a reading is slowest: requests queued behind
    one reading take it, instead of each running its own under the lock."""
    import threading
    import time as _time

    monkeypatch.setattr(route, "_fingerprint", lambda: None)
    started = threading.Event()

    def slow(repo, home):
        client.calls.append(1)
        started.set()
        _time.sleep(0.3)
        return dict(READING)

    monkeypatch.setattr(ds, "collect", slow)
    first = threading.Thread(target=route._reading)
    first.start()
    assert started.wait(5)
    queued = [threading.Thread(target=route._reading) for _ in range(4)]
    for t in queued:
        t.start()
    for t in [first, *queued]:
        t.join(10)
    assert len(client.calls) == 1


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


def test_the_fingerprint_moves_with_head_origin_the_server_and_an_update(tmp_path, monkeypatch):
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
    invocation = {"id": "inv-1"}
    monkeypatch.setattr(route, "_server_invocation", lambda: invocation["id"])
    first = route._fingerprint()
    assert first is not None and first == route._fingerprint()
    git("commit", "-q", "--allow-empty", "-m", "two")
    second = route._fingerprint()
    assert second != first
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    third = route._fingerprint()
    assert third != second
    invocation["id"] = "inv-2"
    fourth = route._fingerprint()
    assert fourth != third
    (home / "update_state.json").write_text("{}")
    assert route._fingerprint() != fourth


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
