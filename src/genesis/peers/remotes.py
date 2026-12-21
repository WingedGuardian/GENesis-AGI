"""Remote Genesis installs this one collects from, and the owner's levers on what it collected.

The owner commands only write rows: a remote's URL and the NAME of the bearer
this install presents there, or an ``owner_action`` on a collected message. The
collector carries actions out inside the runtime, so nothing here needs the
runtime or a bearer value. A bearer value is read only to refuse a missing or
colliding one, and never printed, stored or logged.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from genesis.peers.registry import PeerRegistry, a2a_url, identifier


class Refusal(ValueError):
    """A refusal safe to print: a fixed string, or one built only from validated
    identifiers and enum values; never a credential value."""


TOKEN_NAME = re.compile(r"GENESIS_REMOTE_[A-Z0-9_]+_TOKEN")
STATES = ("limited", "admitted", "reply_pending", "reply_held", "replied", "no_reply", "failed")
TERMINAL = ("replied", "no_reply", "failed")
# States each owner action accepts. An admitted row is never dropped while its
# turn runs; `remove --drop-held` marks it and the collector drops it at the end.
RELEASABLE = ("limited", "reply_held")
DROPPABLE = ("limited", "reply_pending", "reply_held")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _load_secrets() -> None:
    """Load secrets.env as the server does, so a check sees the server's values.

    A file the parser can only partly load would hide a credential the running
    server still holds (it loaded the file before it broke), so the collision
    check would pass against an incomplete set: refuse instead.
    """
    from dotenv import load_dotenv

    from genesis.env import secrets_path
    from genesis.runtime.init.secrets import unloadable_secrets_file

    if unloadable_secrets_file() is not None:
        raise Refusal("secrets.env is missing or cannot be read completely")
    load_dotenv(str(secrets_path()), override=True)


def token_name(value: str) -> str:
    if not isinstance(value, str) or not TOKEN_NAME.fullmatch(value):
        raise Refusal("invalid remote credential name")
    return value


def _matches_local_secret(value: str) -> bool:
    """The internal API token and dashboard signing key, read only, never created.

    In the server these are compared from memory; a CLI process has neither, so
    read the files directly: a remote bearer must never equal either.
    """
    import hmac
    from pathlib import Path

    from genesis.env import internal_api_token_path

    # The signing key path is the one dashboard/auth.py get_or_create_secret_key writes.
    for path in (internal_api_token_path(), Path.home() / ".genesis" / "flask_secret_key"):
        try:
            secret = path.read_text().strip()
        except FileNotFoundError:
            continue  # never created: nothing to collide with
        if secret and hmac.compare_digest(value.encode(), secret.encode()):
            return True
    return False


async def _same_owner_peer(db, peer_id: str) -> None:
    row = await (
        await db.execute(
            "SELECT 1 FROM peers WHERE peer_id=? AND active=1 AND same_owner=1", (peer_id,)
        )
    ).fetchone()
    if row is None:
        raise Refusal("remote requires an enrolled, active, same-owner peer")


async def add(registry: PeerRegistry, peer_id: str, url: str, name: str) -> None:
    from genesis.env import bearer_token
    from genesis.peers.auth import credential_conflicts

    identifier(peer_id)
    a2a_url(url)
    token_name(name)
    _load_secrets()
    # Absent, or equal to any other credential here: refused without printing
    # it. An equal GENESIS_*_TOKEN would also switch off this install's peer API.
    value = bearer_token(name)
    if not value or credential_conflicts((name,)) or _matches_local_secret(value):
        raise Refusal("remote credential missing or not distinct")
    async with registry.transaction() as db:
        await _same_owner_peer(db, peer_id)
        # One credential name per remote, so one bearer can never reach two installs.
        if await (
            await db.execute(
                "SELECT 1 FROM peer_remotes WHERE token_name=? AND peer_id<>?", (name, peer_id)
            )
        ).fetchone():
            raise Refusal("remote credential name already used by another remote")
        now = _now()
        await db.execute(
            "INSERT INTO peer_remotes(peer_id,url,token_name,enabled,created_at,updated_at) "
            "VALUES(?,?,?,1,?,?) ON CONFLICT(peer_id) DO UPDATE SET "
            "url=excluded.url,token_name=excluded.token_name,updated_at=excluded.updated_at",
            (peer_id, url, name, now, now),
        )


async def rows(registry: PeerRegistry) -> list[dict]:
    async with registry.connection() as db:
        return [
            dict(row)
            for row in await (
                await db.execute("SELECT * FROM peer_remotes ORDER BY peer_id")
            ).fetchall()
        ]


async def set_enabled(registry: PeerRegistry, peer_id: str, enabled: bool) -> None:
    identifier(peer_id)
    async with registry.transaction() as db:
        result = await db.execute(
            "UPDATE peer_remotes SET enabled=?,updated_at=? WHERE peer_id=?",
            (int(enabled), _now(), peer_id),
        )
        if result.rowcount != 1:
            raise Refusal("unknown remote")


async def remove(registry: PeerRegistry, peer_id: str, *, drop_held: bool = False) -> dict:
    """Delete the remote once none of its rows still holds work.

    With ``drop_held`` the remote is disabled and every open row is marked for
    the collector to drop; ``removed`` stays false until those rows are gone.
    """
    identifier(peer_id)
    marks = ",".join("?" for _ in TERMINAL)
    async with registry.transaction() as db:
        if not await (
            await db.execute("SELECT 1 FROM peer_remotes WHERE peer_id=?", (peer_id,))
        ).fetchone():
            raise Refusal("unknown remote")
        if drop_held:
            await db.execute(
                "UPDATE peer_remotes SET enabled=0,updated_at=? WHERE peer_id=?",
                (_now(), peer_id),
            )
            await db.execute(
                f"UPDATE peer_collected SET owner_action='drop' WHERE peer_id=? AND state NOT IN ({marks})",  # noqa: S608 — placeholders only
                (peer_id, *TERMINAL),
            )
        (waiting,) = await (
            await db.execute(
                f"SELECT count(*) FROM peer_collected WHERE peer_id=? AND state NOT IN ({marks})",  # noqa: S608 — placeholders only
                (peer_id, *TERMINAL),
            )
        ).fetchone()
        if waiting and not drop_held:
            raise Refusal("remote still holds collected work; use --drop-held")
        if not waiting:
            await db.execute("DELETE FROM peer_remotes WHERE peer_id=?", (peer_id,))
        return {"removed": not waiting, "waiting": waiting}


async def _known_peer(db, peer_id: str) -> None:
    """A typo in a peer id must not read as "nothing held"."""
    identifier(peer_id)
    if not await (await db.execute("SELECT 1 FROM peers WHERE peer_id=?", (peer_id,))).fetchone():
        raise Refusal("unknown peer")


async def collected(registry: PeerRegistry, peer_id: str, state: str | None = None) -> list[dict]:
    """Ids, states and text sizes; never the text."""
    if state is not None and state not in STATES:
        raise Refusal("unknown collected state")
    sql = (
        "SELECT remote_message_id,remote_context_id,epoch,state,detail,attempt,owner_action,"
        "collected_at,finished_at,length(CAST(in_text AS BLOB)) AS in_bytes,"
        "length(CAST(out_text AS BLOB)) AS out_bytes FROM peer_collected WHERE peer_id=?"
    )
    values: tuple = (peer_id,)
    if state is not None:
        sql += " AND state=?"
        values += (state,)
    async with registry.connection() as db:
        await _known_peer(db, peer_id)
        return [
            dict(row)
            for row in await (await db.execute(sql + " ORDER BY collected_at", values)).fetchall()
        ]


async def show(registry: PeerRegistry, peer_id: str, message_id: str) -> list[dict]:
    async with registry.connection() as db:
        await _known_peer(db, peer_id)
        found = [
            dict(row)
            for row in await (
                await db.execute(
                    "SELECT remote_message_id,epoch,state,in_text,out_text FROM peer_collected "
                    "WHERE peer_id=? AND remote_message_id=?",
                    (peer_id, message_id),
                )
            ).fetchall()
        ]
    if not found:
        raise Refusal("unknown collected message")
    return found


async def mark(
    registry: PeerRegistry,
    peer_id: str,
    action: str,
    message_id: str | None = None,
    epoch: str | None = None,
) -> int:
    """Write ``owner_action`` on the rows the action accepts; the collector carries it out.

    A message id the remote reused across re-registrations can match one row per
    epoch: ``--message`` then acts on one only when ``epoch`` names it.
    """
    if action not in ("release", "drop"):
        raise Refusal("unknown collected action")
    if epoch is not None and message_id is None:
        raise Refusal("--epoch applies to --message only")
    accepted = RELEASABLE if action == "release" else DROPPABLE
    marks = ",".join("?" for _ in accepted)
    async with registry.transaction() as db:
        await _known_peer(db, peer_id)
        if message_id is not None:
            rows = [
                (row[0], row[1])
                for row in await (
                    await db.execute(
                        "SELECT state, epoch FROM peer_collected WHERE peer_id=? "
                        "AND remote_message_id=?",
                        (peer_id, message_id),
                    )
                ).fetchall()
                if epoch is None or row[1] == epoch
            ]
            if not rows:
                raise Refusal("unknown collected message")
            if not any(state in accepted for state, _ in rows):
                raise Refusal(f"{action} does not apply to a {rows[0][0]} message")
            if len({row_epoch for state, row_epoch in rows if state in accepted}) > 1:
                raise Refusal(
                    "message id is collected under more than one epoch; pass --epoch "
                    "(see `collected show`)"
                )
        result = await db.execute(
            f"UPDATE peer_collected SET owner_action=? WHERE peer_id=? AND state IN ({marks})"  # noqa: S608 — placeholders only
            + (" AND remote_message_id=?" if message_id is not None else "")
            + (" AND epoch=?" if epoch is not None else ""),
            (
                action,
                peer_id,
                *accepted,
                *((message_id,) if message_id is not None else ()),
                *((epoch,) if epoch is not None else ()),
            ),
        )
        return result.rowcount
