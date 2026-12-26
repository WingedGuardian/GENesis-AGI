"""The heavy-workload flag expires two hours after it was set or last renewed (#6092)."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta

from genesis.runtime import GenesisRuntime
from genesis.runtime._core import HEAVY_WORKLOAD_EXPIRY


def _runtime_holding(label: str, *, age_s: float) -> GenesisRuntime:
    rt = GenesisRuntime()
    rt._heavy_workload = label
    rt._heavy_workload_since = datetime.now(UTC) - timedelta(seconds=age_s)
    return rt


def _far() -> datetime:
    return datetime.now(UTC) + timedelta(days=1)


def test_renewal_restarts_the_holders_expiry_clock():
    rt = _runtime_holding("dream_cycle", age_s=7000)

    rt.renew_heavy_workload("dream_cycle", until=_far())

    assert datetime.now(UTC) - rt._heavy_workload_since < timedelta(seconds=5)
    rt._heavy_workload_since -= timedelta(seconds=7000)
    assert rt.heavy_workload == "dream_cycle"


def test_renewal_never_carries_the_flag_past_until():
    rt = _runtime_holding("dream_cycle", age_s=60)
    until = datetime.now(UTC) + timedelta(hours=1)

    rt.renew_heavy_workload("dream_cycle", until=until)

    # The clock is set back so the flag ends at ``until``, not two hours from now.
    assert rt._heavy_workload_since == until - HEAVY_WORKLOAD_EXPIRY
    rt._heavy_workload_since -= timedelta(hours=1, seconds=1)
    assert rt.heavy_workload is None


def test_renewal_after_until_leaves_the_flag_to_expire():
    rt = _runtime_holding("dream_cycle", age_s=60)
    until = datetime.now(UTC) - timedelta(seconds=1)

    rt.renew_heavy_workload("dream_cycle", until=until)

    assert rt.heavy_workload is None


def test_renewal_leaves_another_jobs_flag_alone():
    rt = _runtime_holding("surplus_dispatch", age_s=600)
    since = rt._heavy_workload_since

    rt.renew_heavy_workload("dream_cycle", until=_far())

    assert rt._heavy_workload == "surplus_dispatch"
    assert rt._heavy_workload_since == since


def test_renewal_does_not_revive_an_expired_flag(caplog):
    rt = _runtime_holding("dream_cycle", age_s=7300)

    with caplog.at_level(logging.WARNING, logger="genesis.runtime"):
        rt.renew_heavy_workload("dream_cycle", until=_far())

    assert rt.heavy_workload is None
    assert rt._heavy_workload_since is None
    assert re.search(r"expired 730\ds after it was set or last renewed", caplog.text)


def test_renewal_with_no_flag_set_sets_nothing():
    rt = GenesisRuntime()

    rt.renew_heavy_workload("dream_cycle", until=_far())

    assert rt.heavy_workload is None
    assert rt._heavy_workload_since is None
