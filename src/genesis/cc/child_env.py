"""Environment pins every Genesis-dispatched Claude Code child carries.

A dispatched session (CCInvoker, the headless judge, the experimentation
router) builds its env from ``os.environ`` of whatever started the server.
Anything in that env that changes how Claude Code behaves reaches the child
unless it is pinned here.

``CLAUDE_CODE_ENABLE_FUNCTION_HOOKS`` is pinned to ``0``. Claude Code resolves
the flag as the env var if set, otherwise a server-side feature flag that is
off today (read in the 2.1.280 bundle). Removing the var would leave dispatched
sessions to that server default, so a rollout would turn plugin JS modules on
in every background session with such a plugin enabled. ``0`` was measured to
keep modules off. Interactive slots opt in separately through the cc-slot
lever (``scripts/cc-slot.sh``).

One turn per headless run (#5948). Claude Code can run more turns after a
headless session's first answer, one per finished background task, monitor
event or wakeup, and Genesis records one answer per run. In the
``headless_background`` lever's ``prevent`` mode (the default,
``genesis.cc.headless_background_config``) a launch carries
``SINGLE_TURN_ENV`` and denies ``headless_deny()``, so no later turn can be
queued. MEASURED on Claude Code 2.1.299: the background switch removes the
``run_in_background`` parameter and makes a command past its limit stop instead
of moving to the background; the workflow switch removes ``Workflow``; a deny
entry removes its tool under ``--dangerously-skip-permissions``, in the settings
layer and as one comma-joined ``--disallowedTools`` value, and a name a Claude
Code version does not know is ignored. Every launcher that calls
``pin_dispatched_env`` gets the env; the invoker repeats it in its settings
layer, and the command sites pass ``headless_deny()`` themselves.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping

from genesis.cc.headless_background_config import effective_mode

FUNCTION_HOOKS_ENV = "CLAUDE_CODE_ENABLE_FUNCTION_HOOKS"

#: Fork subagents are denied in every session Genesis launches
#: (``genesis.cc.invoker.FORK_DENY``), in both modes of the lever.
FORK_DENY_ENTRY = "Agent(fork)"

#: Tools that schedule work into a later turn. The Ego window denies them in
#: both modes (``cc/window_session.py``); every other launch in ``prevent``.
NO_FUTURE_TURNS: tuple[str, ...] = (
    "ScheduleWakeup",
    "CronCreate",
    "CronDelete",
    "RemoteTrigger",
    "Monitor",
    "PushNotification",
)

#: What a ``prevent`` launch carries. With background tasks off a shell command
#: past its limit is stopped, so the per-call maximum is raised to 2 hours; the
#: default stays Claude Code's 2 minutes, so a command that never exits still
#: fails fast unless the session asked for longer.
SINGLE_TURN_ENV: dict[str, str] = {
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
    "CLAUDE_CODE_DISABLE_WORKFLOWS": "1",
    "BASH_MAX_TIMEOUT_MS": "7200000",
}

#: The two update launches (``dashboard/routes/updates.py``) run ``update.sh`` as
#: one shell command with no limit named, and an update takes 11 to 23 minutes
#: on a live install, so they get a 2-hour default and maximum in both modes:
#: without it the command is stopped at 2 minutes (background tasks off) or
#: moved at 2 and stopped about 10 minutes later (on). MEASURED, 2.1.299.
UPDATE_SHELL_ENV: dict[str, str] = {
    "BASH_DEFAULT_TIMEOUT_MS": "7200000",
    "BASH_MAX_TIMEOUT_MS": "7200000",
}


def single_turn_env() -> dict[str, str]:
    """The assignments a launch carries: ``SINGLE_TURN_ENV`` in ``prevent``,
    nothing in ``allow``. Reads the lever on every call."""
    return dict(SINGLE_TURN_ENV) if effective_mode() == "prevent" else {}


def headless_deny() -> tuple[str, ...]:
    """The tools a launch denies: the fork entry and ``NO_FUTURE_TURNS`` in
    ``prevent``, the fork entry alone in ``allow``. Reads the lever on every call."""
    return deny_for(single_turn_env())


def carries_single_turn(pins: Mapping[str, str] | None) -> bool:
    """True when ``pins`` hold every assignment of ``SINGLE_TURN_ENV``."""
    return pins is not None and all(pins.get(k) == v for k, v in SINGLE_TURN_ENV.items())


def deny_for(pins: Mapping[str, str] | None) -> tuple[str, ...]:
    """The deny list that matches env ``pins`` a launch already computed, so one
    read of the lever decides both its env and its deny (the settings file the
    allowlist check verifies is then the one launched)."""
    if carries_single_turn(pins):
        return (FORK_DENY_ENTRY, *NO_FUTURE_TURNS)
    return (FORK_DENY_ENTRY,)


def without_single_turn(mapping: Mapping[str, str]) -> dict[str, str]:
    """A copy of ``mapping`` without the names in ``SINGLE_TURN_ENV``.

    For the Ego window session only: it reads every turn by design
    (``cc/window_stream.py``), so a later turn there is not lost. Nothing in
    production starts an Ego window yet; the PR that first does owes a live
    check that a window cycle completes with none of these names in its
    process environment (#6140).
    """
    return {k: v for k, v in mapping.items() if k not in SINGLE_TURN_ENV}


def pin_dispatched_env(env: MutableMapping[str, str]) -> MutableMapping[str, str]:
    """Apply the dispatched-session pins to ``env`` in place and return it.

    Function hooks off, and ``single_turn_env()``'s assignments. Also drops the
    client label (``caller_context.drop_client_label``): a dispatched child is
    never the labelled client, so its calls must not be recorded as that
    client's.
    """
    from genesis.caller_context import drop_client_label

    env[FUNCTION_HOOKS_ENV] = "0"
    env.update(single_turn_env())
    drop_client_label(env)
    return env
