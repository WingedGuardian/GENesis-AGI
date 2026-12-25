"""Explicit, inert shared-MCP forwarder; ordinary registrations stay unchanged."""

from genesis.mcp.shared_http import require_qualified_stack


async def serve_stdio(settings, header_factory):
    """Serve one frontend after qualification, without initializing a service."""
    require_qualified_stack()
    from ._stdio import serve

    await serve(settings, header_factory)


def select_health_frontend(root, stdio):
    """Return a qualified runner before constructing any local lifespan."""
    import logging
    import os
    from functools import partial

    from genesis.caller_context import caller_context_from_env
    from genesis.mcp.shared_settings import load_health_read_settings

    if caller_context_from_env().profile:
        return None
    settings = load_health_read_settings(root, dict(os.environ), stdio)
    if settings is None:
        return None

    import anyio

    from genesis.caller_credentials import forwarder_headers
    from genesis.mcp.shared_runner import require_source_checkout

    from ._diagnostics import SafeDiagnostics

    require_qualified_stack()
    require_source_checkout(root)

    def headers():
        return forwarder_headers(caller_context_from_env())

    headers()  # Refusal still leaves ordinary startup/input untouched.

    def run(server, database, status):
        handlers = logging.getLogger().handlers[:]
        diagnostics = SafeDiagnostics()
        for handler in handlers:
            handler.addFilter(diagnostics)
        try:
            return anyio.run(partial(serve_health_stdio, settings, headers, server, database, status))
        finally:
            for handler in handlers:
                handler.removeFilter(diagnostics)

    return run


async def serve_health_stdio(settings, header_factory, server, database, status):
    """Use the mixed health frontend only after a bounded compatibility check."""
    import logging

    try:
        require_qualified_stack()
        from ._local import prepare_health
        from ._stdio import serve

        prepared = await prepare_health(settings, header_factory, server, database, status)
    except Exception as error:
        logging.getLogger(__name__).warning("Shared health frontend preflight declined (%s)", type(error).__name__)
        return False
    await serve(settings, header_factory, local_health=prepared)
    return True
