"""Real sealed owner/reporter/native child/SQL; synthetic manager and kernel facts.

No installed provider, systemd operation or indexing is reachable by this fixture.
"""
import json
import os
import subprocess
import sys
import time
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import pytest

from tests.test_scripts.test_code_intel_gitnexus_metadata import selection as selection
from tests.test_scripts.test_code_intel_runtime_capsule import runtime
from tests.test_scripts.test_code_intel_source import isolated_modules as isolated_modules
from tests.test_scripts.test_index_marker_execution import _facts
from tests.test_scripts.test_index_marker_safety_legacy import _held


def sealed_gn_case(selection, payload_rc, selected, *, late_origin=False, dispatch="direct"):
    automatic = dispatch != "direct"
    resource_cycle = dispatch == "resource"
    original, modules, environment, cwd, marker, _, node = selection
    root = original.root
    source = sys.modules['_source_fixture']
    node.write_text('''#!/usr/bin/python3
import os,pathlib,sqlite3,sys
with sqlite3.connect('file:'+os.environ['GITNEXUS_FIXTURE_DB']+'?mode=ro',uri=True) as db:
 row=db.execute("SELECT scope_registration,native_intent FROM executions WHERE provider='gitnexus' ORDER BY execution_seq DESC LIMIT 1").fetchone()
 assert row and row[0], 'preparation before durable registration'
 if sys.argv[1:]==['--version']:
  assert row[1] is None
  print('v22.23.2')
 else:
  assert row[1], 'native child before intent'
  expected=[os.environ['GITNEXUS_BIN'],'analyze']
  if os.environ['GITNEXUS_FIXTURE_SELECTED']=='1': expected+=['--force','--no-parse-cache']
  assert sys.argv[1:]==expected
  assert pathlib.Path.cwd()==pathlib.Path(os.environ['GITNEXUS_FIXTURE_REPO'])
  assert pathlib.Path('/proc/self/oom_score_adj').read_text().strip()=='1000'
  pathlib.Path(os.environ['GITNEXUS_FIXTURE_MARKER']).write_text('native entered')
  with open(os.environ['GITNEXUS_FIXTURE_CALLS'],'a') as calls: calls.write('call\\n')
  sys.exit(int(os.environ['GITNEXUS_FIXTURE_RC']))
''')
    value = runtime(original, modules)
    facts = _facts(dict(context=value['context'], mode='fast'))
    proof = root/'scripts/lib/code_intel_execution.py'
    proof.write_text(proof.read_text()+'\n_FIXTURE_FACTS='+repr(facts)+'''
class ScopeProbe:
 def __init__(self,unit,cap,*,route): self.unit,self.route,self.proc=unit,route,Path('/proc')
 def capture(self,*,pid=None):
  import copy
  pid=os.getpid() if pid is None else pid
  facts=copy.deepcopy(_FIXTURE_FACTS)
  state=_process_state(Path('/proc')/str(pid),pid)
  facts['reporter']=dict(pid=pid,start_ticks=state[1],boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip())
  facts['leaf']['path']=facts['root']['path']+'/'+self.route[1]+'/'+self.unit+'.scope'
  facts['membership']='0::/'+self.route[1]+'/'+self.unit+'.scope\\n'
  if os.environ.get('GITNEXUS_FIXTURE_OWNED_OOM')=='1' and Path(os.environ['GITNEXUS_FIXTURE_MARKER']).exists():
   facts['events']['oom_kill']=facts['local_events']['oom_kill']=1
   for ancestor in facts['ancestors']: ancestor['events']['oom_kill']=1
  return facts
 def finality(self,facts):
  return dict(threads=[os.getpid()],processes=[os.getpid()],pids_current=1)
''')
    scope = root/'scripts/lib/code_intel_scope.py'
    scope.write_text(scope.read_text()+'''
class ScopeManager:
 def __init__(self,*args,deadline,require_runtime_limit=False):
  self.deadline,self.require_runtime_limit=deadline,require_runtime_limit
 def require_no_batch(self,physical_reader):
  assert callable(physical_reader) # No prior scope in this synthetic namespace.
 def require_slice_capacity(self,name,observe):
  assert name=='genesis-workload.slice'
  observe('/genesis-workload.slice')
 def _object(self,*args): return '/org/freedesktop/systemd1/unit/owned'
 def registration(self,unit,facts,**kwargs):
  return dict(unit=unit,facts=facts,invocation_id='1'*32,stop_usec=90000000)
def cleanup_observation(registration,digest,proof,*,owned_wait):
 assert owned_wait is True
 facts=registration['facts']
 return dict(state='removed',registration_sha256=digest,root=facts['root'],mounts_sha256=facts['mounts_sha256'],
             boot_id=facts['reporter']['boot_id'],absent=True,observed_ns=time.monotonic_ns())
''')
    admission = root/'scripts/lib/code_intel_cbm_admission.py'
    admission.write_text(admission.read_text()+'''
def assess(cap,reserve,unit,*,provider,cache_reserve):
 assert cap==8589934592 and reserve==cache_reserve==2147483648 and provider=='gitnexus'
def assess_headroom(group,root,version,cap,reserve,*,cache_reserve):
 assert version==2 and cap==8589934592 and reserve==cache_reserve==2147483648
''')
    unit = root/'scripts/lib/codebase_managed_unit.py'
    unit.write_text(unit.read_text()+'''
def resolve_control_group(control):
 assert control=='/genesis-workload.slice'
 return Path('/synthetic/genesis-workload.slice'),Path('/synthetic'),2
def runner_environment():
 # Fixture runner unit: a fixed file when the case pins one, else this process plays the timer.
 pinned = Path(__file__).resolve().parents[3]/'runner-environment.json'
 return json.loads(pinned.read_text()) if pinned.exists() else dict(os.environ)
def runner_configuration():
 return runner_environment(),'app.slice'
''')
    owner = root/'scripts/lib/code_intel_owner.py'
    owner.write_text(owner.read_text()+'''
def scope_command(snapshot,modules,ack_fd):
 return ['/bin/bash','--noprofile','--norc','-p','-c','export INVOCATION_ID='+'1'*32+'; exec "$@"','--',
         *snapshot.resume_command('reporter',str(ack_fd))]
def _fixture_no_manager_action(self,*args):
 if os.environ.get('GITNEXUS_FIXTURE_OWNED_OOM')=='1':
  assert args[0]=='stop' and args[1]==self.reserved['unit'] and args[2]>0
  return
 raise ValueError('fixture never performs real manager control')
PhysicalOwner._systemctl=_fixture_no_manager_action
_fixture_original_run=PhysicalOwner.run
def _fixture_owner_run(self,snapshot):
 assert self.manager.require_runtime_limit is True
 return _fixture_original_run(self,snapshot)
PhysicalOwner.run=_fixture_owner_run
''')
    if late_origin:
        assert selected
        facade = root/'scripts/lib/index_marker.py'
        facade.write_text(facade.read_text()+'''
_registered_before_origin_fault = register_scope
def register_scope(context, data):
 state = _registered_before_origin_fault(context, data)
 if state == 'registered':
  with closing(_connect()) as db, _transaction(db):
   row = _native.execution(db, context, _legs)
   assert row['nonce_origin'] == 'selected-recovery'
   changed = db.execute("UPDATE executions SET nonce_origin='generated' WHERE execution_seq=? AND hash=? AND provider=? AND claim_id=?",
      (context['execution_seq'],context['hash'],context['provider'],context['claim_id'])).rowcount
   assert changed == 1
 return state
''')
    subprocess.run(['git','-C',str(root),'-c','core.hooksPath=/dev/null','-c','user.name=Fixture',
        '-c','user.email=fixture@example.invalid','commit','-am','harmless GN owner fixture'],check=True,capture_output=True)
    snapshot = source.capture(root,'runner',original.buffers[source.SELF])
    queue = modules['queue']
    if automatic:
        assert queue.strict_cutover()["state"] == "converted"
    else:
        queue._prepare()
        with closing(queue._connect()) as db, queue._transaction(db):
            queue._recovery.upgrade(db,queue._legs,queue._native)
    queue.write_marker(str(root),'both','fast')
    if not selected and not automatic:
        claimed = queue.claim_native(queue.marker_hash(str(root)),provider='gitnexus')
        context = json.dumps(claimed['context'],ensure_ascii=True,separators=(',',':'))
    lock = Path(environment['GENESIS_HOME'])/'locks/code-intel-runner.lock'
    lock.parent.mkdir(parents=True, exist_ok=True)
    prefix = ['/bin/bash','--noprofile','--norc','-p','-c',
        'exec 8>"$1"; /usr/bin/flock -n 8 || exit 75; shift; exec "$@"','--',str(lock)]
    env = dict(os.environ,**environment)
    env["GENESIS_GITNEXUS_INDEXING"] = "1"
    env.update(CODE_INTEL_WORKLOAD_SLICE='1',CODE_INTEL_INDEX_DISABLE='0',CODE_INTEL_GITNEXUS_MEMORY_MAX='8G',
        CODE_INTEL_FAKE_LOADAVG='0',CODE_INTEL_FAKE_IOWAIT='0',CODE_INTEL_WATCHDOG_INTERVAL='.02',
        CODE_INTEL_WATCHDOG_WARMUP_INTERVAL='.02',GITNEXUS_FIXTURE_DB=str(queue.database_path()),
        GITNEXUS_FIXTURE_MARKER=str(marker),GITNEXUS_FIXTURE_REPO=str(root),GITNEXUS_FIXTURE_RC=str(payload_rc),
        GITNEXUS_FIXTURE_SELECTED='1' if selected else '0',GITNEXUS_FIXTURE_CALLS=str(marker)+'.calls',
        GITNEXUS_FIXTURE_OWNED_OOM='1' if resource_cycle else '0',
        CODE_INTEL_RUNNER_IDLE_LOAD='999999', CODE_INTEL_RUNNER_IDLE_IOWAIT='999999',
        CODE_INTEL_RUNNER_IDLE_CLAUDE_CPU='999999')
    if selected:
        request = prefix + snapshot.resume_command('queue','request-retry','--repo',str(root),
            '--provider','gitnexus','--origin','pending','--mode','fast',
            '--not-after-wall-ns',str(time.time_ns()+3600*10**9),
            '--evidence-reference','fixture://selected-native-e2e','--managed-config','/unused/settings')
        with snapshot.sealed() as fd:
            issued = subprocess.run(request,stdin=fd,env=env,cwd=cwd,capture_output=True,timeout=30)
        assert issued.returncode == 0, issued.stderr.decode()
        grant = json.loads(issued.stdout)
        command = prefix + snapshot.resume_command('queue','claim-selected','--repo',str(root),
            '--provider','gitnexus','--nonce',grant['nonce'],'--managed-config','/unused/settings')
    elif automatic:
        command = snapshot.resume_command("shell", "runner")
    else:
        command = prefix + snapshot.resume_command('owner',context,'fast','/unused/settings')
    with snapshot.sealed() as fd:
        result = subprocess.run(command,stdin=fd,env=env,cwd=cwd,capture_output=True,timeout=30)
    assert result.returncode == 0, result.stderr.decode()
    expected = 'pending' if late_origin or payload_rc else 'consumed'
    if selected:
        outcome = json.loads(result.stdout)
        assert outcome['launch_authority'] is False
        if not late_origin:
            assert outcome['state'] == expected
        claimed = dict(context=outcome['trial'], hash=outcome['trial']['hash'])
        with snapshot.sealed() as fd:
            duplicate = subprocess.run(command,stdin=fd,env=env,cwd=cwd,capture_output=True,timeout=30)
        assert duplicate.returncode == 0, duplicate.stderr.decode()
        replay = json.loads(duplicate.stdout)
        assert replay['trial'] == outcome['trial'] and replay['launch_authority'] is False
    elif automatic:
        with closing(queue._connect()) as db:
            rows = list(db.execute("SELECT * FROM executions WHERE provider='gitnexus' AND protocol=3"))
        assert len(rows) == 1
        claimed = dict(context={key: rows[0][key] for key in queue._legs.CONTEXT}, hash=rows[0]["hash"])
    else:
        assert result.stdout.split(b'\0') == [b'1',b'native-outcome',claimed['hash'].encode(),b'gitnexus',
                                            context.encode(),expected.encode(),b'']
    state = queue.execution_status(claimed['context'])
    if late_origin:
        assert not marker.exists() and not Path(str(marker)+'.calls').exists()
        assert outcome['state'] == 'pending'
        assert state['nonce_origin'] == 'generated'
        assert state['scope_registration'] is not None and state['native_intent'] is None
        assert state['launch_permission'] == 'cancelled'
        assert state['terminal']['data']['report']['payload_started'] is False
        assert state['terminal']['data']['report']['payload_returncode'] is None
        assert state['control_closure']['data']['state'] == 'clean'
        assert state['typed_charged_attempts'] == 0
        pending = {row['provider']:row for row in queue.list_markers()}
        assert pending['gitnexus']['attempts'] == 0 and pending['cbm']['attempts'] == 0
        return
    assert marker.read_text() == 'native entered'
    assert Path(str(marker)+'.calls').read_text() == 'call\n'
    assert state['terminal']['data']['report']['payload_returncode'] == payload_rc
    assert state['control_closure']['data']['state'] == 'clean'
    assert state['safety_kind'] == ('resource' if resource_cycle else None)
    pending = {row['provider']:row for row in queue.list_markers()}
    assert pending['cbm']['attempts'] == 0
    if payload_rc:
        assert pending['gitnexus']['attempts'] == 1
    else:
        assert 'gitnexus' not in pending
    if resource_cycle:
        assert_resource_recovery(snapshot, source, queue, env, cwd, prefix)
    if selected:
        # A conclusive failed trial does not require reconstructing its old
        # now-invalid fast policy before a NEW adequate full grant can issue.
        # A clean acceptance-eligible success remains current without changed-
        # source evidence, even when that observation is unavailable.
        queue.write_marker(str(root),'gitnexus','fast')
        replacement = prefix + snapshot.resume_command('queue','request-retry','--repo',str(root),
            '--provider','gitnexus','--origin','pending','--mode','full',
            '--not-after-wall-ns',str(time.time_ns()+3600*10**9),
            '--evidence-reference','fixture://adequate-new-trial','--managed-config','/unused/settings')
        with snapshot.sealed() as fd:
            replaced = subprocess.run(replacement,stdin=fd,env={**env,'CODE_INTEL_WATCHDOG_WALL_FAST':'0'},
                                      cwd=cwd,capture_output=True,timeout=30)
        with closing(queue._connect()) as db:
            current_grant = queue._retry.load(db,claimed['hash'],'gitnexus',queue._native)
            assert db.execute('SELECT count(*) FROM executions').fetchone()[0] == 1
        if payload_rc:
            assert replaced.returncode == 0, replaced.stderr.decode()
            assert current_grant['nonce'] != grant['nonce'] and current_grant['status'] == 'issued'
            assert current_grant['request']['attempts'] == 1
        else:
            assert replaced.returncode != 0
            assert current_grant['nonce'] == grant['nonce'] and current_grant['status'] == 'spent'
        assert Path(str(marker)+'.calls').read_text() == 'call\n'

        acceptance = prefix + snapshot.resume_command('queue', 'accept-retry', '--repo', str(root),
            '--provider', 'gitnexus', '--nonce', grant['nonce'], '--managed-config', '/unused/settings',
            '--evidence-reference', 'fixture://query-and-artifact-verified')
        # #5497: acceptance runs from another session; the runner unit is unchanged.
        pinned = root.parent / 'runner-environment.json'
        pinned.write_text(json.dumps(env))
        other = dict(env, TERM='another-session', SHLVL='7', CODE_INTEL_WATCHDOG_LOAD_MAX='99')
        elsewhere = root.parent / 'another-directory'
        elsewhere.mkdir()
        for replayed in (False, True):
            with snapshot.sealed() as fd:
                accepted = subprocess.run(acceptance, stdin=fd, env=other, cwd=elsewhere,
                                          capture_output=True, timeout=30)
            if payload_rc:
                assert accepted.returncode != 0
            else:
                assert accepted.returncode == 0, accepted.stderr.decode()
                receipt = json.loads(accepted.stdout)
                assert receipt['state'] == ('already_accepted' if replayed else 'accepted')
                assert receipt['trial'] == claimed['context'] and receipt['launch_authority'] is False
                assert receipt['receipt']['accepted_evidence_reference'] == 'fixture://query-and-artifact-verified'
            assert Path(str(marker)+'.calls').read_text() == 'call\n'
        pinned.unlink()
        with closing(queue._connect()) as db:
            assert db.execute('SELECT count(*) FROM executions').fetchone()[0] == 1
            assert db.execute('SELECT accepted_sequence FROM provider_state WHERE hash=? AND provider=?',
                              (claimed['hash'], 'gitnexus')).fetchone()[0] == (
                                  claimed['context']['execution_seq'] if payload_rc == 0 else 0)


def assert_resource_recovery(previous, source, queue, environment, cwd, prefix):
    root = previous.root
    h = queue.marker_hash(str(root))
    calls = Path(environment["GITNEXUS_FIXTURE_CALLS"])
    (root / "new-generation.txt").write_text("same source, newer commit\n")
    subprocess.run(["git", "-C", str(root), "add", "new-generation.txt"],
                   check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", "-c", "user.name=Fixture",
         "-c", "user.email=fixture@example.invalid", "commit", "-qm", "new queued generation"],
        check=True, capture_output=True,
    )
    snapshot = source.capture(root, "runner", previous.buffers[source.SELF])
    assert snapshot.current_matches()
    queue.write_marker(str(root), "gitnexus", "fast")
    env = dict(environment, GITNEXUS_FIXTURE_OWNED_OOM="0", GITNEXUS_FIXTURE_RC="0")

    def run(*args):
        command = snapshot.resume_command(*args)
        if args[0] == "queue":
            command = prefix + command
        with snapshot.sealed() as fd:
            result = subprocess.run(command, stdin=fd, env=env, cwd=cwd, capture_output=True, timeout=30)
        assert result.returncode == 0, result.stderr.decode()
        return result.stdout

    run("shell", "runner")
    assert calls.read_text() == "call\n" and _held(queue, h, "gitnexus")
    with closing(queue._connect()) as db:
        assert db.execute("SELECT count(*) FROM executions").fetchone()[0] == 1
    target = ("--repo", str(root), "--provider", "gitnexus", "--managed-config", "/unused/settings")
    env["GITNEXUS_FIXTURE_SELECTED"] = "1"  # Keep the frozen provider environment through acceptance.
    grant = json.loads(run("queue", "request-retry", *target, "--origin", "pending", "--mode", "full",
                           "--not-after-wall-ns", str(time.time_ns() + 3600 * 10**9),
                           "--evidence-reference", "fixture://resource-recovery"))
    assert grant["request"]["attempts"] == 1
    trial_key = (*target, "--nonce", grant["nonce"])
    trial = json.loads(run("queue", "claim-selected", *trial_key))["trial"]
    assert calls.read_text() == "call\ncall\n" and _held(queue, h, "gitnexus")
    observed = json.loads(run("queue", "execution-status", "--context", json.dumps(trial)))
    assert observed["typed_applied_state"] == "consumed"
    accepted = json.loads(run("queue", "accept-retry", *trial_key,
                              "--evidence-reference", "fixture://verified-recovery"))
    assert accepted["state"] == "accepted" and not _held(queue, h, "gitnexus")

    late = deepcopy(queue.execution_status(trial)["terminal"]["data"])
    late["report"]["payload_returncode"], late["provider_ok"] = 1, False
    with pytest.raises(RuntimeError, match="conflict"):
        queue.remember_native_event(trial, "terminal", late)
    queue.write_marker(str(root), "gitnexus", "fast")
    env["GITNEXUS_FIXTURE_SELECTED"] = "0"
    run("shell", "runner")
    assert calls.read_text() == "call\ncall\n" and _held(queue, h, "gitnexus")
    with closing(queue._connect()) as db:
        assert db.execute("SELECT count(*) FROM executions").fetchone()[0] == 2
        assert db.execute("SELECT accepted_sequence FROM provider_state WHERE hash=? AND provider=?",
                          (h, "gitnexus")).fetchone()[0] == trial["execution_seq"]


@pytest.mark.parametrize('payload_rc', [0, 3, 75])
def test_strict_cutover_allows_captured_runner_and_harmless_child(selection, payload_rc):
    sealed_gn_case(selection, payload_rc, False, dispatch="automatic")


@pytest.mark.timeout(360)
def test_resource_hold_survives_new_commit_recovers_once_and_reholds(selection):
    sealed_gn_case(selection, 1, False, dispatch="resource")


@pytest.mark.parametrize('payload_rc', [0, 3, 75])
@pytest.mark.parametrize('selected', [False, True])
def test_sealed_initial_gn_owner_runs_preparation_native_and_durable_settlement(selection, payload_rc, selected):
    sealed_gn_case(selection, payload_rc, selected)


def test_origin_change_after_registration_cannot_reach_native_intent_or_child(selection):
    # Keep capsule, source, arguments and reservation mutually consistent.
    # The changed real retained origin is the only contradiction at before_spawn.
    sealed_gn_case(selection, 0, True, late_origin=True)
