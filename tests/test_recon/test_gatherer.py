"""Tests for ReconGatherer — watchlist release monitoring."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest

from genesis.db import schema
from genesis.db.crud import observations
from genesis.recon.gatherer import GatherResult, ReconGatherer, _release_hash, _stars_hash

# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture
async def db():
    async with aiosqlite.connect(":memory:") as conn:
        conn.row_factory = aiosqlite.Row
        for ddl in schema.TABLES.values():
            await conn.execute(ddl)
        await conn.commit()
        yield conn


def _fake_releases(repo: str = "anthropics/claude-code") -> list[dict]:
    """Return a list of fake GitHub release dicts."""
    return [
        {
            "tag_name": "v2.1.80",
            "name": "v2.1.80",
            "published_at": "2026-03-19T22:08:48Z",
            "body": "## What's changed\n\n- Added rate_limits field",
            "html_url": f"https://github.com/{repo}/releases/tag/v2.1.80",
        },
        {
            "tag_name": "v2.1.79",
            "name": "v2.1.79",
            "published_at": "2026-03-18T22:29:36Z",
            "body": "Bug fixes and improvements",
            "html_url": f"https://github.com/{repo}/releases/tag/v2.1.79",
        },
    ]


_WATCHLIST = [
    {
        "name": "Claude Code",
        "repo": "anthropics/claude-code",
        "track": ["releases", "commits"],
        "priority": "high",
        "notes": "Primary intelligence layer.",
    },
    {
        "name": "Cognee",
        "repo": "topoteretes/cognee",
        "track": ["releases", "commits"],
        "priority": "medium",
        "notes": "Knowledge graph.",
    },
    {
        "name": "NoReleases",
        "repo": "example/no-releases",
        "track": ["commits"],
        "priority": "low",
        "notes": "Only commits.",
    },
]


# ── helpers ─────────────────────────────────────────────────────────────────


def _mock_subprocess(stdout: str, returncode: int = 0):
    """Create a mock for asyncio.create_subprocess_exec."""
    mock_proc = AsyncMock()
    mock_proc.communicate.return_value = (
        stdout.encode(),
        b"",
    )
    mock_proc.returncode = returncode
    mock_proc.pid = 12345

    async def create_subprocess(*args, **kwargs):
        return mock_proc

    return create_subprocess


# ── tests ───────────────────────────────────────────────────────────────────


class TestReleaseHash:
    def test_deterministic(self):
        h1 = _release_hash("anthropics/claude-code", "v2.1.80")
        h2 = _release_hash("anthropics/claude-code", "v2.1.80")
        assert h1 == h2

    def test_different_for_different_tags(self):
        h1 = _release_hash("anthropics/claude-code", "v2.1.80")
        h2 = _release_hash("anthropics/claude-code", "v2.1.79")
        assert h1 != h2

    def test_different_for_different_repos(self):
        h1 = _release_hash("anthropics/claude-code", "v1.0.0")
        h2 = _release_hash("frdel/agent-zero", "v1.0.0")
        assert h1 != h2

    def test_length(self):
        h = _release_hash("anthropics/claude-code", "v2.1.80")
        assert len(h) == 16


class TestGatherResult:
    def test_defaults(self):
        r = GatherResult()
        assert r.checked == 0
        assert r.new_findings == 0
        assert r.errors == 0
        assert r.details == []

    def test_frozen(self):
        r = GatherResult(checked=1, new_findings=2, errors=0)
        with pytest.raises(AttributeError):
            r.checked = 5  # type: ignore[misc]


class TestGatherReleases:
    @pytest.mark.asyncio
    async def test_stable_release_behind_prerelease_pages(self, db):
        """A stable release beyond the first API page is still found once."""
        project = {"name": "Sample", "repo": "example/sample", "track": ["releases"]}
        stable = {**_fake_releases("example/sample")[0], "prerelease": False}
        history = [
            {"tag_name": f"v3.0.0-rc.{i}", "prerelease": True}
            for i in range(60)
        ] + [stable]

        async def github(*args):
            endpoint = args[2]
            if endpoint.endswith("/releases/latest"):
                return json.dumps(stable)
            assert endpoint == "repos/example/sample/releases"
            # GitHub defaults to a 30-item page; the existing jq takes six.
            return json.dumps(history[:30][:6])

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=[project]),
            patch.object(ReconGatherer, "_run_gh", side_effect=github),
            patch("genesis.surplus.intake.run_intake", side_effect=RuntimeError("offline")),
        ):
            first = await ReconGatherer(db).gather_releases()
            second = await ReconGatherer(db).gather_releases()

        assert first.new_findings == 1
        assert second.new_findings == 0
        rows = await observations.query(db, source="recon", category="github_releases")
        assert len(rows) == 1
        assert rows[0]["content_hash"] == _release_hash(project["repo"], stable["tag_name"])

    @pytest.mark.asyncio
    async def test_latest_stable_routes_through_intake(self, db):
        project = {"name": "Sample", "repo": "example/sample"}
        stable = _fake_releases("example/sample")[0]
        with (
            patch.object(ReconGatherer, "_run_gh", side_effect=["[]", json.dumps(stable)]),
            patch("genesis.surplus.intake.run_intake", new_callable=AsyncMock) as intake,
        ):
            count = await ReconGatherer(db)._check_releases(project)
        assert count == 1
        intake.assert_awaited_once()
        assert intake.call_args.kwargs["source_task_type"] == "github_releases"
        assert intake.call_args.kwargs["source"].value == "github_landscape"
        assert "Sample v2.1.80" in intake.call_args.kwargs["content"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("latest", [
        "", "invalid-json", "[]", "null", "{}",
        '{"tag_name":"v3-rc","prerelease":true}',
        '{"tag_name":"v3-draft","draft":true}',
    ])
    async def test_latest_unavailable_or_not_published_stable(self, db, latest):
        with patch.object(ReconGatherer, "_run_gh", side_effect=["[]", latest]) as github:
            count = await ReconGatherer(db)._check_releases({"name": "Sample", "repo": "example/sample"})
        assert count == 0
        assert github.await_count == 2

    @pytest.mark.asyncio
    async def test_recent_stable_window_keeps_two_release_limit(self, db):
        releases = [*_fake_releases(), {"tag_name": "v2.1.78"}]
        with (
            patch.object(ReconGatherer, "_run_gh", return_value=json.dumps(releases)) as github,
            patch("genesis.surplus.intake.run_intake", new_callable=AsyncMock) as intake,
        ):
            count = await ReconGatherer(db)._check_releases({"name": "Sample", "repo": "example/sample"})
        assert count == 2
        assert intake.await_count == 2
        assert github.await_count == 1

    @pytest.mark.asyncio
    async def test_stores_new_findings(self, db):
        gatherer = ReconGatherer(db)
        releases_json = json.dumps(_fake_releases())

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=_WATCHLIST),
            patch.object(
                ReconGatherer, "_run_gh", return_value=releases_json
            ),
        ):
            result = await gatherer.gather_releases()

        assert result.checked == 2  # Claude Code + Cognee (both track releases)
        # Claude Code gets 2 releases, Cognee also gets 2 (same mock)
        assert result.new_findings == 4
        assert result.errors == 0

        # Verify observations in DB
        rows = await observations.query(
            db, source="recon", type="finding", category="github_releases"
        )
        assert len(rows) == 4

    @pytest.mark.asyncio
    async def test_dedup_on_second_run(self, db):
        gatherer = ReconGatherer(db)
        releases_json = json.dumps(_fake_releases())

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=_WATCHLIST),
            patch.object(
                ReconGatherer, "_run_gh", return_value=releases_json
            ),
        ):
            result1 = await gatherer.gather_releases()
            result2 = await gatherer.gather_releases()

        assert result1.new_findings == 4
        assert result2.new_findings == 0  # all deduped

        rows = await observations.query(
            db, source="recon", type="finding", category="github_releases"
        )
        assert len(rows) == 4  # not 8

    @pytest.mark.asyncio
    async def test_filters_by_track(self, db):
        gatherer = ReconGatherer(db)
        releases_json = json.dumps(_fake_releases())

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=_WATCHLIST),
            patch.object(
                ReconGatherer, "_run_gh", return_value=releases_json
            ),
        ):
            result = await gatherer.gather_releases()

        # NoReleases project should be skipped (only tracks commits)
        assert result.checked == 2  # not 3

    @pytest.mark.asyncio
    async def test_handles_gh_failure(self, db):
        gatherer = ReconGatherer(db)

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=_WATCHLIST),
            patch.object(ReconGatherer, "_run_gh", return_value=""),
        ):
            result = await gatherer.gather_releases()

        assert result.checked == 2
        assert result.new_findings == 0
        assert result.errors == 0  # empty response is not an error, just no data

    @pytest.mark.asyncio
    async def test_handles_invalid_json(self, db):
        gatherer = ReconGatherer(db)

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=_WATCHLIST),
            patch.object(ReconGatherer, "_run_gh", return_value="not json"),
        ):
            result = await gatherer.gather_releases()

        assert result.checked == 2
        assert result.new_findings == 0
        assert result.errors == 0

    @pytest.mark.asyncio
    async def test_handles_unexpected_format(self, db):
        gatherer = ReconGatherer(db)

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=_WATCHLIST),
            patch.object(
                ReconGatherer, "_run_gh", return_value='{"not": "a list"}'
            ),
        ):
            result = await gatherer.gather_releases()

        assert result.new_findings == 0

    @pytest.mark.asyncio
    async def test_empty_watchlist(self, db):
        gatherer = ReconGatherer(db)

        with patch.object(ReconGatherer, "_load_watchlist", return_value=[]):
            result = await gatherer.gather_releases()

        assert result.checked == 0
        assert result.new_findings == 0

    @pytest.mark.asyncio
    async def test_project_without_repo(self, db):
        gatherer = ReconGatherer(db)
        no_repo = [{"name": "NoRepo", "track": ["releases"], "priority": "low"}]

        with patch.object(ReconGatherer, "_load_watchlist", return_value=no_repo):
            result = await gatherer.gather_releases()

        assert result.checked == 1
        assert result.new_findings == 0

    @pytest.mark.asyncio
    async def test_observation_content_format(self, db):
        gatherer = ReconGatherer(db)
        releases_json = json.dumps([_fake_releases()[0]])

        high_only = [w for w in _WATCHLIST if w["priority"] == "high"]

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=high_only),
            patch.object(
                ReconGatherer, "_run_gh", return_value=releases_json
            ),
        ):
            await gatherer.gather_releases()

        rows = await observations.query(
            db, source="recon", type="finding", category="github_releases"
        )
        assert len(rows) == 1
        content = rows[0]["content"]
        assert "Claude Code v2.1.80" in content
        assert "Released: 2026-03-19" in content
        assert "Source: https://github.com/" in content

    @pytest.mark.asyncio
    async def test_observation_priority_matches_watchlist(self, db):
        gatherer = ReconGatherer(db)
        releases_json = json.dumps([_fake_releases()[0]])

        high_only = [w for w in _WATCHLIST if w["priority"] == "high"]

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=high_only),
            patch.object(
                ReconGatherer, "_run_gh", return_value=releases_json
            ),
        ):
            await gatherer.gather_releases()

        rows = await observations.query(
            db, source="recon", type="finding", category="github_releases"
        )
        assert rows[0]["priority"] == "high"


class TestReleaseAlreadyInKnowledgeBase:
    """Intake stores releases as knowledge units, not observations, so the
    observation hash never matches and every gather re-ingested them. A release
    whose exact "Source: <url>" line is already in a unit counts as seen."""

    @staticmethod
    def _intake_into_kb(db):
        """A run_intake stand-in that stores the content as intake does."""
        n = 0

        async def _run_intake(*, content, source, source_task_type, db=db, **_):
            nonlocal n
            n += 1
            await db.execute(
                "INSERT INTO knowledge_units (id, project_type, domain, source_doc, "
                "concept, body, ingested_at) VALUES (?, 'genesis', 'intelligence.github', "
                "'intake:github_landscape', ?, ?, '2026-12-28T00:00:00+00:00')",
                (f"ku-{n}", f"concept {n}", content),
            )
            await db.commit()

        return _run_intake

    def test_intake_keeps_the_source_line_last(self):
        """The contract the dedup reads: intake stores a release's content with
        its "Source: <html_url>" line still the last line of the unit body."""
        from genesis.surplus.intake import atomize, kb_content_for_finding

        url = "https://github.com/example/sample/releases/tag/v2.1.80"
        content = f"Sample v2.1.80\n\nReleased: 2026-03-19\n## Notes\n- a change  \n\nSource: {url}"
        findings, _path = atomize(content, "github_releases")
        assert len(findings) == 1
        assert kb_content_for_finding(findings[0]).splitlines()[-1] == f"Source: {url}"

    @pytest.mark.asyncio
    async def test_second_gather_ingests_nothing(self, db):
        project = {"name": "Sample", "repo": "example/sample"}
        releases = json.dumps(_fake_releases("example/sample"))
        intake = AsyncMock(side_effect=self._intake_into_kb(db))
        with (
            patch.object(ReconGatherer, "_run_gh", return_value=releases),
            patch("genesis.surplus.intake.run_intake", intake),
        ):
            first = await ReconGatherer(db)._check_releases(project)
            second = await ReconGatherer(db)._check_releases(project)
        assert (first, second) == (2, 0)
        assert intake.await_count == 2

    @pytest.mark.asyncio
    async def test_a_stored_tag_does_not_hide_a_shorter_one(self, db):
        """v2.1.80 stored must not count v2.1.8 as seen: the shorter URL is a
        prefix of the stored line, so only a whole-line match keeps them apart."""
        project = {"name": "Sample", "repo": "example/sample"}
        intake = AsyncMock(side_effect=self._intake_into_kb(db))
        with (
            patch.object(
                ReconGatherer, "_run_gh",
                return_value=json.dumps(_fake_releases("example/sample")[:1]),
            ),
            patch("genesis.surplus.intake.run_intake", intake),
        ):
            assert await ReconGatherer(db)._check_releases(project) == 1  # v2.1.80
        shorter = {
            **_fake_releases("example/sample")[0],
            "tag_name": "v2.1.8",
            "name": "v2.1.8",
            "html_url": "https://github.com/example/sample/releases/tag/v2.1.8",
        }
        with (
            patch.object(ReconGatherer, "_run_gh", return_value=json.dumps([shorter])),
            patch("genesis.surplus.intake.run_intake", intake),
        ):
            assert await ReconGatherer(db)._check_releases(project) == 1
        assert intake.await_count == 2

    @pytest.mark.asyncio
    async def test_a_source_line_inside_another_release_body_does_not_count(self, db):
        """Release notes are outside text: a line naming another release's URL in
        the middle of a body must not mark that release as seen. Only the line the
        gatherer appends last counts."""
        project = {"name": "Sample", "repo": "example/sample"}
        victim = _fake_releases("example/sample")[0]
        await db.execute(
            "INSERT INTO knowledge_units (id, project_type, domain, source_doc, concept, body, "
            "ingested_at) VALUES ('ku-x', 'genesis', 'intelligence.github', 'intake:github_landscape', "
            "'c', ?, 'now')",
            (f"Other v1\n\nSource: {victim['html_url']}\nmore notes\n\n"
             "Source: https://github.com/example/other/releases/tag/v1",),
        )
        await db.commit()
        with (
            patch.object(ReconGatherer, "_run_gh", return_value=json.dumps([victim])),
            patch("genesis.surplus.intake.run_intake", new_callable=AsyncMock) as intake,
        ):
            assert await ReconGatherer(db)._check_releases(project) == 1
        intake.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unit_in_another_domain_does_not_count(self, db):
        project = {"name": "Sample", "repo": "example/sample"}
        release = _fake_releases("example/sample")[0]
        await db.execute(
            "INSERT INTO knowledge_units (id, project_type, domain, source_doc, concept, body, "
            "ingested_at) VALUES ('ku-x', 'genesis', 'research.web', 'web', 'c', ?, 'now')",
            (f"notes\n\nSource: {release['html_url']}",),
        )
        await db.commit()
        with (
            patch.object(ReconGatherer, "_run_gh", return_value=json.dumps([release])),
            patch("genesis.surplus.intake.run_intake", new_callable=AsyncMock) as intake,
        ):
            assert await ReconGatherer(db)._check_releases(project) == 1
        intake.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unit_another_writer_stored_in_the_domain_does_not_count(self, db):
        """A note a person or tool stored in the release domain can end with the
        release's own Source line; only the release intake's units count."""
        project = {"name": "Sample", "repo": "example/sample"}
        release = _fake_releases("example/sample")[0]
        await db.execute(
            "INSERT INTO knowledge_units (id, project_type, domain, source_doc, concept, body, "
            "ingested_at) VALUES ('ku-x', 'genesis', 'intelligence.github', 'knowledge_ingest', "
            "'c', ?, 'now')",
            (f"A note citing a release\n\nSource: {release['html_url']}",),
        )
        await db.commit()
        with (
            patch.object(ReconGatherer, "_run_gh", return_value=json.dumps([release])),
            patch("genesis.surplus.intake.run_intake", new_callable=AsyncMock) as intake,
        ):
            assert await ReconGatherer(db)._check_releases(project) == 1
        intake.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_release_without_url_is_still_ingested(self, db):
        project = {"name": "Sample", "repo": "example/sample"}
        release = {**_fake_releases("example/sample")[0], "html_url": ""}
        intake = AsyncMock(side_effect=self._intake_into_kb(db))
        with (
            patch.object(ReconGatherer, "_run_gh", return_value=json.dumps([release])),
            patch("genesis.surplus.intake.run_intake", intake),
        ):
            assert await ReconGatherer(db)._check_releases(project) == 1
            assert await ReconGatherer(db)._check_releases(project) == 1
        assert intake.await_count == 2

    @staticmethod
    async def _fallback_rows(db):
        cursor = await db.execute(
            "SELECT content FROM observations WHERE category = 'github_releases'"
        )
        return await cursor.fetchall()

    @pytest.mark.asyncio
    async def test_an_unimportable_intake_still_reaches_the_fallback(self, db):
        """Round 2: the stored-release lookup imports the intake module; when that
        import fails, the release is stored as a direct observation, as before."""
        import sys

        project = {"name": "Sample", "repo": "example/sample"}
        release = _fake_releases("example/sample")[0]
        with (
            patch.object(ReconGatherer, "_run_gh", return_value=json.dumps([release])),
            patch.dict(sys.modules, {"genesis.surplus.intake": None}),
        ):
            assert await ReconGatherer(db)._check_releases(project) == 1
        assert len(await self._fallback_rows(db)) == 1

    @pytest.mark.asyncio
    async def test_a_failed_lookup_reaches_the_fallback_not_intake(self, db):
        """A lookup that fails says nothing about whether the release is stored:
        the fallback stores a hash-deduped observation and intake never runs, so
        no duplicate knowledge unit can appear."""
        project = {"name": "Sample", "repo": "example/sample"}
        release = _fake_releases("example/sample")[0]
        with (
            patch.object(ReconGatherer, "_run_gh", return_value=json.dumps([release])),
            patch(
                "genesis.db.crud.knowledge.unit_ends_with",
                AsyncMock(side_effect=RuntimeError("database is locked")),
            ),
            patch("genesis.surplus.intake.run_intake", new_callable=AsyncMock) as intake,
        ):
            assert await ReconGatherer(db)._check_releases(project) == 1
            # The next gather skips it by the observation hash.
            assert await ReconGatherer(db)._check_releases(project) == 0
        intake.assert_not_awaited()
        assert len(await self._fallback_rows(db)) == 1


class TestRunGh:
    @pytest.mark.asyncio
    async def test_success(self, db):
        gatherer = ReconGatherer(db)

        with patch(
            "asyncio.create_subprocess_exec",
            side_effect=_mock_subprocess('["ok"]'),
        ):
            result = await gatherer._run_gh("gh", "api", "test")

        assert result == '["ok"]'

    @pytest.mark.asyncio
    async def test_nonzero_exit(self, db):
        gatherer = ReconGatherer(db)

        with patch(
            "asyncio.create_subprocess_exec",
            side_effect=_mock_subprocess("error", returncode=1),
        ):
            result = await gatherer._run_gh("gh", "api", "test")

        assert result == ""

    @pytest.mark.asyncio
    async def test_timeout(self, db):
        gatherer = ReconGatherer(db)
        captured_mock = {}

        async def slow_subprocess(*args, **kwargs):
            mock = AsyncMock()
            mock.pid = 12345

            async def slow_communicate():
                await asyncio.sleep(100)
                return b"", b""

            mock.communicate = slow_communicate
            captured_mock["proc"] = mock
            return mock

        with patch(
            "asyncio.create_subprocess_exec",
            side_effect=slow_subprocess,
        ):
            result = await gatherer._run_gh("gh", "api", "test")

        assert result == ""
        # Verify process cleanup: kill and wait must be called
        proc = captured_mock["proc"]
        proc.kill.assert_called_once()
        proc.wait.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_os_error(self, db):
        gatherer = ReconGatherer(db)

        with patch(
            "asyncio.create_subprocess_exec",
            side_effect=OSError("gh not found"),
        ):
            result = await gatherer._run_gh("gh", "api", "test")

        assert result == ""


class TestBodyTruncation:
    @pytest.mark.asyncio
    async def test_long_body_truncated(self, db):
        gatherer = ReconGatherer(db)
        long_body = "x" * 2000
        releases = [{
            "tag_name": "v1.0.0",
            "name": "v1.0.0",
            "published_at": "2026-01-01T00:00:00Z",
            "body": long_body,
            "html_url": "https://github.com/test/repo/releases/tag/v1.0.0",
        }]
        high_only = [{"name": "Test", "repo": "test/repo", "track": ["releases"], "priority": "medium"}]

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=high_only),
            patch.object(
                ReconGatherer, "_run_gh", return_value=json.dumps(releases)
            ),
        ):
            await gatherer.gather_releases()

        rows = await observations.query(
            db, source="recon", type="finding", category="github_releases"
        )
        assert len(rows) == 1
        content = rows[0]["content"]
        assert "... (truncated)" in content
        # Content should be bounded — body was 2000 chars, truncated to ~1000
        assert len(content) < 1500


# ── star tracking tests ──────────────────────────────────────────────────────

_STAR_WATCHLIST = [
    {
        "name": "GENesis-AGI",
        "repo": "WingedGuardian/GENesis-AGI",
        "track": ["stars"],
        "priority": "high",
    },
    {
        "name": "NoStars",
        "repo": "example/no-stars",
        "track": ["releases"],
        "priority": "low",
    },
]


class TestStarsHash:
    def test_deterministic(self):
        h1 = _stars_hash("WingedGuardian/GENesis-AGI", 30)
        h2 = _stars_hash("WingedGuardian/GENesis-AGI", 30)
        assert h1 == h2

    def test_different_for_different_counts(self):
        h1 = _stars_hash("WingedGuardian/GENesis-AGI", 30)
        h2 = _stars_hash("WingedGuardian/GENesis-AGI", 31)
        assert h1 != h2

    def test_length(self):
        h = _stars_hash("WingedGuardian/GENesis-AGI", 30)
        assert len(h) == 16


class TestGatherStars:
    @pytest.mark.asyncio
    async def test_stores_star_count(self, db):
        gatherer = ReconGatherer(db)

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=_STAR_WATCHLIST),
            patch.object(ReconGatherer, "_run_gh", return_value="30"),
        ):
            result = await gatherer.gather_stars()

        assert result.checked == 1  # Only GENesis-AGI tracks stars
        assert result.new_findings == 1
        assert result.errors == 0

        rows = await observations.query(
            db, source="recon", type="finding", category="github_stars"
        )
        assert len(rows) == 1
        assert "30 stars" in rows[0]["content"]

    @pytest.mark.asyncio
    async def test_star_findings_pinned_to_low_priority(self, db):
        """#13: github_stars findings are 'low' even when the watched project is
        high-priority, so vanity star deltas don't crowd the high recon lane."""
        gatherer = ReconGatherer(db)

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=_STAR_WATCHLIST),
            patch.object(ReconGatherer, "_run_gh", return_value="100"),
        ):
            await gatherer.gather_stars()

        # _STAR_WATCHLIST's GENesis-AGI project is priority "high"...
        rows = await observations.query(
            db, source="recon", type="finding", category="github_stars"
        )
        assert len(rows) == 1
        # ...but the star-count finding itself must be low.
        assert rows[0]["priority"] == "low"

    @pytest.mark.asyncio
    async def test_dedup_same_count(self, db):
        gatherer = ReconGatherer(db)

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=_STAR_WATCHLIST),
            patch.object(ReconGatherer, "_run_gh", return_value="30"),
        ):
            r1 = await gatherer.gather_stars()
            r2 = await gatherer.gather_stars()

        assert r1.new_findings == 1
        assert r2.new_findings == 0  # Same count, deduped

    @pytest.mark.asyncio
    async def test_records_delta(self, db):
        gatherer = ReconGatherer(db)

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=_STAR_WATCHLIST),
            patch.object(ReconGatherer, "_run_gh", return_value="30"),
        ):
            await gatherer.gather_stars()

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=_STAR_WATCHLIST),
            patch.object(ReconGatherer, "_run_gh", return_value="35"),
        ):
            result = await gatherer.gather_stars()

        assert result.new_findings == 1
        rows = await observations.query(
            db, source="recon", type="finding", category="github_stars"
        )
        assert len(rows) == 2
        latest = sorted(rows, key=lambda r: r["created_at"])[-1]
        assert "+5" in latest["content"]

    @pytest.mark.asyncio
    async def test_filters_by_track(self, db):
        gatherer = ReconGatherer(db)

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=_STAR_WATCHLIST),
            patch.object(ReconGatherer, "_run_gh", return_value="30"),
        ):
            result = await gatherer.gather_stars()

        # NoStars project should be skipped (only tracks releases)
        assert result.checked == 1

    @pytest.mark.asyncio
    async def test_handles_empty_response(self, db):
        gatherer = ReconGatherer(db)

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=_STAR_WATCHLIST),
            patch.object(ReconGatherer, "_run_gh", return_value=""),
        ):
            result = await gatherer.gather_stars()

        assert result.checked == 1
        assert result.new_findings == 0

    @pytest.mark.asyncio
    async def test_handles_non_integer(self, db):
        gatherer = ReconGatherer(db)

        with (
            patch.object(ReconGatherer, "_load_watchlist", return_value=_STAR_WATCHLIST),
            patch.object(ReconGatherer, "_run_gh", return_value="not a number"),
        ):
            result = await gatherer.gather_stars()

        assert result.new_findings == 0

    @pytest.mark.asyncio
    async def test_no_star_projects(self, db):
        gatherer = ReconGatherer(db)
        no_stars = [p for p in _STAR_WATCHLIST if "stars" not in p.get("track", [])]

        with patch.object(ReconGatherer, "_load_watchlist", return_value=no_stars):
            result = await gatherer.gather_stars()

        assert result.checked == 0
        assert "No projects track stars" in result.details
