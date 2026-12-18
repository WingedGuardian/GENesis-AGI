"""Explicit, inert shared-MCP forwarder; ordinary registrations stay unchanged."""

from genesis.mcp.shared_http import require_qualified_stack


async def serve_stdio(settings, header_factory):
    """Serve one frontend after qualification, without initializing a service."""
    require_qualified_stack()
    from ._stdio import serve

    await serve(settings, header_factory)


async def serve_health_stdio(settings, header_factory, server):
    """Use the mixed health frontend only after a bounded compatibility check."""
    import logging

    try:
        require_qualified_stack()
        from ._local import prepare_health
        from ._stdio import serve

        prepared = await prepare_health(settings, header_factory, server)
    except Exception as error:
        logging.getLogger(__name__).warning("Shared health frontend preflight declined (%s)", type(error).__name__)
        return False
    await serve(settings, header_factory, local_health=prepared)
    return True
