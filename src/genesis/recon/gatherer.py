"""ReconGatherer — checks watchlist projects for GitHub releases and stars via gh CLI."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

import aiosqlite

from genesis.db.crud import knowledge, observations
from genesis.recon.gh_cli import run_gh

logger = logging.getLogger(__name__)

_RELEASES_PER_PROJECT = 2
_MAX_BODY_CHARS = 1000


@dataclass(frozen=True)
class GatherResult:
    """Summary of a recon gathering run."""

    checked: int = 0
    new_findings: int = 0
    errors: int = 0
    details: list[str] = field(default_factory=list)


def _release_hash(repo: str, tag_name: str) -> str:
    """Deterministic content hash for a release — used for dedup."""
    return hashlib.sha256(f"{repo}:{tag_name}".encode()).hexdigest()[:16]


def _stars_hash(repo: str, count: int) -> str:
    """Deterministic content hash for a star count — deduplicates unchanged counts."""
    return hashlib.sha256(f"{repo}:stars:{count}".encode()).hexdigest()[:16]


class ReconGatherer:
    """Gathers GitHub releases for watchlist projects via the gh CLI.

    Findings are informational — visible via dashboard and recon_findings MCP
    tool. Push alerts are NOT sent; those are reserved for critical infra issues
    (see health_outreach.py).
    """

    def __init__(self, db: aiosqlite.Connection) -> None:
        self._db = db

    async def gather_releases(self) -> GatherResult:
        """Check all watchlist projects for new releases. Returns summary."""
        projects = self._load_watchlist()
        release_projects = [
            p for p in projects if "releases" in p.get("track", [])
        ]

        if not release_projects:
            return GatherResult(details=["No projects track releases"])

        checked = 0
        new_total = 0
        errors = 0
        details: list[str] = []

        for project in release_projects:
            try:
                new_count = await self._check_releases(project)
                checked += 1
                new_total += new_count
                if new_count > 0:
                    details.append(
                        f"{project['name']}: {new_count} new release(s)"
                    )
            except Exception:
                errors += 1
                details.append(f"{project['name']}: error checking releases")
                logger.error(
                    "Failed to check releases for %s",
                    project.get("name", "unknown"),
                    exc_info=True,
                )

        result = GatherResult(
            checked=checked,
            new_findings=new_total,
            errors=errors,
            details=details,
        )
        logger.info(
            "Recon gather: checked=%d, new=%d, errors=%d",
            result.checked,
            result.new_findings,
            result.errors,
        )
        return result

    async def gather_stars(self) -> GatherResult:
        """Check star counts for watchlist projects. Store changes as findings."""
        projects = self._load_watchlist()
        star_projects = [
            p for p in projects if "stars" in p.get("track", [])
        ]

        if not star_projects:
            return GatherResult(details=["No projects track stars"])

        checked = 0
        new_total = 0
        errors = 0
        details: list[str] = []

        for project in star_projects:
            try:
                stored = await self._check_stars(project)
                checked += 1
                if stored:
                    new_total += 1
                    details.append(stored)
            except Exception:
                errors += 1
                details.append(f"{project['name']}: error checking stars")
                logger.error(
                    "Failed to check stars for %s",
                    project.get("name", "unknown"),
                    exc_info=True,
                )

        result = GatherResult(
            checked=checked, new_findings=new_total,
            errors=errors, details=details,
        )
        logger.info(
            "Star gather: checked=%d, new=%d, errors=%d",
            result.checked, result.new_findings, result.errors,
        )
        return result

    async def _check_stars(self, project: dict) -> str | None:
        """Check a single project's star count. Returns detail string if changed."""
        repo = project.get("repo", "")
        if not repo:
            return None

        raw = await self._run_gh(
            "gh", "api", f"repos/{repo}", "--jq", ".stargazers_count",
        )
        if not raw:
            return None

        try:
            count = int(raw)
        except ValueError:
            logger.warning("Non-integer star count for %s: %s", repo, raw)
            return None

        name = project.get("name", repo)
        content_hash = _stars_hash(repo, count)

        if await observations.exists_by_hash(
            self._db, source="recon", content_hash=content_hash
        ):
            return None  # Count unchanged

        # Get previous count for delta
        prev_count = await self._get_previous_star_count(name)
        delta = count - prev_count if prev_count is not None else None
        delta_str = f" ({'+' if delta > 0 else ''}{delta} since last check)" if delta is not None else ""
        content = f"{name}: {count} stars{delta_str}"

        now = datetime.now(UTC).isoformat()
        await observations.create(
            self._db,
            id=str(uuid.uuid4()),
            source="recon",
            type="finding",
            category="github_stars",
            content=content,
            # Star-count deltas are vanity/informational signal — pin them to
            # "low" regardless of the watched project's priority so they don't
            # crowd the high-priority recon lane or trigger proactive delivery.
            priority="low",
            created_at=now,
            content_hash=content_hash,
        )

        logger.info("Star count recorded: %s", content)
        return content

    async def _get_previous_star_count(self, name: str) -> int | None:
        """Get the most recent star count for a project from observations.

        Content format: "Name: 30 stars (+5 since last check)"
        """
        try:
            cursor = await self._db.execute(
                "SELECT content FROM observations "
                "WHERE source = 'recon' AND category = 'github_stars' "
                "AND content LIKE ? "
                "ORDER BY created_at DESC LIMIT 1",
                (f"{name}: %",),
            )
            row = await cursor.fetchone()
            if not row:
                return None
            # Content format: "Name: 30 stars (+5 since last check)"
            text = row[0] if isinstance(row, tuple) else row["content"]
            # Extract the number before " stars"
            parts = text.split(" stars")[0].rsplit(": ", 1)
            if len(parts) == 2:
                return int(parts[1])
        except Exception:
            logger.debug("Could not parse previous star count for %s", name, exc_info=True)
        return None

    async def _release_candidates(self, repo: str) -> list:
        """Recent release window, with a latest-stable fallback.

        This is a bounded watch, not a complete release-history backfill.
        """
        raw = await self._run_gh(
            "gh", "api",
            f"repos/{repo}/releases",
            "--jq", f".[0:{_RELEASES_PER_PROJECT * 3}]",  # Fetch extra to filter pre-releases
        )
        if not raw:
            logger.warning("No release data from gh for %s", repo)
            return []

        try:
            releases = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            logger.warning("Invalid JSON from gh for %s: %s", repo, raw[:200])
            return []

        if not isinstance(releases, list):
            logger.warning("Unexpected release format for %s: %s", repo, type(releases))
            return []

        if not any(
            isinstance(r, dict) and r.get("tag_name")
            and not r.get("prerelease") and not r.get("draft")
            for r in releases
        ):
            # Prerelease bursts can span arbitrarily many API pages. The stable
            # endpoint is independent of that window; do not paginate history.
            latest_raw = await self._run_gh("gh", "api", f"repos/{repo}/releases/latest")
            if not latest_raw:
                return []  # Includes repositories with no published stable release.
            try:
                latest = json.loads(latest_raw)
            except (json.JSONDecodeError, ValueError):
                logger.warning("Invalid latest release JSON for %s", repo)
                return []
            releases = [latest]
        return releases

    async def _check_releases(self, project: dict) -> int:
        """Check at most two stable candidates, preserving identity/time dedup."""
        repo = project.get("repo", "")
        if not repo:
            logger.warning("Watchlist project %s has no repo", project.get("name"))
            return 0
        releases = await self._release_candidates(repo)

        # Get timestamp gate: last recorded release for this project
        last_published = await self._get_last_release_timestamp(project.get("name", repo))

        new_count = 0
        processed = 0
        for release in releases:
            if not isinstance(release, dict):
                continue

            # Skip pre-releases and unpublished drafts (also validate fallback).
            if release.get("prerelease", False) or release.get("draft", False):
                continue

            # Limit to _RELEASES_PER_PROJECT stable releases
            if processed >= _RELEASES_PER_PROJECT:
                break
            processed += 1

            tag_name = release.get("tag_name", "")
            if not tag_name:
                continue

            # Timestamp gate: skip releases published before last gather
            published = release.get("published_at", "")
            if last_published and published and published <= last_published:
                continue

            content_hash = _release_hash(repo, tag_name)

            if await observations.exists_by_hash(
                self._db, source="recon", content_hash=content_hash
            ):
                continue

            html_url = release.get("html_url", "")

            # New release — route through intake pipeline
            name = release.get("name", tag_name)
            body = release.get("body", "") or ""

            if len(body) > _MAX_BODY_CHARS:
                body = body[:_MAX_BODY_CHARS] + "\n... (truncated)"

            content = f"{project['name']} {name}\n\nReleased: {published}\n{body}"
            if html_url:
                content += f"\n\nSource: {html_url}"

            try:
                # Inside the try: a failed lookup (the intake import, a database
                # error) says nothing about whether intake stored the release, so
                # it takes the same fallback as a failed intake.
                if html_url and await self._release_in_knowledge_base(html_url):
                    continue
                from genesis.surplus.intake import IntakeSource, run_intake
                await run_intake(
                    content=content,
                    source=IntakeSource.GITHUB_LANDSCAPE,
                    source_task_type="github_releases",
                    db=self._db,
                )
            except Exception:
                # Fallback: store as observation directly (old behavior)
                logger.warning(
                    "Intake or its stored-release lookup failed for release %s — falling back to direct observation",
                    tag_name,
                    exc_info=True,
                )
                now = datetime.now(UTC).isoformat()
                await observations.create(
                    self._db,
                    id=str(uuid.uuid4()),
                    source="recon",
                    type="finding",
                    category="github_releases",
                    content=content,
                    priority=project.get("priority", "medium"),
                    created_at=now,
                    content_hash=content_hash,
                )
            new_count += 1

        return new_count

    async def _release_in_knowledge_base(self, html_url: str) -> bool:
        """True when intake already stored this release as a knowledge unit.

        Intake routes releases to the knowledge base, not to observations, so the
        observation hash above never matches one intake stored, and every gather
        re-ingested them. The content ends with a
        "Source: <html_url>" line, which intake keeps as the body's last line. Only
        that last line counts: a whole-line match keeps v2.1.8 from counting as
        v2.1.80, and the end anchor keeps a "Source:" line inside another
        release's notes (outside text) from counting at all. Only units the
        release intake wrote count, so a note another writer stored in the same
        domain, ending with a release's Source line, never hides that release.
        """
        # Imported here, as run_intake is in _check_releases: importing
        # surplus.intake first runs genesis.surplus's __init__ (scheduler,
        # executor, queue), which the gatherer needs only once a release is in hand.
        from genesis.surplus.intake import IntakeSource, _domain_for_source

        source = IntakeSource.GITHUB_LANDSCAPE
        return await knowledge.unit_ends_with(
            self._db,
            domain=_domain_for_source(source, "github_releases"),
            source_doc=f"intake:{source.value}",
            tail=f"\nSource: {html_url}",
        )

    async def _get_last_release_timestamp(self, project_name: str) -> str | None:
        """Get the most recent release timestamp for a project from observations."""
        try:
            cursor = await self._db.execute(
                "SELECT content FROM observations "
                "WHERE source IN ('recon', 'intake:github_landscape') "
                "AND category = 'github_releases' "
                "AND content LIKE ? "
                "ORDER BY created_at DESC LIMIT 1",
                (f"{project_name} %",),
            )
            row = await cursor.fetchone()
            if not row:
                return None
            # Extract "Released: 2026-05-10T..." from content
            text = row[0] if isinstance(row, tuple) else row["content"]
            for line in text.split("\n"):
                if line.startswith("Released: "):
                    return line[len("Released: "):].strip()
        except Exception:
            logger.debug("Could not get last release timestamp for %s", project_name, exc_info=True)
        return None

    async def _run_gh(self, *args: str) -> str:
        """Run gh CLI command with timeout. Returns stdout or empty on failure.

        Delegates to the shared ``gh_cli.run_gh`` (single source of truth for the
        subprocess/timeout/kill handling); kept as a method so existing call
        sites and tests that patch ``ReconGatherer._run_gh`` are unaffected.
        """
        return await run_gh(*args)

    @staticmethod
    def _load_watchlist() -> list[dict]:
        """Active watchlist: base minus user-disabled, plus the install overlay.

        Delegates to the shared ``recon.watchlist`` store so the gatherer, the
        recon MCP view, and the dashboard editor all agree on one
        merged-and-tombstoned list (the loaders used to diverge — the MCP read
        base-only, so overlay edits were invisible there).
        """
        from genesis.recon import watchlist
        return watchlist.active_entries()
