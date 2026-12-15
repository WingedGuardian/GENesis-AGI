"""Dashboard settings routes — read/write config domains via the MCP settings backend."""

from __future__ import annotations

import logging

from flask import jsonify, request

from genesis._config_overlay import ConfigWriteLockError
from genesis.dashboard._blueprint import _async_route, blueprint
from genesis.dashboard._gate_paths import on_gate_chain
from genesis.mcp.health.settings import (
    _DOMAIN_REGISTRY,
    _DOMAIN_VALIDATORS,
    _atomic_yaml_write,
    _deep_merge,
    _load_yaml,
    _load_yaml_local,
    _load_yaml_merged,
    _local_filename,
    _prepare_ego_settings_write,
    _settings_write_lock,
    gate_disable_error,
)

logger = logging.getLogger(__name__)


async def _notify_gate_disabled() -> None:
    """Owner Telegram notice for a confirmed approval-gate disable.

    Best-effort — a notification failure never fails the settings write
    (the provenance stamp + warning log remain the durable record). Owner-
    facing delivery is never egress-gated.
    """
    await _send_gate_notice(
        "Approval gate disabled",
        "manual_approval_required was set to FALSE via the "
        "dashboard (confirmed). Autonomous Claude Code sessions "
        "now dispatch WITHOUT per-run approval until it is set "
        "back to true (Settings → autonomous_cli_policy).",
    )


async def _notify_gate_disabled_latent(in_force_on: bool, where: str) -> None:
    """Owner Telegram notice for a confirmed disable written to a file the gate
    falls back to (*where*: the repo-sibling overlay, or the policy base under
    an overlay). It is never announced as turned off; it is worded by the gate's
    state in force (*in_force_on*), since the gate may already be off there.
    Best-effort, as above."""
    head = (
        f"manual_approval_required was set to FALSE in {where} via the "
        "dashboard config editor (confirmed). "
    )
    if in_force_on:
        body = (
            "The gate stays ON for now because an overlay takes precedence, "
            "but it turns OFF if that overlay is removed: autonomous Claude "
            "Code sessions would then dispatch WITHOUT per-run approval."
        )
    else:
        body = (
            f"The gate is already OFF in force; {where} now also disables it, "
            "so it stays OFF even if the overriding overlay is removed."
        )
    await _send_gate_notice(f"Approval gate set OFF in {where}", head + body)


async def _send_gate_notice(topic: str, context: str) -> None:
    try:
        from genesis.outreach.types import OutreachCategory, OutreachRequest
        from genesis.runtime import GenesisRuntime

        rt = GenesisRuntime.instance()
        pipeline = getattr(rt, "outreach_pipeline", None)
        if not rt.is_bootstrapped or pipeline is None:
            logger.warning(
                "Approval gate notice %r: outreach pipeline unavailable — "
                "no Telegram notice sent",
                topic,
            )
            return
        result = await pipeline.submit(
            OutreachRequest(
                category=OutreachCategory.ALERT,
                topic=topic,
                context=context,
                salience_score=1.0,
                signal_type="approval_gate_disabled",
                channel="telegram",
                verbatim=True,
            ),
        )
        status = getattr(result, "status", None)
        delivered = getattr(status, "value", status)
        # Real OutreachStatus values: delivered/engaged are success; pending/
        # drafted are in-flight (not failures); rejected/failed/unknown warn.
        if str(delivered).lower() in ("rejected", "failed") or delivered is None:
            logger.warning(
                "Gate-disable Telegram notice not delivered (status=%s)",
                delivered,
            )
    except Exception:
        logger.warning("Gate-disable Telegram notice failed", exc_info=True)


#: Domains whose PUT persists only the keys the user changed. The editor submits
#: the WHOLE current config, so a plain merge copies every shipped default into
#: the overlay. For graphstore that pins `mode`: an unrelated save would make
#: the shipped falkordb default an explicit choice, and an explicit choice is
#: loud where the shipped default stays quiet (graphstore_config.selection).
_CHANGED_KEYS_ONLY = frozenset({"graphstore"})

_MISSING = object()


def _changed_keys(config_filename: str, submitted: dict, shown: dict | None = None) -> dict:
    """The submitted keys the user changed, type included (a submitted 1 is never
    taken for True and so never skips validation).

    ``shown`` is what the editor displayed (``__shown`` in the PUT). Compared
    against it, a key differs exactly when the user edited it, whatever the
    shipped default says, so a value equal to the shipped one is still written
    when the user chose it. A client that sends no snapshot is compared against
    the current merged config; to write a value equal to it, such a client sends
    ``__shown`` naming what it replaces (``{}`` writes every submitted key). A
    key the overlay already holds needs no special case: the write merges into
    the existing overlay, so a dropped unchanged key keeps its value."""
    current = shown if isinstance(shown, dict) else _load_yaml_merged(config_filename)

    def unchanged(k, v):
        cur = current.get(k, _MISSING)
        return cur is not _MISSING and type(cur) is type(v) and cur == v

    return {k: v for k, v in submitted.items() if not unchanged(k, v)}


def _strip_hidden(domain, data: dict) -> dict:
    """Remove hidden_fields from a config dict before serving to UI."""
    for field in domain.hidden_fields:
        data.pop(field, None)
        # Also strip inside wrapper keys (e.g., {inbox_monitor: {timezone: ...}})
        wrapper = data.get(domain.name)
        if isinstance(wrapper, dict):
            wrapper.pop(field, None)
    return data


@blueprint.route("/api/genesis/settings", methods=["GET"])
@_async_route
async def settings_index():
    """List all settings domains with metadata."""
    domains = []
    for domain in _DOMAIN_REGISTRY.values():
        domains.append({
            "name": domain.name,
            "description": domain.description,
            "readonly": domain.readonly,
            "readonly_reason": domain.readonly_reason,
            "needs_restart": domain.needs_restart,
            "dedicated_tool": domain.dedicated_tool,
            "has_form": domain.name in _FORM_DOMAINS,
        })
    return jsonify(domains)


@blueprint.route("/api/genesis/settings/<domain_name>", methods=["GET"])
@_async_route
async def settings_get(domain_name: str):
    """Read a settings domain's current values."""
    domain = _DOMAIN_REGISTRY.get(domain_name)
    if not domain:
        return jsonify({"error": f"Unknown domain: {domain_name}"}), 404
    data = _load_yaml_merged(domain.config_filename)
    if domain_name == "reflection_models":
        # Expose an effort control only for depths whose model supports effort
        # (Haiku shows model only; switching a depth to Sonnet/Opus/Fable surfaces
        # effort). Pure view transform — the stored config is untouched.
        from genesis.cc.reflection_bridge.reflection_models_config import editor_view

        data = editor_view(data)
    _strip_hidden(domain, data)
    return jsonify({"domain": domain_name, "config": data, "readonly": domain.readonly})


def _replaces_a_gate_file(local_file: str) -> bool:
    """Writing *local_file* (which replaces the entry in the user config dir)
    would change a file the approval gate loads. Only the gate's own domain is
    judged by setting name; every other domain's overlay is checked by path."""
    from genesis.mcp.health import settings as mcp_settings

    user_dir = mcp_settings._USER_CONFIG_DIR
    try:
        entry = user_dir.resolve() / local_file
    except (OSError, RuntimeError):
        return True  # unresolvable: refuse rather than guess
    return on_gate_chain(entry)


@blueprint.route("/api/genesis/settings/<domain_name>", methods=["PUT"])
@_async_route
async def settings_update(domain_name: str):
    """Update a settings domain. Validates before writing."""
    domain = _DOMAIN_REGISTRY.get(domain_name)
    if not domain:
        return jsonify({"error": f"Unknown domain: {domain_name}"}), 404
    if domain.readonly:
        return jsonify({"error": f"Domain '{domain_name}' is read-only"}), 403

    changes = request.get_json(silent=True)
    if not changes or not isinstance(changes, dict):
        return jsonify({"error": "Request body must be a JSON object"}), 400

    try:
        async with _settings_write_lock():
            # Out-of-band confirmation flag — never merged into the config itself.
            # Strict identity check: bool("false") is True — a client serializing
            # booleans as strings must NEVER accidentally satisfy the confirmation.
            confirm_gate = changes.pop("confirm_disable_approval_gate", None) is True
            # What the editor showed (see fetchSettingsData): out-of-band like the flag
            # above, never written.
            shown = changes.pop("__shown", None)

            if domain_name in _CHANGED_KEYS_ONLY:
                changes = _changed_keys(domain.config_filename, changes, shown)
            elif domain_name == "ego" and isinstance(shown, dict):
                from genesis.ego.config import CONTINUOUS_SETTING_KEYS

                edited = _changed_keys(domain.config_filename, changes, shown)
                changes = {
                    key: value for key, value in changes.items()
                    if key not in CONTINUOUS_SETTING_KEYS or key in edited
                }

            ego_base = ego_overlay = None
            if domain_name == "ego":
                ego_base, ego_overlay, errors = _prepare_ego_settings_write(changes)
            else:
                validator = _DOMAIN_VALIDATORS.get(domain_name)
                errors = validator(changes) if validator else []
            if errors:
                return jsonify({"error": "Validation failed", "details": errors}), 422

            # Protected key: disabling the mandatory approval gate requires explicit
            # confirmation (2026-08-18: a single unconfirmed PUT used to flip it
            # silently), and a confirmed disable is announced via Telegram below.
            gate_err = gate_disable_error(domain_name, changes, confirmed=confirm_gate)
            if gate_err:
                return jsonify({
                    "error": "confirmation required",
                    "details": gate_err,
                }), 409

            # Capture the gate's EFFECTIVE value BEFORE the write, so the disable notice
            # fires only on an actual true→false transition. The dashboard PUTs the whole
            # config, so editing any autonomous-cli setting while the gate is already off
            # would otherwise re-fire the alert on every save (spurious with a 0-window).
            gate_was_off = (
                domain_name == "autonomous_cli_policy"
                and _load_yaml_merged(domain.config_filename).get(
                    "manual_approval_required", True,
                ) is False
            )

            # Write changes to the local overlay (not the base file)
            new_local = ego_overlay if ego_overlay is not None else _deep_merge(
                _load_yaml_local(domain.config_filename), changes,
            )
            local_file = _local_filename(domain.config_filename)
            if domain_name != "autonomous_cli_policy" and _replaces_a_gate_file(local_file):
                return jsonify({
                    "error": "this setting's overlay file is the approval gate's policy file "
                    "(or on the path the gate loads it through); fix the link first",
                }), 403
            _atomic_yaml_write(
                local_file, new_local, provenance="user via dashboard PUT",
            )
            # Return the full merged view
            base = ego_base if ego_base is not None else _load_yaml(domain.config_filename)
            merged = _deep_merge(base, new_local)
        logger.info("Settings domain '%s' updated via dashboard (local overlay)", domain_name)
        if (
            domain_name == "autonomous_cli_policy"
            and changes.get("manual_approval_required") is False
            and not gate_was_off  # only on a genuine true→false transition
        ):
            await _notify_gate_disabled()
        elif (
            domain_name == "autonomous_cli_policy"
            and changes.get("manual_approval_required") is True
        ):
            from genesis.mcp.health.settings import resolve_gate_disable_alert

            await resolve_gate_disable_alert("user via dashboard PUT")
        _strip_hidden(domain, merged)
        return jsonify({
            "domain": domain_name,
            "config": merged,
            "needs_restart": domain.needs_restart,
        })
    except ConfigWriteLockError:
        logger.warning("Could not lock local configuration for %s", domain_name, exc_info=True)
        return jsonify({"error": "Could not lock the local configuration directory"}), 503
    except Exception:
        logger.error("Failed to update settings domain '%s'", domain_name, exc_info=True)
        return jsonify({"error": "Failed to write settings"}), 500


# Domains that get dedicated form UI on the dashboard
_FORM_DOMAINS = frozenset({
    "tts", "ego", "inbox_monitor", "outreach", "autonomous_cli_policy",
    "surplus", "resilience", "confidence_gates", "updates", "channels",
    "reflection_models", "contribution",
})
