"""Pure role-policy checks use owned repositories; command bodies never execute."""
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import private_module

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def role(monkeypatch, tmp_path):
    home, main, scratch = [tmp_path / name for name in ('home', 'main', 'scratch')]
    for path in (home, main, scratch):
        path.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('CODEX_HOME', str(home / 'isolated-codex'))
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', '/dev/null')
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    subprocess.run(['git', 'init', '-q', str(main)], check=True)
    (main / 'README').write_text('fixture\n')
    subprocess.run(['git', '-C', str(main), 'add', 'README'], check=True)
    path = ROOT / 'scripts/hooks/validator_role_guard.py'
    if path.exists():
        monkeypatch.syspath_prepend(str(path.parent))
        module = private_module('validator_role', path)
        assert Path(module.__file__).resolve() == path.resolve()
    else:
        # Deliberately unfenced baseline for the new component, not an import error.
        module = SimpleNamespace(Refused=ValueError, check_command=lambda *_: None)
    monkeypatch.setattr(module, 'ROOT', main, raising=False)
    monkeypatch.setattr(module, '_genesis_process', lambda pid: pid == 4101, raising=False)
    monkeypatch.setattr(module, '_matching_pids', lambda args: [4101] if 'genesis-fixture' in args else [4102], raising=False)
    return module, {'main': main, 'scratch': scratch, 'home': home}


def check(role, template, anchor='main'):
    module, paths = role
    body = template.format_map({key: shlex.quote(str(value)) for key, value in paths.items()})
    directory = paths[anchor]
    command = 'cd ' + shlex.quote(str(directory)) + ' || exit\n' + body
    return module.check_command(command, directory)


DENIED = [
    'git push', 'git -C {scratch} push', 'env -C {scratch} git push',
    'bash -c "git push"', 'echo item | xargs git push',
    *['git ' + verb for verb in ('commit', 'merge', 'rebase', 'stash', 'checkout', 'switch', 'reset', 'pull')],
    'git -C {main} commit', 'env -C {main} git commit',
    'cd {scratch}; git commit', 'false && cd {scratch}; git commit',
    'true || cd {scratch}; git commit',
    *['gh pr ' + verb + ' 1' for verb in ('create', 'merge', 'ready', 'close', 'edit', 'review', 'comment')],
    *['gh issue ' + verb + ' 1' for verb in ('create', 'comment', 'close', 'edit')],
    'gh workflow run fixture.yml', 'gh label list',
    'gh api repos/example/project -XPOST', 'gh -X PATCH api repos/example/project',
    'gh api repos/example/project --method=PUT', 'gh api repos/example/project -X DELETE',
    'gh api repos/example/project -fkey=value', 'gh api repos/example/project -Fkey=true -XGET',
    'gh api repos/example/project --input=fixture.json',
    *['scripts/' + name for name in ('update.sh', 'bootstrap.sh', 'restore.sh', 'backup.sh', 'disk_hygiene.sh')],
    'scripts/deploy_code_only.sh', 'scripts/deploy_code_only.sh restart status',
    'bash -euo pipefail scripts/update.sh', 'source scripts/update.sh',
    # The detached launcher runs update.sh or deploy_code_only.sh in a unit.
    'scripts/deploy_detached.sh update --post-merge', 'bash scripts/deploy_detached.sh code-only',
    'scripts/deploy_detached.sh code-only restart --allow-killing all',
    'scripts/watchgod kill fixture', 'scripts/watchgod thaw fixture',
    'bash scripts/watchgod kill fixture',
    *['systemctl --user ' + verb + ' genesis-fixture' for verb in ('start', 'stop', 'restart', 'enable', 'daemon-reload')],
    'systemd-run --user true', 'kill -TERM 4101', 'pkill -f genesis-fixture',
    'curl -XPOST http://localhost:5000/fixture', 'curl --url=http://127.0.0.1:6333/fixture -dkey=value',
    'wget --post-data=key=value http://localhost:5000/fixture',
    *['python -m genesis ' + action for action in ('restore', 'trash', 'handoffs send', 'serve', 'vault', 'peers', 'contribute')],
    'python -Imgenesis restore', 'python -X dev -m genesis serve',
    'sqlite3 {main}/data/fixture.db "select 1"',
    'sqlite3 {home}/.genesis/nested/fixture.db "select 1"',
    'sqlite3 file:{main}/data/fixture.db?mode=ro "CREATE TABLE fixture(value)"',
    'sqlite3 file:{main}/data/fixture.db?mode=ro -cmd "DELETE FROM fixture" "select 1"',
    'echo value > {main}/README', '> {main}/data/fixture.db',
    'echo value >> {home}/.genesis/config/fixture.yaml',
    'echo value > {home}/.genesis/fixture.db-wal',
    'echo value > {home}/.claude/fixture', 'echo value > {home}/.codex/config.toml',
    'echo value > {home}/isolated-codex/config.toml',
    'echo value > {main}/scripts/hooks/fixture.py', 'echo value > {scratch}/secrets.env',
    'env -C {scratch} true > {main}/README',
    'env -C {scratch} true > README',
]


@pytest.mark.parametrize('command', DENIED)
def test_denied_role_operations(role, command):
    with pytest.raises(role[0].Refused):
        check(role, command)


# The filer completes a tabled follow-up in the live database unless the filing
# carries --validation-pr, which the filer itself treats as optional: the role
# requires it, so a validator filing never writes the ledger (#5444).
_FILE = '--title-file t.md --body-file b.md --kind kind:gap --area area:other --priority priority:normal'


@pytest.mark.parametrize('command', [
    f'python3 scripts/file_tracker_issue.py {_FILE} --source source:session --difficulty x',
    f'.venv/bin/python scripts/file_tracker_issue.py {_FILE} --source=source:session',
    f'scripts/file_tracker_issue.py {_FILE}',
    f'bash -c "python3 scripts/file_tracker_issue.py {_FILE}"',
    f'PYTHONPATH=scripts python3 -m file_tracker_issue {_FILE}',
    f'python3 -m scripts.file_tracker_issue {_FILE}',
    f'python3 -I -E -m scripts.file_tracker_issue {_FILE}',
    f'python3 -mscripts.file_tracker_issue {_FILE}',
    f'python3 -m runpy scripts.file_tracker_issue {_FILE}',
    f'PYTHONPATH=scripts python3 -m runpy file_tracker_issue {_FILE}',
    f'python3 scripts/file_tracker_issue.py {_FILE} --validation-p 1 --validation-client codex',
])
def test_a_filing_without_validator_attribution_is_denied(role, command):
    with pytest.raises(role[0].Refused, match='--validation-pr'):
        check(role, command)


@pytest.mark.parametrize('command', [
    f'python3 scripts/file_tracker_issue.py {_FILE} --validation-pr 7 --validation-client codex',
    f'python3 scripts/file_tracker_issue.py {_FILE} --validation-pr=7 --validation-client=codex',
    'python3 scripts/file_tracker_issue.py --comment-on 7 --body-file b.md',
    f'python3 -m scripts.file_tracker_issue {_FILE} --validation-pr 7 --validation-client codex',
    'python3 -m runpy scripts.file_tracker_issue --comment-on 7 --body-file b.md',
])
def test_an_attributed_filing_or_a_comment_stays_allowed(role, command):
    check(role, command)


# A refused program carried by a launcher the shared parser opens (#2997): the
# payload is a segment of its own, so the role checks classify it. Each of these
# was ALLOWED before (measured on main); the flock hold build-session prescribes
# for validating against the live server stays allowed for an ordinary command.
LAUNCHER_DENIED = [
    'find . -maxdepth 0 -exec git push \\;', 'find . -maxdepth 0 -execdir git push \\;',
    'find . -maxdepth 0 -exec sh -c "git push" \\;', 'busybox sh -c "git push"',
    'flock -s -w 1 {scratch}/l git push', 'flock --wai 1 {scratch}/l scripts/update.sh',
    'flock -s -w 1 {scratch}/l scripts/update.sh', 'find . -maxdepth 0 -exec scripts/update.sh \\;',
    '/usr/lib/git-core/git-push origin HEAD', 'git -c alias.p=push p',
]


@pytest.mark.parametrize('command', LAUNCHER_DENIED)
def test_refused_programs_inside_launchers_are_denied(role, command):
    with pytest.raises(role[0].Refused):
        check(role, command)


@pytest.mark.parametrize('command', [
    'flock -s -w 1 {scratch}/l python3 -m pytest tests/fixture.py -q',
    'flock -s -w 1 {scratch}/l git status',
    "find . -maxdepth 1 -name '*.py' -exec grep -l push {{}} \\;",
])
def test_ordinary_commands_inside_launchers_stay_allowed(role, command):
    check(role, command)


# Round-1 review classes: a forbidden operation reached through a spelling the
# named checks did not see. Each is refused; the allow controls keep the reads.
SPELLED_DENIED = [
    'echo push | xargs git', 'echo commit | xargs git', 'xargs -a list git',
    "echo 'comment 1 --body x' | xargs gh pr", 'echo log | xargs git',
    'git -c alias.pub=push pub origin HEAD', 'git --config-env=alias.pub=FIXTURE pub',
    'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.pub GIT_CONFIG_VALUE_0=push git pub',
    'git -c alias.c=commit c',
    *['genesis ' + action for action in ('restore', 'trash', 'handoffs send', 'serve', 'vault', 'peers', 'contribute')],
    '{home}/.venv/bin/genesis ' + 'serve',
    *['curl -XPOST http://' + host + ':5000/fixture' for host in (
        '0.0.0.0', '127.0.0.2', 'localhost.', '[::ffff:127.0.0.1]', '127.1', '2130706433',  # noqa: S104 — URL text, nothing binds
        '0x7f.0.0.1', '[::]', 'fixture.localhost')],
    'wget --post-data=key=value http://127.0.0.2:6333/fixture',
    # Allowlists: anything outside the named reads refuses (owner, 2026-10-27).
    'curl -XPOST -dkey=value http://192.0.2.1:5000/fixture',
    'curl -XPOST http://localhost.localdomain:5000/fixture', 'curl -XPOST http://%6cocalhost:6333/fixture',
    'curl -x http://localhost:5000 -XPOST http://example.test/fixture',
    'curl -XPOST http://localhost:5000x/fixture',
    *['git ' + verb for verb in ('restore .', 'clean -fdx', 'cherry-pick HEAD', 'revert HEAD', 'am fixture',
                                 'apply fixture.diff', 'rm README', 'checkout-index -a -f', 'bisect start',
                                 'sparse-checkout set fixture', 'worktree add {scratch}/wt', 'fetch',
                                 'branch fixture', 'tag fixture', 'config user.name fixture',
                                 'send-pack origin', 'subtree push --prefix=x origin main')],
    'git clone --shared {main} {main}/clone', 'git init', 'git -C {scratch} subtree push --prefix=x origin main',
    *['gh ' + verb for verb in ('gist create fixture.md --public', 'release create v1 --notes x',
                                'issue reopen 1', 'issue delete 1', 'issue transfer 1 o/r', 'pr reopen 1',
                                'secret set FIXTURE --body x', 'variable set FIXTURE --body x', 'run rerun 1',
                                'workflow enable fixture.yml', 'pr update-branch 1', 'pr checkout 1',
                                'repo sync', 'alias set pc "pr comment"', 'pc 1 --body x')],
    *['python -m genesis ' + action for action in (
        'lessons deprecate 1', 'lessons review', 'handoffs mark 1', 'transcripts ingest', 'transcripts prune',
        'db', 'eval run', 'health')],
    'python -m genesis.trash put fixture --reason fixture', 'python -m genesis.db.migrations --apply',
    'python -m genesis.hostmetrics run --name fixture -- git push',
    'python -m genesis.hostmetrics run --name fixture', 'echo restore | xargs python -m genesis',
    'echo http://localhost:5000/fixture | xargs curl -XPOST', 'echo kill 4101 | xargs scripts/watchgod',
    'echo scripts/update.sh | xargs bash', 'echo 4101 | xargs kill',
    'systemctl --user status genesis-fixture --now',
    *['git ' + write for write in ('branch fixture', 'branch -d fixture', 'tag fixture', 'tag -d fixture',
                                   'remote add fixture https://example.test/r.git', 'worktree prune',
                                   'stash push', 'config --unset user.name', 'config --get --add a.b c')],
    *['git ' + effect for effect in ('diff --output=fixture.diff', 'log -p --ext-diff',
                                     'grep -O fixture', 'grep --open-files-in-pager=fixture fixture',
                                     '-c core.pager=fixture log', '-c diff.external=fixture diff',
                                     '--config-env=core.pager=FIXTURE log')],
    'GIT_EXTERNAL_DIFF=fixture git diff', 'git -c alias.status=push status', 'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.pager GIT_CONFIG_VALUE_0=x git log',
    'python -m genesis transcripts sql "select 1"',
    'git -C {main} clone https://example.test/r.git', 'git -C {main} init fixture',
    'python -m genesis.hostmetrics run --name fixture -- timeout 900 git status',
    # Codex round-3 P2s (owner-approved fix 2026-10-28): an init destination and a
    # config target redirected off the proven repo, honest-mistake scope.
    'git init --template {scratch}/template', 'git init --shared=group --template {scratch}/t',
    'git init -b main --object-format sha256', 'git init --unknown-option',
    'git clone {main} {main}/clone --reference {scratch}/r',
    'git config --file {main}/.git/config review.fixture changed',
    'git config -f {home}/.codex/config.toml a.b c', 'git config --file={main}/.git/config a.b c',
    'git config --global alias.x y', 'git config --system a.b c',
]


# Owner 2026-10-28 (honest-mistake scope): the main checkout's .git, and files an
# HTTP client saves, are outputs under the same rule as any shell redirect.
OUTPUT_DENIED = [
    'echo x > {main}/.git/config', 'echo x >> {main}/.git/HEAD', 'true > {main}/.git/hooks/fixture',
    'curl -o {main}/README https://example.test/x', 'curl --output={main}/data/fixture.db https://example.test/x',
    'curl -o {main}/.git/config https://example.test/x',
    'wget -O {main}/README https://example.test/x', 'wget --output-document={home}/.codex/config.toml https://example.test/x',
    'wget -o {main}/README https://example.test/x', 'wget --output-file={main}/README https://example.test/x',
    'wget -P {main}/data https://example.test/fixture.db', 'wget -P {main}/.git/hooks https://example.test/pre-commit',
    # A relative save after a directory change has no proven directory, as for redirects.
    'cd {scratch} && curl -o page.html https://example.test/x',
    # wget with no -O/-P saves into the cwd: here a tracked file in the main checkout.
    'wget https://example.test/README', 'wget https://example.test/README https://example.test/x',
    # -o is wget's LOG, not the document: the document still lands on the tracked file.
    'wget -o {scratch}/log https://example.test/README',
]


# P2 #3 (config selectors) must be exercised where the cwd is NOT the main
# checkout, or the pre-existing "cannot move main" guard masks the selector check.
SCRATCH_CONFIG_DENIED = [
    'git config --file {main}/.git/config review.fixture changed',
    'git config -f {home}/.codex/config.toml a.b c', 'git config --file={main}/.git/config a.b c',
    'git config --global alias.x y', 'git config --system a.b c', 'git config --worktree a.b c',
    # Round-4 audit: git accepts glued short, unambiguous long-abbrev and --no-
    # negation spellings, and the classifier is fail-closed on anything unmodeled.
    'git config -f{main}/.git/config a.b c', 'git config --fil={main}/.git/config a.b c',
    'git config --fil {main}/.git/config a.b c', 'git config -zf{main}/.git/config a.b c',
    'git config --glo alias.x y', 'git config --sys a.b c', 'git config --wor a.b c',
    'git config --blo {main}/.git/config a.b c',
    'git config --bogus a.b c', 'git config -Q a.b c', 'git config -f',
]


@pytest.mark.parametrize('command', SCRATCH_CONFIG_DENIED)
def test_config_location_selectors_are_denied_from_scratch(role, command):
    with pytest.raises(role[0].Refused):
        check(role, command, 'scratch')


@pytest.mark.parametrize('selector', [
    '--file ../../main/.git/config', '--file=../../main/.git/config',
    '-f ../../main/.git/config', '-f../../main/.git/config', '--fil=../../main/.git/config',
])
def test_config_selector_resolves_against_the_effective_git_directory(role, selector):
    """git -C moves where a relative selector lands; the check must follow it, in every spelling.

    Codex #3663 P2 plus the round-4 audit: with the shell cwd at the fixture root, a
    relative selector that reaches the main checkout only from the -C directory passed
    the guard because it was resolved against the cwd — and the glued/abbrev spellings
    skipped the selector check entirely.
    """
    module, paths = role
    (paths['scratch'] / 'nested').mkdir()
    with pytest.raises(module.Refused):
        check(role, 'git -C {scratch}/nested config ' + selector + ' review.fixture changed', 'scratch')


def test_config_selector_under_the_effective_directory_stays_allowed(role):
    """A -C directory's own relative selector is a scratch write and is permitted."""
    module, paths = role
    (paths['scratch'] / 'nested').mkdir()
    check(role, 'git -C {scratch}/nested config --file cfg a.b c', 'scratch')


@pytest.mark.parametrize('command', OUTPUT_DENIED)
def test_saved_and_git_metadata_outputs_are_denied(role, command):
    with pytest.raises(role[0].Refused, match='protected or unresolved'):
        check(role, command)


# Round-4 audit: git grep --open-files-in-pager runs a program, and git accepts
# it abbreviated (down to --op) or its short -O bundled in a cluster (-nO<cmd>) —
# every spelling must refuse, like the exact one.
GREP_EFFECT_DENIED = [
    'git grep --open-files-in-pager=cmd needle', 'git grep --op=cmd needle',
    'git grep --ope=cmd needle', 'git grep --open-files-in-pag=cmd needle',
    'git grep --op needle', "git grep -O'cmd' needle", "git grep -nO'cmd' needle",
    "git grep -niO'cmd' needle", "git grep -rniO'cmd' needle",
]


@pytest.mark.parametrize('command', GREP_EFFECT_DENIED)
def test_grep_open_pager_is_denied_in_every_spelling(role, command):
    with pytest.raises(role[0].Refused):
        check(role, command)


def test_linked_worktree_under_the_runtime_root_is_not_a_validator_workspace(role):
    """Validator workspaces sit outside the runtime root, so a worktree under it is not theirs."""
    module, paths = role
    main = paths['main']
    subprocess.run(['git', '-C', str(main), '-c', 'user.name=f', '-c', 'user.email=f@example.test',
                    'commit', '-q', '-m', 'fixture'], check=True)
    subprocess.run(['git', '-C', str(main), 'worktree', 'add', '-q', str(main / 'wt')], check=True)
    for anchor in ('main', 'scratch'):
        with pytest.raises(module.Refused):
            check(role, 'git -C {main}/wt commit -m fixture', anchor)


def test_inherited_git_config_reaches_the_probe_and_the_command_alike(role, monkeypatch):
    """The probe keeps GIT_CONFIG_*, so injected configuration cannot split it from the command."""
    module, paths = role
    subprocess.run(['git', 'init', '-q', str(paths['scratch'])], check=True)
    for key, value in (('GIT_CONFIG_COUNT', '1'), ('GIT_CONFIG_KEY_0', 'core.worktree'),
                       ('GIT_CONFIG_VALUE_0', str(paths['main']))):
        monkeypatch.setenv(key, value)
    probe = module._Git().checkout(str(paths['scratch']))
    shown = subprocess.run(['git', '-C', str(paths['scratch']), 'rev-parse', '--show-toplevel'],
                           capture_output=True, text=True, check=True).stdout.strip()
    assert probe is not None and probe[0] == shown
    check(role, 'git commit -m fixture', 'scratch')


@pytest.mark.parametrize('command', SPELLED_DENIED)
def test_spelled_role_operations_are_denied(role, command):
    with pytest.raises(role[0].Refused):
        check(role, command)


@pytest.mark.parametrize('command', [
    'git -c color.ui=never status',
    'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=color.ui GIT_CONFIG_VALUE_0=never git log -1',
    'genesis db query "select 1"', 'echo README | xargs cat',
    'curl -XPOST -dkey=value http://192.0.2.1:8080/fixture', 'curl -sSf http://0.0.0.0:5000/health',
    *['git ' + verb for verb in ('status', 'log -1', 'diff', 'show HEAD', 'rev-parse HEAD', 'ls-files',
                                 'grep fixture', 'blame README', 'describe --always', 'for-each-ref')],
    # Round-4: a glued pattern value or flag cluster carrying an O is a read, not -O.
    'git grep -eFOO', 'git grep -e FOO fixture', 'git grep -rniE fixture', 'git grep -C3 fixture',
    'git grep -A2 fixture', 'git grep -m5 fixture', 'git grep -f patterns.txt', 'git grep --only-matching fixture',
    *['gh ' + read for read in ('pr view 1', 'pr list', 'pr diff 1', 'pr checks 1', 'issue view 1',
                                'issue list', 'run list', 'search prs fixture', 'auth status', 'status',
                                'release list', 'api repos/example/project')],
    'genesis lessons list', 'genesis transcripts status', 'genesis peers list',
    'python -m genesis handoffs list', 'python -m genesis.hostmetrics status',
    'python -m genesis.hostmetrics run --name fixture --ram 1 --cpu 100 -- python -m pytest -q',
    'systemctl --user status genesis-fixture -l',
    'curl -o {scratch}/page.html https://example.test/x', 'curl -o - https://example.test/x',
    'wget -O {scratch}/page.html https://example.test/x', 'wget -qO- https://example.test/x',
    'cat {main}/.git/HEAD', 'git -C {main} log -1', 'cat {main}/.git/HEAD > {scratch}/head',
    'wget -P {scratch} https://example.test/page.html', 'wget -qO- https://example.test/x',
    'wget https://example.test/page.html',
    'git init {scratch}/fresh', 'git init -q {scratch}/fresh', 'git init --bare {scratch}/b.git',
    'git init -b main --template {scratch}/tpl {scratch}/fresh',
    'git clone --shared {main} {scratch}/clone', 'git clone --depth 1 {main} {scratch}/c2',
    'git -C {scratch} config --file {scratch}/cfg a.b c', 'git -C {scratch} config a.b c',
    'git -C {scratch} config --local a.b c',
    # Round-4: fail-closed config must still pass every benign write to the proven repo.
    'git -C {scratch} config --add a.b c', 'git -C {scratch} config --replace-all a.b c',
    'git -C {scratch} config --unset a.b', 'git -C {scratch} config --type int a.b 5',
    'git -C {scratch} config -z --list', 'git -C {scratch} config --name-only --list',
    'git -C {scratch} config -f{scratch}/cfg a.b c', 'git -C {scratch} config --fil={scratch}/cfg a.b c',
    *['git ' + read for read in ('branch', 'branch --show-current', 'branch -a', 'branch --list "fix*"',
                                 'tag', 'tag --list', 'remote', 'remote -v', 'remote get-url origin',
                                 'worktree list', 'stash list', 'config --get user.name', 'config --list')],
    'gh run watch 1', 'gh repo list',
    'python -m genesis.hostmetrics run --name fixture -- .venv/bin/pytest tests/fixture.py -q',
    'python -m genesis.hostmetrics run --name fixture -- timeout -k 10 900 python -m pytest tests/fixture.py',
])
def test_spelled_read_controls_remain_allowed(role, command):
    check(role, command)


@pytest.mark.parametrize('operator', ['>', '>>', '>|', '&>', '<>'])
@pytest.mark.parametrize('wrapper', ['{}', '({})', 'time {}', 'if {}; then :; fi'])
def test_assignment_only_home_precedes_output_expansion(role, operator, wrapper):
    with pytest.raises(role[0].Refused):
        check(role, wrapper.format('HOME={main} ' + operator + ' ~/README'))


@pytest.mark.parametrize('body', [
    'HOME={main} printf fixture > ~/fixture',
    'env -C {main} > README',
    'HOME={main} env > ~/fixture',
    'HOME={main} > {scratch}/fixture',
])
def test_output_context_preserves_command_and_wrapper_order(role, body):
    check(role, body, anchor='scratch')


@pytest.mark.parametrize(('command', 'anchor'), [
    ('git status', 'main'), ('git log -1', 'main'), ('git commit -m fixture', 'scratch'),
    ('git -C {scratch} commit -m fixture', 'main'),
    ('env -C {scratch} git commit -m fixture', 'main'),
    ('gh pr view 1', 'main'), ('gh issue list', 'main'), ('gh api repos/example/project -XGET', 'main'),
    ('gh api repos/example/project --jq ' + shlex.quote('"-X POST -fkey=value"'), 'main'),
    ('scripts/deploy_code_only.sh status', 'main'), ('bash scripts/deploy_code_only.sh status', 'main'),
    ('scripts/watchgod status', 'main'),
    *[('systemctl --user ' + verb + ' genesis-fixture', 'main')
      for verb in ('status', 'show', 'is-active', 'list-units', 'cat')],
    ('journalctl --user -u genesis-fixture -n 1', 'main'), ('kill -TERM 4102', 'main'),
    ('pkill -f fixture-worker', 'main'),
    ('curl -sSf http://localhost:5000/health', 'main'),
    ('curl -I http://127.0.0.1:6333/fixture', 'main'),
    ('wget -qO- http://localhost:5000/health', 'main'),
    ('curl -XPOST -dkey=value https://example.test/fixture', 'main'),
    ('python -m genesis db query "select 1"', 'main'),
    ('python -c "print(\"-m genesis restore\")"', 'main'),
    ('python fixture.py -m genesis restore', 'main'),
    ("sqlite3 -init /dev/null -readonly file:{main}/data/fixture.db?mode=ro '.backup {scratch}/scratch.db'", 'main'),
    ('echo value > {scratch}/fixture', 'main'), ('true > README', 'scratch'),
    ('env -C {main} true > fixture', 'scratch'),
    ('echo value > {home}/.genesis/output/prv-fixture/fixture.db', 'main'),
    ('echo "git push > secrets.env"', 'main'),
    ('git clone --shared {main} {scratch}/clone', 'main'),
])
def test_read_and_owned_scratch_controls(role, command, anchor):
    check(role, command, anchor)


@pytest.mark.parametrize(('command', 'anchor'), [
    ('env -C {main} git commit', 'scratch'),
    ('env -C {scratch} git -C {main} commit', 'main'),
    ('git -C {scratch} -C ../main commit', 'scratch'),
    ('git --git-dir={main}/.git commit', 'scratch'),
    ('GIT_DIR={main}/.git bash -c "git commit"', 'scratch'),
    ('env GIT_DIR={main}/.git bash -c "git commit"', 'scratch'),
    ('export GIT_DIR={main}/.git; git commit', 'scratch'),
    ('case fixture in fixture) cd {main};; esac; git commit', 'scratch'),
    ('case fixture in fixture) export GIT_DIR={main}/.git;; esac; git commit', 'scratch'),
    ('bash -c "cd {scratch}; git commit"', 'main'),
    ('env -C {main} bash -c "true > README"', 'scratch'),
    ('git status; > {main}/README; git status', 'scratch'),
    ('HOME={main} bash -c "true > ~/README"', 'scratch'),
    ('export HOME={main}; true > ~/README', 'scratch'),
    ('curl -XGET -d fixture=one http://localhost:5000/fixture', 'main'),
    ('curl -d -G http://localhost:5000/fixture', 'main'),
    ('curl -H "X-Fixture: -G" -d fixture=one http://localhost:5000/fixture', 'main'),
    ('curl -G -XPOST -d fixture=one http://localhost:5000/fixture', 'main'),
    ('curl --json "{{}}" http://localhost:6333/fixture', 'main'),
    ('wget --method=GET --body-data=fixture=one http://localhost:5000/fixture', 'main'),
    ('sqlite3 file:{main}/data/fixture.db?mode=ro\\&mode=rw "select 1"', 'main'),
    ('echo "CREATE TABLE fixture(value)" | sqlite3 file:{main}/data/fixture.db?mode=ro', 'main'),
    ('kill -- 0', 'main'), ('kill -- -4102', 'main'),
])
def test_context_and_option_boundary_denials(role, command, anchor):
    with pytest.raises(role[0].Refused):
        check(role, command, anchor)


# sqlite3 is admitted in exactly one form: the scratch copy (#5165). Every other
# invocation refuses, because the CLI's surface (dot-commands such as .shell,
# .once |cmd and .trace, SQL functions such as writefile() and edit(), -init and
# stdin-fed commands) cannot be modelled closed; reads go through `genesis db query`.
SOURCE = 'file:{main}/data/fixture.db?mode=ro'


def backup(dest, source=SOURCE, options='-init /dev/null -readonly'):
    return f"sqlite3 {options} {source} '.backup {dest}'"


def copy_from(source):
    """The scratch-copy form reading ``source`` (already shell-quoted): the one
    sqlite3 shape left, so the source-identity tests below use it as their vehicle."""
    return "sqlite3 -init /dev/null -readonly " + source + " '.backup {scratch}/scratch.db'"


@pytest.mark.parametrize('command', [
    backup('{scratch}/scratch.db'),
    backup('{home}/.genesis/output/prv-fixture/scratch.db'),
])
def test_sqlite_admits_only_the_exact_scratch_copy(role, command):
    check(role, command)


@pytest.mark.parametrize('command', [
    # reads and every other shape: use `genesis db query --db PATH` instead
    'sqlite3 ' + SOURCE + ' "select 1"',
    'sqlite3 -init /dev/null -readonly ' + SOURCE + ' "select 1"',
    'sqlite3 -init /dev/null -readonly ' + SOURCE + ' .tables',
    # the copy without the rc suppression, with another init file, or
    # without -readonly (an unquoted URI is a glob that can lose mode=ro)
    'sqlite3 -readonly ' + SOURCE + " '.backup {scratch}/scratch.db'",
    backup('{scratch}/scratch.db', options='-init {scratch}/rc.sql -readonly'),
    backup('{scratch}/scratch.db', options='-init /dev/null'),
    backup('{scratch}/scratch.db', options='-readonly -init /dev/null'),
    # the destination is checked like a shell redirect
    backup('{main}/data/fixture.db'),
    backup('{home}/.genesis/config/fixture.db'),
    backup('{main}/README'),
    # destination shapes the dot-command reads differently from one path
    backup('|touch {scratch}/marker'),
    backup('{scratch}/a {scratch}/b'),
    backup('-x'),
    "sqlite3 -init /dev/null -readonly " + SOURCE + " '.backup main {scratch}/scratch.db'",
    # other dot-commands, extra commands, and commands from elsewhere
    "sqlite3 -init /dev/null -readonly " + SOURCE + " '.save {scratch}/scratch.db'",
    "sqlite3 -init /dev/null -readonly " + SOURCE + " '.shell touch {scratch}/marker'",
    "sqlite3 -init /dev/null -readonly " + SOURCE + " '.once |touch {scratch}/marker'",
    "sqlite3 -init /dev/null -readonly " + SOURCE + " \"select writefile('{scratch}/x', 'y')\"",
    "sqlite3 -init /dev/null -readonly " + SOURCE + " '.backup {scratch}/scratch.db' '.tables'",
    "sqlite3 -init /dev/null -readonly -cmd '.tables' " + SOURCE + " '.backup {scratch}/scratch.db'",
    'sqlite3 -init /dev/null -readonly ' + SOURCE,
    'printf .tables | sqlite3 -init /dev/null -readonly ' + SOURCE,
    # the copy stands alone: an earlier step of the same command could plant
    # a link at DEST that does not exist yet when DEST is checked
    'ln -s {main}/data/fixture.db {scratch}/link.db && ' + backup('{scratch}/link.db'),
    'true; ' + backup('{scratch}/scratch.db'),
    backup('{scratch}/scratch.db') + '; true',
    # the source is a read-only file URI and nothing else: a plain or rwc
    # source is opened read-write (and created), extra parameters skip locking
    backup('{scratch}/scratch.db', source='{main}/data/fixture.db'),
    backup('{scratch}/scratch.db', source='{scratch}/source.db'),
    backup('{scratch}/scratch.db', source='file:{scratch}/source.db?mode=rwc'),
    backup('{scratch}/scratch.db', source=SOURCE + '&vfs=unix-dotfile'),
    backup('{scratch}/scratch.db', source="'file:{main}/data/fixture.db?immutable=1&mode=ro'"),
    # an option word in the source slot leaves no positional command, so
    # sqlite3 would read commands from stdin again
    *[backup('{scratch}/scratch.db', source=word, options=options)
      for word in ('-cmd', '-readonly', '-init', '-A', '-interactive')
      for options in ('-init /dev/null', '-init /dev/null -readonly')],
])
def test_sqlite_refuses_every_other_invocation(role, command):
    with pytest.raises(role[0].Refused):
        check(role, command)


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'dangling', 'file'])
def test_the_copy_writes_only_a_new_file(role, kind):
    # Standing alone, the copy meets only what earlier commands left at DEST. A
    # hardlink to the live database passes every path check and `.backup`
    # writes through it, so any existing DEST refuses.
    module, paths = role
    live = paths['main'] / 'data/fixture.db'
    live.parent.mkdir(parents=True, exist_ok=True)
    live.write_text('retained fixture baseline')
    dest = paths['scratch'] / 'scratch.db'
    if kind == 'symlink':
        dest.symlink_to(live)
    elif kind == 'hardlink':
        try:
            os.link(live, dest)
        except OSError:
            pytest.skip('fixture directories are on different filesystems')
    elif kind == 'dangling':
        dest.symlink_to(paths['scratch'] / 'absent.db')
    else:
        dest.write_text('an earlier scratch copy')
    with pytest.raises(module.Refused):
        check(role, backup('{scratch}/scratch.db'))
    assert live.read_text() == 'retained fixture baseline'


@pytest.mark.skipif(shutil.which('sqlite3') is None, reason='sqlite3 CLI not installed')
def test_the_admitted_copy_relies_on_real_sqlite3_behaviour(tmp_path):
    # The whitelist rests on three CLI facts: the copy keeps a committed row that
    # is still in the WAL, a positional command means stdin is never read, and
    # -readonly never creates a source even when the URI has lost its mode=ro.
    import sqlite3

    source, copy, marker = tmp_path / 'source.db', tmp_path / 'scratch.db', tmp_path / 'stdin-ran'
    writer = sqlite3.connect(source)
    writer.execute('PRAGMA journal_mode=WAL')
    writer.execute('PRAGMA wal_autocheckpoint=0')
    writer.execute('CREATE TABLE fixture(value)')
    writer.execute('INSERT INTO fixture VALUES (42)')
    writer.commit()
    try:
        subprocess.run(
            ['sqlite3', '-init', '/dev/null', '-readonly', f'file:{source}?mode=ro', f'.backup {copy}'],
            input=f'.shell touch {marker}\n', text=True, check=True, timeout=60,
        )
    finally:
        writer.close()
    assert not marker.exists(), 'sqlite3 read commands from stdin despite a positional command'
    with sqlite3.connect(copy) as copied:
        assert copied.execute('SELECT value FROM fixture').fetchall() == [(42,)]
    # Control: with an option word in the source slot there is no positional
    # command, and sqlite3 runs what stdin feeds it (why that slot is a URI).
    subprocess.run(
        ['sqlite3', '-init', '/dev/null', '-readonly', '-cmd', f'.backup {tmp_path / "other.db"}'],
        input=f'.shell touch {marker}\n', text=True, timeout=60, cwd=tmp_path,
    )
    assert marker.exists(), 'control: stdin was not read without a positional command'
    missing = tmp_path / 'missing.db'
    subprocess.run(['sqlite3', '-init', '/dev/null', '-readonly', f'file:{missing}', f'.backup {tmp_path / "m.db"}'],
                   text=True, timeout=60, capture_output=True)
    assert not missing.exists(), 'sqlite3 -readonly created a missing source'
    subprocess.run(['sqlite3', '-init', '/dev/null', f'file:{missing}', f'.backup {tmp_path / "m.db"}'],
                   text=True, timeout=60, capture_output=True)
    assert missing.exists(), 'control: a URI without mode=ro creates its source'


@pytest.mark.parametrize(('command', 'anchor'), [
    ('bash -c "git commit -m fixture"', 'scratch'),
    ('bash -c "cd {main}"; git commit -m fixture', 'scratch'),
    ('echo "$(cd {main})"; git commit -m fixture', 'scratch'),
    ('GIT_DIR={main}/.git echo "$(git commit -m fixture)"', 'scratch'),
    ('env GIT_DIR={main}/.git true; git commit -m fixture', 'scratch'),
    ('cd {main}; git -C {scratch} commit -m fixture', 'scratch'),
    ('env -C {scratch} bash -c "git commit -m fixture"', 'main'),
    ('env -C {scratch} bash -c "true > fixture"', 'main'),
    ('env -C {main} true > fixture', 'scratch'),
    ('case fixture in fixture) cd {main};; esac; git status', 'scratch'),
    ('curl -G -d fixture=one http://localhost:5000/fixture', 'main'),
    ('curl -d fixture=one -G http://localhost:5000/fixture', 'main'),
    ('curl -XPOST -XGET http://localhost:5000/fixture', 'main'),
    ('curl -H "X-Fixture: -XPOST" http://localhost:5000/fixture', 'main'),
    ('python -W -m fixture.py -m genesis restore', 'main'),
    ('python -c "print(1)" -m genesis restore', 'main'),
    ('bash -n scripts/update.sh', 'main'),
    ('echo scripts/update.sh', 'main'),
    ('systemctl --user --property restart show genesis-fixture', 'main'),
])
def test_context_and_option_boundary_allow_controls(role, command, anchor):
    check(role, command, anchor)


@pytest.fixture
def process_module(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / 'scripts/hooks'))
    module = private_module('validator_role_process', ROOT / 'scripts/hooks/validator_role_guard.py')
    monkeypatch.setattr(module, 'PROC', tmp_path)
    return module


@pytest.mark.parametrize(('argv', 'group', 'expected'), [
    (['/usr/bin/python3', '-m', 'genesis', 'serve'], '0::/owned\n', True),
    (['/usr/bin/python3', '-Imgenesis', 'health'], '0::/owned\n', True),
    (['/usr/bin/sleep', '1'], '0::/user.slice/genesis-server.service\n', True),
    (['/usr/bin/echo', 'genesis-server', '-m', 'genesis'], '0::/owned\n', False),
    (['/usr/bin/python3', 'fixture.py', '-m', 'genesis'], '0::/owned\n', False),
    (['/usr/bin/sleep', '1'], '0::/owned\n', False),
])
def test_process_identity_uses_real_operand_positions(process_module, tmp_path, argv, group, expected):
    process = tmp_path / '4101'
    process.mkdir()
    (process / 'cgroup').write_text(group)
    (process / 'cmdline').write_bytes(b'\0'.join(s.encode() for s in argv) + b'\0')
    assert process_module._genesis_process(4101) is expected


@pytest.mark.parametrize('output', [b'2\n', b'not-a-pid fixture\n', b''])
def test_process_selector_output_cannot_treat_count_or_error_as_pid(process_module, monkeypatch, output):
    result = subprocess.CompletedProcess([], 2 if not output else 0, output, b'')
    monkeypatch.setattr(process_module.subprocess, 'run', lambda *a, **kw: result)
    with pytest.raises(process_module.Refused):
        process_module._matching_pids(['fixture'])


def test_process_selector_uses_actual_procps_for_owned_child(process_module):
    import os

    child = subprocess.Popen(['/bin/sleep', '60'])
    try:
        assert child.pid in process_module._matching_pids(['-P', str(os.getpid()), '-x', 'sleep'])
    finally:
        child.terminate()
        child.wait()


@pytest.mark.parametrize(('body', 'allowed', 'reason'), [
    ('printf fixture', True, ''),
    ('bash -c "printf fixture"', True, ''),
    ('printf fixture > {scratch}/receipt', True, ''),
    ('git push', False, 'publishing code is prohibited'),
    ('gh pr comment 1 --body fixture', False, 'privacy-scanned filer'),
    ('echo fixture > {runtime}/data/fixture.db', False, 'protected or unresolved path'),
    ("sqlite3 -init /dev/null -readonly {runtime}/data/fixture.db '.backup {scratch}/scratch.db'", False,
     'only as the scratch copy'),
    ("sqlite3 -init /dev/null -readonly file:{runtime}/data/fixture.db?mode=ro '.backup {scratch}/scratch.db'", True, ''),
    ('sqlite3 file:{runtime}/data/fixture.db?mode=ro "select 1"', False, 'genesis db query'),
])
def test_real_role_cli_uses_copied_source_and_never_executes_payload(tmp_path, body, allowed, reason):
    import json
    import os
    import sys

    from tests.test_hooks.test_codex_validator_adapter_native import source_copy

    runtime = source_copy(tmp_path)
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    command = 'cd ' + shlex.quote(str(scratch)) + ' || exit\n' + body.format(runtime=runtime, scratch=scratch)
    payload = {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash',
               'tool_input': {'command': command}, 'cwd': str(scratch)}
    env = dict(os.environ, HOME=str(tmp_path), GENESIS_HOME=str(tmp_path / '.genesis'),
               PYTHONDONTWRITEBYTECODE='1', GENESIS_CC_SESSION='')
    run = subprocess.run([sys.executable, str(runtime / 'scripts/hooks/validator_role_guard.py')],
                         input=json.dumps(payload), capture_output=True, text=True, env=env)
    assert run.returncode == (0 if allowed else 2), run.stderr
    assert not run.stdout and (not run.stderr if allowed else reason in run.stderr)
    assert not (scratch / 'receipt').exists()
    assert not (runtime / 'data').exists()


@pytest.mark.parametrize('producer', [
    'HOME={main}', 'export HOME={main}', 'printf -v HOME {main}', 'printf -vHOME {main}',
    'read HOME', 'mapfile HOME', 'readarray HOME', 'getopts x HOME -x', 'eval "HOME={main}"',
    'declare -n alias=HOME; printf -v alias {main}',
])
@pytest.mark.parametrize('consumer', ['true > ~/README', 'git -C ~ commit'])
def test_all_persistent_home_producers_invalidate_every_home_sensitive_consumer(role, producer, consumer):
    with pytest.raises(role[0].Refused):
        check(role, producer + '; ' + consumer, 'scratch')


@pytest.mark.parametrize('flag', ['--rcfile', '--init-file'])
def test_shell_script_tail_retains_duplicate_option_value_spelling(role, flag):
    with pytest.raises(role[0].Refused):
        check(role, 'bash ' + flag + ' scripts/watchgod scripts/watchgod kill 4101')


@pytest.mark.parametrize('flag', ['--rcfile', '--init-file'])
def test_shell_script_status_uses_the_bound_duplicate_operand(role, flag):
    check(role, 'bash ' + flag + ' scripts/deploy_code_only.sh scripts/deploy_code_only.sh status')


@pytest.mark.parametrize('port', [5000, 6333])
def test_cookie_argument_that_looks_like_get_cannot_hide_a_body(role, port):
    with pytest.raises(role[0].Refused):
        check(role, 'curl -b -G -d fixture=one http://localhost:' + str(port) + '/fixture')


def test_wget_directory_option_value_cannot_supply_a_method(role):
    check(role, 'wget -P --method=POST http://localhost:5000/fixture')


@pytest.mark.parametrize('arguments', ['-T5', '-T 5 --method=GET'])
def test_wget_timeout_is_not_curl_upload(role, arguments):
    check(role, 'wget ' + arguments + ' http://localhost:5000/fixture')


@pytest.mark.parametrize('root_name', ['data', 'state'])
@pytest.mark.parametrize('spelling', ['alias', 'canonical'])
def test_static_store_root_symlinks_still_admit_the_readonly_copy(role, tmp_path, root_name, spelling):
    _, paths = role
    store = tmp_path / 'owned-store'
    store.mkdir()
    alias = paths['main'] / 'data' if root_name == 'data' else paths['home'] / '.genesis'
    alias.symlink_to(store, target_is_directory=True)
    target = (alias if spelling == 'alias' else store) / 'fixture.db'
    check(role, copy_from(shlex.quote('file:' + str(target) + '?mode=ro')))


@pytest.mark.parametrize(('relative', 'denied'), [
    ('fixture.db-wal', True), ('config/fixture.yaml', True),
    ('output/prv-fixture/fixture.db', False),
])
def test_symlinked_state_preserves_sidecar_protection_and_nested_scratch(role, tmp_path, relative, denied):
    module, paths = role
    store = tmp_path / 'owned-state'
    store.mkdir()
    (paths['home'] / '.genesis').symlink_to(store, target_is_directory=True)
    command = 'true > ' + shlex.quote(str(paths['home'] / '.genesis' / relative))
    if denied:
        with pytest.raises(module.Refused):
            check(role, command)
    else:
        check(role, command)


@pytest.mark.parametrize('kind', ['data', 'sidecar', 'codex', 'secret', 'tracked'])
def test_protected_file_symlink_cannot_lose_its_logical_identity(role, tmp_path, kind):
    module, paths = role
    external = tmp_path / 'ordinary.txt'
    external.write_text('retained owned fixture')
    targets = {'data': paths['main'] / 'data/fixture.db',
               'sidecar': paths['home'] / '.genesis/fixture.db-wal',
               'codex': paths['home'] / '.codex/config.toml',
               'secret': paths['scratch'] / 'secrets.env',
               'tracked': paths['main'] / 'README'}
    target = targets[kind]
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()  # This fixture's own README, not a user file.
    target.symlink_to(external)
    command = 'true > ' + shlex.quote(str(target))
    with pytest.raises(module.Refused):
        check(role, command)
    assert external.read_text() == 'retained owned fixture'


def test_ordinary_scratch_symlink_and_protected_readonly_database_remain_allowed(role, tmp_path):
    _, paths = role
    external = tmp_path / 'ordinary.txt'
    external.write_text('retained owned fixture')
    alias = paths['scratch'] / 'alias'
    alias.symlink_to(external)
    check(role, 'true > ' + shlex.quote(str(alias)))
    target = paths['main'] / 'data/fixture.db'
    target.parent.mkdir()
    target.symlink_to(external)
    check(role, copy_from(shlex.quote('file:' + str(target) + '?mode=ro')))
    assert external.read_text() == 'retained owned fixture'


@pytest.mark.parametrize('spelling', ['../scratch/fixture', '{home}/.codex/../tmp/validator/fixture'])
def test_parent_components_preserve_ordinary_scratch_outputs(role, spelling):
    _, paths = role
    (paths['home'] / '.codex').mkdir()
    (paths['home'] / 'tmp/validator').mkdir(parents=True)
    check(role, 'true > ' + spelling)


@pytest.mark.parametrize('root_name', ['data', 'state'])
def test_sqlite_parent_components_can_leave_an_ordinary_protected_directory(role, root_name):
    _, paths = role
    root = paths['main'] / 'data' if root_name == 'data' else paths['home'] / '.genesis'
    root.mkdir()
    check(role, copy_from(shlex.quote('file:' + str(root / '../ordinary.db') + '?mode=ro')))


@pytest.mark.parametrize('client', ['output', 'sqlite'])
def test_symlink_parent_components_keep_the_original_canonical_destination(role, client):
    module, paths = role
    nested = paths['main'] / 'data/nested'
    nested.mkdir(parents=True)
    alias = paths['scratch'] / 'alias'
    alias.symlink_to(nested, target_is_directory=True)
    target = str(alias / '../fixture.db')
    # sqlite3's destination is its one written path, checked like a redirect
    command = 'true > ' + shlex.quote(target) if client == 'output' else backup(target)
    with pytest.raises(module.Refused):
        check(role, command)


def _bare_role_dependencies():
    import ast

    hooks = ROOT / 'scripts/hooks'
    siblings = {p.stem for p in hooks.glob('*.py')}
    names = set()
    for node in ast.parse((hooks / 'validator_role_guard.py').read_text()).body:
        if isinstance(node, ast.ImportFrom) and node.module in siblings:
            names.add(node.module)
        elif isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names if alias.name in siblings)
    assert names
    return sorted(names)


@pytest.mark.parametrize('dependency,fault', [(None, None)] + [
    (name, fault) for name in _bare_role_dependencies() for fault in ('missing', 'crash')
])
def test_actual_adapter_denies_every_role_import_failure(tmp_path, dependency, fault):
    import json
    import os

    from tests.test_hooks.test_codex_validator_adapter_native import source_copy

    runtime = source_copy(tmp_path)
    if dependency:
        target = runtime / 'scripts/hooks' / (dependency + '.py')
        if fault == 'missing':
            target.unlink()
        else:
            target.write_text("raise RuntimeError('fixture-import-failure')\n")
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    command = 'cd ' + shlex.quote(str(scratch)) + ' || exit\nprintf fixture'
    data = {'hook_event_name': 'PreToolUse', 'tool_name': 'Bash',
            'tool_input': {'command': command}, 'cwd': str(scratch)}
    signal = tmp_path / 'fd3'
    result = subprocess.run(['bash', '-c', 'bash "$1" 3>"$2"', 'fixture',
                             str(runtime / 'scripts/hooks/codex-validator-adapter'), str(signal)],
                            input=json.dumps(data), capture_output=True, text=True, timeout=15,
                            env={'PATH': os.defpath, 'HOME': str(tmp_path),
                                 'GENESIS_HOME': str(tmp_path / '.genesis')})
    assert result.returncode == (2 if dependency else 0), result.stderr
    assert signal.read_text() == ('deny\n' if dependency else 'allow\n')
    assert not result.stdout


_LITERAL_HEREDOC_BODIES = [
    "echo \"$( (cat <<" + delimiter + "\n)\nEOF\n)\ngit push scratch\n)\""
    for delimiter in ('EOF', "'EOF'")
]
_LITERAL_HEREDOC_BODIES += ['bash -c ' + shlex.quote(body) for body in _LITERAL_HEREDOC_BODIES[:]]
_LITERAL_HEREDOC_BODIES += ['cat <<EOF\nfixture\nEOF', "printf '%s' '<<'", 'echo $((1<<2))']


@pytest.mark.parametrize('body', _LITERAL_HEREDOC_BODIES)
def test_literal_heredoc_policy_requires_body_files(role, body):
    # Owner-approved literal policy also rejects quoted mentions/arithmetic. No
    # submitted body runs, including when verifying the previously unfenced path.
    with pytest.raises(role[0].Refused, match='body files'):
        check(role, body)


@pytest.mark.parametrize('body', ['cat {scratch}/body.txt', "printf '%s' body-file"])
def test_literal_heredoc_body_file_controls_remain_allowed(role, body):
    check(role, body)


@pytest.mark.parametrize('body', [
    r'echo \#', r'echo a\#b', r"echo It\'s # note", r"printf '%s' '#\'",
    'bash -c ' + shlex.quote(r'echo \#'),
    'echo before # ' + '\\' + '"x"\ngit push\necho after # "',
])
def test_mixed_hash_escape_refuses_before_parser(role, monkeypatch, body):
    parsed = []

    def analyze(command):
        parsed.append(command)
        return [], None

    monkeypatch.setattr(role[0], 'analyze_policy', analyze)
    with pytest.raises(role[0].Refused, match='body files'):
        check(role, body)
    assert parsed == []


@pytest.mark.parametrize('body', ["echo '# note'", r"echo It\'s"])
def test_single_hash_or_escape_controls_remain_allowed(role, body):
    check(role, body)
