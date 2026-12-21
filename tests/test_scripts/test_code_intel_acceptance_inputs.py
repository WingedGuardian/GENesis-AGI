"""Acceptance reobserves metadata under the original lease without native work."""

import json
import os
import runpy
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.test_scripts.test_code_intel_gitnexus_metadata import selection as selection
from tests.test_scripts.test_code_intel_owner_admission import runtime_case
from tests.test_scripts.test_code_intel_source import isolated_modules as isolated_modules
from tests.test_scripts.test_index_marker_control import base_queue as base_queue
from tests.test_scripts.test_index_marker_control import queue as queue


@pytest.mark.parametrize('change', ['policy', 'config', 'sentinel', 'source'])
def test_cbm_observer_refreshes_inputs_inside_one_existing_lease(queue, tmp_path, monkeypatch, change):
    namespace, snapshot, modules, claimed, settings, selected, streams = runtime_case(queue, tmp_path, monkeypatch)
    leases = []
    @contextmanager
    def lease(*, shared):
        assert shared and not leases
        leases.append(True)
        try:
            yield
        finally:
            leases.pop()
    def forbidden(*args, **kwargs):
        raise AssertionError('metadata observation cannot enter queue or launch a provider')
    monkeypatch.setattr(modules['managed'], 'lifecycle_lock', lease)
    def show(unit, *properties, **kwargs):
        assert unit == modules['managed'].BACKEND and properties == ('UnitFileState',)
        return {'UnitFileState': 'enabled'}
    monkeypatch.setattr(modules['managed'], 'show', show)
    monkeypatch.setattr(modules['queue'], '_connect', forbidden)
    monkeypatch.setattr(modules['queue'], 'reserve_launch', forbidden)
    current = dict(selected)
    with namespace['prepared_inputs'](snapshot, modules, claimed['repo_path'], 'cbm', 'fast',
            str(settings), selected, unit=modules['native'].expected_unit(claimed['context']),
            with_observer=True, observe_policy=lambda runner, slice_name: current) as inputs:
        observe = inputs['observe']
        before = observe()
        assert leases == [True] and all(stream.closed for stream in streams)
        if change == 'policy':
            current['cpu_quota'] = '100%'
            after = observe()
            assert after['policy_sha256'] != before['policy_sha256']
            assert after['source'] != before['source']
        elif change == 'config':
            settings.write_text(settings.read_text() + '\n')
            assert observe()['source'] != before['source']
        elif change == 'sentinel':
            Path(json.loads(settings.read_text())['sentinel']).touch()
            with pytest.raises((ValueError, RuntimeError)):
                observe()
        else:
            (snapshot.root / 'scripts/lib/code_intel_owner_admission.py').write_text('# changed\n')
            with pytest.raises(ValueError, match='source changed'):
                observe()
        assert leases == [True]
    assert not leases
    with pytest.raises(RuntimeError, match='lease is closed'):
        observe()


def test_gn_observer_notices_changed_binary_without_executing_it(selection, monkeypatch):
    snapshot, modules, environment, cwd, activity, _, node = selection
    namespace = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'scripts/lib/code_intel_owner_admission.py'))
    selected = namespace['policy'](modules, 'gitnexus', 'full', {}, 'app.slice')
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(modules['unit'], 'systemctl_env', lambda: dict(environment))
    monkeypatch.setattr(modules['unit'], 'runner_configuration', lambda: (dict(environment), 'app.slice'))
    unit = modules['native'].expected_unit(dict(hash=modules['queue'].marker_hash(str(snapshot.root)),
                                               provider='gitnexus', claim_id='b' * 32))
    with namespace['prepared_inputs'](snapshot, modules, str(snapshot.root), 'gitnexus', 'full',
            '/unused', selected, unit=unit, recovery=True, with_observer=True,
            observe_policy=lambda runner, slice_name: selected) as inputs:
        before = inputs['observe']()
        node.write_text(node.read_text() + '# new bytes\n')
        assert inputs['observe']()['source']['provider_digest'] != before['source']['provider_digest']
    assert not activity.exists()


CALLER_ONLY = dict(TERM='caller-terminal', PWD='/', SHLVL='9', TMPDIR='/caller/tmp',
                   PATH='/caller/bin:/usr/bin:/bin', CODE_INTEL_INDEX_PERSISTENCE='false')


def test_cbm_identity_ignores_the_caller_and_follows_the_runner_unit(queue, tmp_path, monkeypatch):
    """#5497: grant, claim and accept run in different processes and must agree."""
    namespace, snapshot, modules, claimed, settings, selected, _ = runtime_case(queue, tmp_path, monkeypatch)
    runner = dict(PATH='/usr/bin:/bin', HOME=str(tmp_path), XDG_RUNTIME_DIR='/run/user/synthetic')
    monkeypatch.setattr(modules['unit'], 'systemctl_env', lambda: dict(os.environ))
    monkeypatch.setattr(modules['unit'], 'runner_environment', lambda: dict(runner))
    unit = modules['native'].expected_unit(claimed['context'])

    def observe():
        with namespace['prepared_inputs'](snapshot, modules, claimed['repo_path'], 'cbm', 'fast',
                                          str(settings), selected, unit=unit) as value:
            return value

    first = observe()
    for key, value in CALLER_ONLY.items():
        monkeypatch.setenv(key, value)
    second = observe()
    assert second['source'] == first['source']
    assert second['provider_options'] == first['provider_options']
    frozen = second['environment_recipe']['frozen']
    assert not {'TERM', 'PWD', 'SHLVL', 'TMPDIR'} & set(frozen)
    assert frozen['PATH'] == '/usr/bin:/bin' and frozen['HOME'] == str(tmp_path)
    assert frozen['GENESIS_HOME'] == str(tmp_path / '.genesis')
    assert frozen['CODE_INTEL_CHILD_SCOPE_UNIT'] == unit
    runner['PATH'] = '/runner/bin:/usr/bin:/bin'
    assert observe()['source'] != first['source']


def test_cbm_inputs_use_the_runner_read_their_policy_came_from(queue, tmp_path, monkeypatch):
    """CodeRabbit on #5538: policy and native inputs never mix two runner reads."""
    namespace, snapshot, modules, claimed, settings, selected, _ = runtime_case(queue, tmp_path, monkeypatch)
    runner = dict(PATH='/usr/bin:/bin', HOME=str(tmp_path), XDG_RUNTIME_DIR='/run/user/synthetic',
                  CODE_INTEL_INDEX_PERSISTENCE='false')

    def changed_since():
        raise AssertionError('a second runner read after the policy was computed')

    monkeypatch.setattr(modules['unit'], 'runner_environment', changed_since)
    monkeypatch.setattr(modules['unit'], 'runner_configuration', changed_since)
    unit = modules['native'].expected_unit(claimed['context'])
    with namespace['prepared_inputs'](snapshot, modules, claimed['repo_path'], 'cbm', 'fast',
                                      str(settings), selected, unit=unit, runner=runner) as value:
        assert value['provider_options']['persistence'] == 'false'
        assert value['environment_recipe']['frozen']['PATH'] == '/usr/bin:/bin'
    with pytest.raises(ValueError, match='observer'), namespace['prepared_inputs'](
            snapshot, modules, claimed['repo_path'], 'cbm', 'fast', str(settings), selected, unit=unit,
            runner=runner, with_observer=True, observe_policy=lambda runner, slice_name: selected):
        pass


def test_cbm_observer_derives_policy_from_the_same_runner_read(queue, tmp_path, monkeypatch):
    namespace, snapshot, modules, claimed, settings, selected, _ = runtime_case(queue, tmp_path, monkeypatch)
    monkeypatch.setattr(modules['managed'], 'show', lambda *a, **k: {'UnitFileState': 'enabled'})
    reads = []

    def runner_configuration():
        reads.append(dict(PATH='/usr/bin:/bin', HOME=str(tmp_path), XDG_RUNTIME_DIR='/run/user/synthetic',
                          CODE_INTEL_INDEX_PERSISTENCE=('true', 'false')[len(reads) % 2]))
        return reads[-1], f'slice-{len(reads)}.slice'

    seen = []

    def observe_policy(runner, slice_name):
        seen.append((runner, slice_name))
        return selected

    monkeypatch.setattr(modules['unit'], 'runner_configuration', runner_configuration)
    with namespace['prepared_inputs'](snapshot, modules, claimed['repo_path'], 'cbm', 'fast',
            str(settings), selected, unit=modules['native'].expected_unit(claimed['context']),
            with_observer=True, observe_policy=observe_policy) as inputs:
        second = inputs['observe']()
    assert len(reads) == 2 and [id(r) for r, _ in seen] == [id(r) for r in reads]
    assert [slice_name for _, slice_name in seen] == ['slice-1.slice', 'slice-2.slice']
    assert second['provider_options']['persistence'] == reads[1]['CODE_INTEL_INDEX_PERSISTENCE']


def test_gn_identity_ignores_the_caller_and_follows_the_runner_unit(selection, monkeypatch, tmp_path):
    snapshot, modules, environment, cwd, activity, _, _ = selection
    namespace = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'scripts/lib/code_intel_owner_admission.py'))
    selected = namespace['policy'](modules, 'gitnexus', 'full', {}, 'app.slice')
    monkeypatch.chdir(cwd)
    runner = {key: value for key, value in environment.items() if key != 'INVOCATION_ID'}
    monkeypatch.setattr(modules['unit'], 'systemctl_env', lambda: dict(os.environ, **environment))
    monkeypatch.setattr(modules['unit'], 'runner_environment', lambda: dict(runner))
    unit = modules['native'].expected_unit(dict(hash=modules['queue'].marker_hash(str(snapshot.root)),
                                               provider='gitnexus', claim_id='b' * 32))

    def observe():
        with namespace['prepared_inputs'](snapshot, modules, str(snapshot.root), 'gitnexus', 'full',
                                          '/unused', selected, unit=unit, recovery=True) as value:
            return value

    first = observe()
    for key, value in CALLER_ONLY.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(tmp_path)  # a different working directory, not only a different PWD value
    second = observe()
    assert second['source'] == first['source'] and second['provider_options']['cwd'] == '/'
    assert not {'TERM', 'PWD', 'SHLVL', 'TMPDIR'} & set(second['environment_recipe']['frozen'])
    runner['GENESIS_HOME'] = str(tmp_path / 'other-state')
    assert observe()['source'] != first['source']
    assert not activity.exists()
