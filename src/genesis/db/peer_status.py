"""Transactional public-state projection on existing native peer receipts."""

FORMAT = "%Y-%m-%dT%H:%M:%fZ"
PUBLIC_STATES = ("submitted", "working", "auth_required", "completed", "failed", "canceled")


def object_json(column):
    """Lazy guards keep malformed/non-object documents out of JSON extraction."""
    return f"CASE WHEN json_valid({column}) THEN CASE WHEN json_type({column})='object' THEN {column} ELSE '{{}}' END ELSE '{{}}' END"


PENDING = (
    "EXISTS(SELECT 1 FROM approval_requests WHERE status='pending' AND "
    "json_extract(json_valid(context),'\$.agent_session_id')=cc_sessions.id)"
)
_META = object_json("metadata")
_NATIVE = "json_extract(" + _META + ",'.native_state')"
_STATE = (
    "CASE "
    "WHEN status='active' AND " + PENDING + " THEN 'auth_required' "
    "WHEN status='active' AND " + _NATIVE + " IN ('succeeded','failed','cancelled') THEN 'working' "
    "WHEN json_type(" + _META + ",'.native_state') IS NULL THEN 'submitted' "
    "WHEN " + _NATIVE + "='pending' THEN 'submitted' "
    "WHEN " + _NATIVE + "='succeeded' THEN 'completed' "
    "WHEN " + _NATIVE + "='failed' THEN 'failed' "
    "WHEN " + _NATIVE + "='cancelled' THEN 'canceled' ELSE 'working' END"
)
# SQL validation covers the entire owned population, including rows outside a
# requested page. Canonical round-trip rejects malformed and normalized dates.
VALID = (
    f"a2a_state IN {PUBLIC_STATES} AND length(a2a_status_at)=24 "
    "AND substr(a2a_status_at,1,4) BETWEEN '0001' AND '9999' "
    f"AND strftime('{FORMAT}',a2a_status_at,'+0 seconds')=a2a_status_at"
)


async def install(db):
    """Base-schema upgrades preserve any earlier uncommitted caller work."""
    await db.execute("SAVEPOINT peer_status_install")
    try:
        await db.execute("ROLLBACK TO peer_status_install")
        await db.execute("RELEASE peer_status_install")
    except Exception:
        raise


async def install_base(db):
    """Base-schema upgrades preserve any earlier uncommitted caller work."""
    await db.execute("SAVEPOINT peer_status_install")
    try:
        install(db)
    except BaseException:
        await db.execute("ROLLBACK TO peer_status_install")
        await db.execute("RELEASE peer_status_install")
        raise
    await db.execute("RELEASE peer_status_install")


async def install_trigger(db, suffix, event, ids):
    """Install a trigger for peer status tracking."""
    await db.execute(
        f"CREATE TRIGGER IF NOT EXISTS peer_status_{suffix} AFTER {event} ON approval_requests "
        "BEGIN "
        "  SELECT 1 FROM cc_sessions WHERE id IN (" + ids + ") AND source_tag='agent_api'; "
        "END"
    )


async def install_session_triggers(db):
    """Install all session-level triggers."""
    await install_trigger(db, "session", "INSERT", "NEW.id")
    await install_trigger(db, "session", "UPDATE OF status,context", "NEW.id, OLD.id")
    await install_trigger(db, "session", "DELETE", "OLD.id")


async def install_approval_triggers(db):
    """Install all approval-request triggers."""
    await install_trigger(db, "approval", "INSERT", "NEW.id")
    await install_trigger(db, "approval", "UPDATE OF status,context", "NEW.id, OLD.id")
    await install_trigger(db, "approval", "DELETE", "OLD.id")


async def uninstall_all(db):
    """Uninstall all peer status triggers."""
    await db.execute("DROP TRIGGER IF EXISTS peer_status_session_insert")
    await db.execute("DROP TRIGGER IF EXISTS peer_status_session_update")
    await db.execute("DROP TRIGGER IF EXISTS peer_status_session_delete")
    await db.execute("DROP TRIGGER IF EXISTS peer_status_approval_insert")
    await db.execute("DROP TRIGGER IF EXISTS peer_status_approval_update")
    await db.execute("DROP TRIGGER IF EXISTS peer_status_approval_delete")
