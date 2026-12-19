"""Which tmux server saves and restores `_autosave` (ccm_owner)."""
import fcntl
import json
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import ccm_commands
import ccm_core
import ccm_dashboard_lifecycle as lifecycle
import ccm_owner as owner
import ccm_restore as restore
import ccm_snapshot as snapshot
import ccm_snapshot_store as store
from snapshot_fixture import inventory_query

A = owner.Server(4001, 1_000_000, '/sockets/a')
A_AGAIN = owner.Server(4002, 1_000_500, '/sockets/a')
B = owner.Server(4003, 1_000_100, '/sockets/b')
C = owner.Server(4004, 1_000_200, '/sockets/c')


@pytest.fixture
def servers(monkeypatch):
    """The servers that run, and which one this command talks to."""
    state = SimpleNamespace(me=A, running={A.pid: True})
    monkeypatch.setattr(owner, 'current', lambda query=None: state.me)
    monkeypatch.setattr(owner, 'running', lambda server: state.running.get(server.pid, False))
    return state


@pytest.fixture
def owned(servers, monkeypatch, tmp_path):
    """`_autosave` holds alpha, saved by A."""
    monkeypatch.setattr(ccm_core, 'ps_snapshot', lambda: '1 0 1 sh 00:10')
    monkeypatch.setattr(store, '_observed_state', lambda *a: 'IDLE')
    show(monkeypatch, tmp_path, 'alpha')
    assert snapshot.save_outcome('_autosave') == 'saved'
    return servers


def show(monkeypatch, tmp_path, name):
    monkeypatch.setattr(ccm_core, 'tmux_query', inventory_query(f'1\tw\t{name}\t{tmp_path}'))


def saved_names():
    return [p['name'] for p in store.read(store.directory() / '_autosave.json')['projects']]


# ─── Naming a server ───

def test_a_socket_path_may_hold_colons():
    text = '12:34:/sockets/a:b'
    assert owner.parse(text) == owner.Server(12, 34, '/sockets/a:b')
    assert owner.parse(text).key() == text


@pytest.mark.parametrize('text', [None, '', '12', '12:34', '12:34:', 'x:34:/s', '12:y:/s',
                                  '-5:34:/s', '1:34:/s', '12:0:/s', '\u0661\u0662:34:/s'])
def test_anything_else_names_no_server(text):
    assert owner.parse(text) is None


# ─── Whether a server runs ───

@pytest.fixture
def process(monkeypatch):
    """What the process table says about a pid that exists."""
    state = SimpleNamespace(out='Thu Jan  1 00:16:40 1970     tmux\n', code=0)
    monkeypatch.setattr(os, 'kill', lambda pid, sig: None)
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: SimpleNamespace(
        stdout=state.out, returncode=state.code))
    return state


def test_a_tmux_process_started_then_is_running(process):
    assert owner.running(owner.Server(4001, 1000, '/sockets/a')) is True
    process.out = 'Thu Jan  1 00:16:40 1970     tmux: server\n'
    assert owner.running(owner.Server(4001, 1000, '/sockets/a')) is True
    process.out = 'Thu Jan  1 00:16:40 1970     /opt/my tools/tmux\n'
    assert owner.running(owner.Server(4001, 1000, '/sockets/a')) is True


def test_a_reused_pid_is_not_the_server(process):
    assert owner.running(owner.Server(4001, 100000, '/sockets/a')) is False
    process.out = 'Thu Jan  1 00:16:40 1970     editor\n'
    assert owner.running(owner.Server(4001, 1000, '/sockets/a')) is False


def test_an_unreadable_process_table_is_not_an_ended_server(process):
    process.out, process.code = '', 1
    assert owner.running(owner.Server(4001, 1000, '/sockets/a')) is None


def test_a_pid_without_a_process_has_ended(monkeypatch):
    def gone(pid, sig):
        raise ProcessLookupError
    monkeypatch.setattr(os, 'kill', gone)
    assert owner.running(A) is False


# ─── Who may save ───

def recorded():
    """The server the owner record names, None without one."""
    try:
        return owner.parse(json.loads(owner.path().read_text())['server'])
    except FileNotFoundError:
        return None


def contents():
    return {p.name: p.read_bytes() for p in store.directory().iterdir()
            if p.name != '.snapshot-lock'}


def test_the_first_server_to_save_owns_it(owned):
    assert recorded() == A
    assert os.stat(owner.path()).st_mode & 0o777 == 0o600


@pytest.mark.parametrize('sealed', [False, True])
def test_a_server_beside_the_owner_changes_nothing(owned, monkeypatch, tmp_path, sealed):
    if sealed:
        snapshot.cmd_prepare_logout([])
    owned.me = B
    show(monkeypatch, tmp_path, 'beta')
    before = contents()
    assert snapshot.save_outcome('_autosave') == 'elsewhere'
    assert snapshot.save_outcome('_autosave', asked=True) == 'elsewhere'
    for change in (lambda: snapshot.cmd_snapshot_save('_autosave'),
                   lambda: snapshot.cmd_prepare_logout([]),
                   lambda: snapshot.cmd_prepare_logout(['--cancel']),
                   lambda: snapshot.cmd_snapshot_delete('_autosave')):
        with pytest.raises(SystemExit):
            change()
    assert contents() == before


def test_a_named_snapshot_is_saved_and_deleted_from_any_server(owned, monkeypatch, tmp_path):
    owned.me = B
    show(monkeypatch, tmp_path, 'beta')
    assert snapshot.save_outcome('work') == 'saved'
    snapshot.cmd_snapshot_delete('work')
    assert saved_names() == ['alpha']
    assert recorded() == A


def test_the_owner_restarted_on_its_socket_goes_on(owned):
    owned.me, owned.running = A_AGAIN, {}
    assert snapshot.save_outcome('_autosave') == 'unchanged'
    assert recorded() == A_AGAIN


def test_a_socket_taken_from_a_server_that_still_runs_is_not_a_restart(owned):
    owned.me = A_AGAIN
    assert snapshot.save_outcome('_autosave') == 'elsewhere'


def test_a_reused_pid_of_this_server_means_the_owner_ended(owned):
    owned.me = owner.Server(A.pid, A.start_time + 5, A.socket_path)
    assert snapshot.save_outcome('_autosave') == 'unchanged'


def test_a_server_on_another_socket_does_not_inherit(owned, monkeypatch, tmp_path):
    owned.me, owned.running = B, {}
    show(monkeypatch, tmp_path, 'beta')
    assert snapshot.save_outcome('_autosave') == 'elsewhere'
    assert saved_names() == ['alpha']
    # The owner's next start still finds its windows and its record.
    assert owner.standing(A_AGAIN) == owner.FREE


def test_saving_by_hand_takes_what_the_owner_left(owned, monkeypatch, tmp_path):
    owned.me, owned.running = B, {}
    show(monkeypatch, tmp_path, 'beta')
    snapshot.cmd_snapshot_save('_autosave')
    assert saved_names() == ['beta']
    assert recorded() == B


def test_an_owner_that_cannot_be_checked_keeps_it(owned, monkeypatch):
    owned.me = B
    monkeypatch.setattr(owner, 'running', lambda server: None)
    assert snapshot.save_outcome('_autosave', asked=True) == 'elsewhere'


def test_the_owner_is_judged_once_for_one_save(owned, monkeypatch):
    owned.me = A_AGAIN
    answers = [False]
    monkeypatch.setattr(owner, 'running', lambda server: answers.pop())
    assert snapshot.save_outcome('_autosave') == 'unchanged'
    assert recorded() == A_AGAIN


def test_a_save_that_fails_takes_nothing(owned, monkeypatch, tmp_path):
    owned.me, owned.running = A_AGAIN, {}
    show(monkeypatch, tmp_path, 'beta')

    def fail(*args, **kwargs):
        raise OSError('disk full')
    monkeypatch.setattr(store, 'write', fail)
    with pytest.raises(OSError):
        snapshot.save_outcome('_autosave')
    assert recorded() == A


def test_a_server_without_projects_takes_nothing(servers, monkeypatch):
    monkeypatch.setattr(ccm_core, 'ps_snapshot', lambda: '')
    monkeypatch.setattr(ccm_core, 'tmux_query', lambda *a, **k: '')
    assert snapshot.save_outcome('_autosave') == 'empty'
    assert recorded() is None


@pytest.mark.parametrize('text', ['', 'not json', '[]', '{}', '{"version": 1, "server": "x"}',
                                  '{"version": 2, "server": "4001:5:/sockets/a"}'])
def test_a_record_naming_no_server_is_taken_only_when_asked(owned, text):
    owner.path().write_text(text)
    assert snapshot.save_outcome('_autosave') == 'elsewhere'
    assert snapshot.save_outcome('_autosave', asked=True) == 'unchanged'
    assert recorded() == A


def test_an_unreadable_record_is_not_a_missing_one(owned):
    owner.path().unlink()
    owner.path().mkdir()
    assert owner.standing(A) == owner.UNKNOWN


def test_a_server_that_cannot_be_named_saves_nothing(owned):
    owned.me = None
    assert snapshot.save_outcome('_autosave') == 'elsewhere'


@pytest.mark.parametrize('saved', [True, False])
def test_a_name_differing_in_letter_case_is_not_another_snapshot(owned, monkeypatch, tmp_path, saved):
    """Whether the volume tells the two names apart or not."""
    if saved:
        snapshot.cmd_prepare_logout([])
    else:
        snapshot.cmd_snapshot_delete('_autosave')
    before = contents()
    show(monkeypatch, tmp_path, 'beta')
    with pytest.raises(store.SnapshotError, match='letter case'):
        snapshot.save_outcome('_AUTOSAVE')
    with pytest.raises(SystemExit):
        snapshot.cmd_snapshot_delete('_AUTOSAVE')
    assert contents() == before


def test_a_variant_that_cannot_be_told_apart_deletes_nothing(owned, monkeypatch):
    snapshot.cmd_prepare_logout([])
    owned.me = B
    before = contents()

    def fail(*args):
        raise PermissionError('denied')
    monkeypatch.setattr(os.path, 'samefile', fail)
    with pytest.raises(SystemExit):
        snapshot.cmd_snapshot_delete('_AUTOSAVE')
    with pytest.raises(SystemExit):
        snapshot.cmd_snapshot_load('_AUTOSAVE')
    assert contents() == before


@pytest.mark.parametrize('sealed', [False, True])
@pytest.mark.parametrize('name', ['alpha', 'beta'])
def test_stop_all_closes_nothing_beside_the_owner(owned, monkeypatch, tmp_path, capsys, sealed, name):
    if sealed:
        snapshot.cmd_prepare_logout([])
    owned.me = B
    show(monkeypatch, tmp_path, name)
    listing, kills = ccm_core.tmux_query, []

    def query(*args, **kwargs):
        if args[0] == 'kill-window':
            kills.append(args)
            return ''
        return listing(*args, **kwargs)
    monkeypatch.setattr(ccm_core, 'tmux_query', query)
    monkeypatch.setattr(ccm_core, 'get_session', lambda: '0')
    monkeypatch.setattr(ccm_core, 'list_windows_raw', lambda session: 'w')
    with pytest.raises(SystemExit):
        ccm_commands.cmd_stop('--all')
    assert 'Nothing was stopped' in capsys.readouterr().err
    assert kills == []


# ─── Restoring as tmux starts ───

@pytest.fixture
def loads(owned, monkeypatch):
    done = []
    monkeypatch.setattr(snapshot, 'cmd_snapshot_load', lambda name, startup: done.append((name, startup)))
    monkeypatch.setattr(ccm_core, 'tmux_query', lambda *a, **k: '')
    return done


def test_a_second_server_restores_nothing_at_startup(owned, loads, capsys):
    owned.me = B
    snapshot.cmd_auto_restore()
    assert loads == []
    assert owner.REASONS[owner.OTHER] in capsys.readouterr().out
    assert recorded() == A


@pytest.mark.parametrize('me', [A_AGAIN, B])
def test_the_next_login_restores(owned, loads, me):
    owned.me, owned.running = me, {}
    snapshot.cmd_auto_restore()
    assert loads == [('_autosave', True)]


def test_a_first_start_without_a_record_restores(owned, loads):
    owner.path().unlink()
    snapshot.cmd_auto_restore()
    assert loads == [('_autosave', True)]


def test_windows_already_there_are_left_alone(owned, loads, monkeypatch):
    monkeypatch.setattr(ccm_core, 'tmux_query', lambda *a, **k: 'alpha')
    snapshot.cmd_auto_restore()
    assert loads == []


def test_a_failed_listing_is_not_an_empty_server(owned, loads, monkeypatch):
    monkeypatch.setattr(ccm_core, 'tmux_query', lambda *a, **k: None)
    with pytest.raises(SystemExit):
        snapshot.cmd_auto_restore()
    assert loads == []


@pytest.fixture
def begun(owned, monkeypatch):
    """Restores that got as far as their preflight, where each stops."""
    ids = []

    def preflight(data, session, resumed):
        ids.append(resumed['id'])
        raise store.SnapshotError('stop here')
    monkeypatch.setattr(restore, 'preflight', preflight)
    monkeypatch.setattr(restore, '_announce', lambda *a: None)
    monkeypatch.setattr(restore, 'run', lambda *a: '$0')
    monkeypatch.setattr(ccm_core, 'require_session', lambda: '0')
    return ids


@pytest.mark.parametrize('change', ['window', 'owner'])
def test_startup_looks_again_after_waiting_for_another_restore(owned, begun, monkeypatch, change):
    owned.me, owned.running = B, {}
    listing = ['']
    monkeypatch.setattr(ccm_core, 'tmux_query', lambda *a, **k: listing[0])
    acquire = restore._acquire_running

    def waited(name):
        if change == 'window':
            listing[0] = 'alpha'
        else:
            owned.running = {A.pid: True}
        return (*acquire(), {'r1'})
    monkeypatch.setattr(restore, '_acquire_running', lambda: (None, None))
    monkeypatch.setattr(restore, '_wait_for_running', waited)
    restore.load('_autosave', startup=True)
    assert begun == []
    assert not restore.paused()
    assert restore.read_progress()['state'] == 'skipped'


def v1(tmp_path):
    (store.directory() / '_autosave.json').write_text(json.dumps({
        'version': 1, 'name': '_autosave', 'created': '2026-01-01T00:00:00+0000',
        'projects': [{'name': 'alpha', 'dir': str(tmp_path), 'auto_start_claude': False}]}))


@pytest.mark.parametrize('owner_came', [False, True])
def test_startup_looks_again_for_an_older_snapshot_too(owned, monkeypatch, tmp_path, owner_came):
    v1(tmp_path)
    owned.me, owned.running = B, {}
    added = []
    monkeypatch.setattr(ccm_commands, 'cmd_add', lambda *a, **k: added.append(a))
    monkeypatch.setattr(ccm_core, 'tmux_query', lambda *a, **k: '')
    monkeypatch.setattr(ccm_core, 'require_session', lambda: '0')
    monkeypatch.setattr(ccm_core, 'project_exists', lambda *a: False)
    acquire = restore._acquire_running

    def waited(name):
        if owner_came:
            owned.running = {A.pid: True}
        return (*acquire(), {'r1'})
    monkeypatch.setattr(restore, '_acquire_running', lambda: (None, None))
    monkeypatch.setattr(restore, '_wait_for_running', waited)
    snapshot.cmd_auto_restore()
    assert len(added) == (0 if owner_came else 1)


@pytest.fixture
def older(owned, monkeypatch, tmp_path):
    """Loading a v1 `_autosave`; the names of the projects it opens."""
    v1(tmp_path)
    added = []
    monkeypatch.setattr(ccm_commands, 'cmd_add', lambda d, name, **k: added.append(name))
    monkeypatch.setattr(ccm_core, 'require_session', lambda: '0')
    monkeypatch.setattr(ccm_core, 'project_exists', lambda *a: False)
    return added


def test_nothing_saves_while_an_older_snapshot_opens_its_windows(older, monkeypatch):
    held = []

    def add(*args, **kwargs):
        with open(store.directory() / '.snapshot-lock') as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
    monkeypatch.setattr(ccm_commands, 'cmd_add', add)
    snapshot.cmd_snapshot_load('_autosave')
    assert held == [True]


@pytest.mark.parametrize('change', ['deleted', 'replaced'])
def test_an_older_snapshot_changed_before_the_lock_opens_nothing(older, monkeypatch, change):
    acquire = restore._acquire_running

    def meanwhile():
        target = store.directory() / '_autosave.json'
        if change == 'deleted':
            target.unlink()
        else:
            target.write_text(target.read_text().replace('alpha', 'beta'))
        return acquire()
    monkeypatch.setattr(restore, '_acquire_running', meanwhile)
    with pytest.raises(SystemExit):
        snapshot.cmd_snapshot_load('_autosave')
    assert older == []


def test_startup_stops_readably_when_windows_cannot_be_listed(owned, begun, monkeypatch, capsys):
    monkeypatch.setattr(ccm_core, 'tmux_query', lambda *a, **k: None)
    with pytest.raises(SystemExit):
        restore.load('_autosave', startup=True)
    assert 'did not list its windows' in capsys.readouterr().err
    assert begun == []


def test_a_restore_that_creates_nothing_takes_nothing(owned, begun):
    owned.me, owned.running = B, {}
    with pytest.raises(SystemExit):
        restore.load('_autosave')
    assert len(begun) == 1
    assert recorded() == A


# ─── A restore belongs to the server that runs it ───

def job(began, **changes):
    data = {'id': 'x' * 32, 'source': '_autosave', 'version': restore.JOB_VERSION,
            'digest': restore.identity(store.read(store.directory() / '_autosave.json')),
            'windows': {}, 'failed': {}, 'server': began.key(),
            'as_owner': began.socket_path == A.socket_path, **changes}
    restore.save_job({k: v for k, v in data.items() if v is not None})


@pytest.mark.parametrize('alive,reason', [(True, 'continue or finish it there'),
                                          (None, 'could not be checked')])
def test_a_restore_that_may_go_on_elsewhere_is_left_alone(owned, capsys, alive, reason):
    job(A)
    owned.me, owned.running = B, {A.pid: alive}
    before = contents()
    with pytest.raises(SystemExit):
        restore.load('_autosave')
    assert reason in capsys.readouterr().err
    with pytest.raises(store.SnapshotError, match=reason):
        restore.finish(lambda plan: True)
    after = contents()
    for name in (restore.PROGRESS, restore.RUNNING):
        after.pop(name, None)
    assert after == before


@pytest.mark.parametrize('begun_before', [False, True])
def test_a_server_that_cannot_be_named_begins_no_restore(owned, begun, begun_before):
    if begun_before:
        job(A)
    owned.me = None
    before = contents()
    with pytest.raises(store.SnapshotError, match='could not be identified'):
        restore.finish(lambda plan: True)
    with pytest.raises(SystemExit):
        restore.load('_autosave')
    assert begun == []
    assert contents() == before


@pytest.fixture
def finishing(owned, monkeypatch, tmp_path):
    """`finish` with no window marks of its own to remove."""
    show(monkeypatch, tmp_path, 'beta')
    monkeypatch.setattr(restore, '_release_marks', lambda *a: None)
    monkeypatch.setattr(restore, '_settle_published_sizes', lambda *a: None)
    monkeypatch.setattr(restore, '_sizes_left_fixed', lambda *a: [])
    monkeypatch.setattr(restore, 'windows', lambda: [])
    return owned


def test_a_job_from_before_servers_were_recorded_goes_on(finishing):
    job(A, server=None, windows={'0': {'window': '@1'}})
    assert restore.finish_plan(A_AGAIN)['job']['windows'] == {'0': {'window': '@1'}}


def test_finishing_beside_the_owner_leaves_autosave(finishing):
    job(B)
    finishing.me = B
    assert restore.finish(lambda plan: True)['autosave'] == 'elsewhere'
    assert saved_names() == ['alpha']
    assert recorded() == A


@pytest.mark.parametrize('stage', ['archive', 'save', 'release'])
def test_finishing_for_an_ended_server_asks_again(finishing, stage):
    job(A, finishing={'stage': stage, 'dropped': [], 'archive': '_autosave-held-back-xxxxxxxx'},
        windows={'0': {'window': '@1', 'publish': 'done'}})
    if stage != 'archive':
        os.replace(store.directory() / '_autosave.json',
                   store.directory() / '_autosave-held-back-xxxxxxxx.json')
    if stage == 'release':  # the ended server had saved its windows
        with store.locked():
            store.write('_autosave', store.collect('_autosave'))
    finishing.me, finishing.running = A_AGAIN, {}
    asked = []
    with pytest.raises(store.SnapshotError, match='Cancelled'):
        restore.finish(lambda plan: asked.append(plan) or False)
    assert asked[0]['dropped'] == ['alpha']
    assert asked[0]['job']['windows'] == {}
    assert json.loads(restore.job_path().read_text())['server'] == A.key()

    restore.finish(lambda plan: True)
    assert saved_names() == ['beta']
    kept = store.read(store.directory() / '_autosave-held-back-xxxxxxxx.json')
    assert [p['name'] for p in kept['projects']] == ['alpha']
    assert recorded() == A_AGAIN


def test_finishing_after_asking_again_survives_another_stop(finishing, monkeypatch):
    job(A, finishing={'stage': 'release', 'dropped': [], 'archive': '_autosave-held-back-xxxxxxxx'})
    os.replace(store.directory() / '_autosave.json',
               store.directory() / '_autosave-held-back-xxxxxxxx.json')
    with store.locked():
        store.write('_autosave', store.collect('_autosave'))
    finishing.me, finishing.running = A_AGAIN, {}
    write = store.write

    def stop(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(store, 'write', stop)
    with pytest.raises(KeyboardInterrupt):
        restore.finish(lambda plan: True)
    monkeypatch.setattr(store, 'write', write)

    def again(plan):
        raise AssertionError('asked twice in one server')
    assert restore.finish(again)['dropped'] == ['alpha']
    assert saved_names() == ['beta']
    kept = store.read(store.directory() / '_autosave-held-back-xxxxxxxx.json')
    assert [p['name'] for p in kept['projects']] == ['alpha']


def test_waiting_for_another_servers_restore_is_not_having_restored(owned):
    restore._publish({'run': 'r1', 'source': '_autosave', 'state': 'done', 'server': A.key()})
    assert restore.seen_result('_autosave', {'r1'}, A) is True
    assert restore.seen_result('_autosave', {'r1'}, B) is False
    assert restore.seen_result('_autosave', {'r1'}, None) is False


def test_the_dashboard_says_the_restore_is_elsewhere(owned, monkeypatch):
    job(A)
    line, source = lifecycle.restore_status(lambda *a: '')
    assert 'Menu' in line and source == '_autosave'
    owned.me = B
    line, source = lifecycle.restore_status(lambda *a: '')
    assert 'another tmux server' in line and source is None
    owned.running = {A.pid: None}
    line, source = lifecycle.restore_status(lambda *a: '')
    assert 'could not be checked' in line and source is None
    restore._publish({'run': 'r1', 'source': '_autosave', 'state': 'running', 'server': A.key(),
                      'total': 2, 'done': 1, 'current': 'alpha'})
    monkeypatch.setattr(restore, 'holder', lambda: 'r1')
    line, source = lifecycle.restore_status(lambda *a: '')
    assert 'Another tmux server' in line and 'alpha' not in line and source is None


def test_the_dashboard_shows_no_restore_that_ended_with_another_server(owned):
    job(B)
    restore._publish({'run': 'r1', 'source': '_autosave', 'state': 'stopped', 'error': 'lost',
                      'server': B.key(), 'file_digest': restore._file_digest('_autosave')})
    assert lifecycle.restore_status(lambda *a: '') == ('', None)
    # A start that failed on this socket is still told.
    restore.job_path().unlink()
    owned.me = B._replace(pid=4005, start_time=B.start_time + 9)
    assert 'lost' in lifecycle.restore_status(lambda *a: '')[0]


def test_a_restore_its_server_took_along_does_not_stop_the_owner(owned, monkeypatch, tmp_path):
    job(B)
    show(monkeypatch, tmp_path, 'gamma')
    owned.running[B.pid] = True
    assert snapshot.save_outcome('_autosave') == 'paused'
    owned.running.pop(B.pid)
    assert snapshot.save_outcome('_autosave') == 'saved'
    assert saved_names() == ['gamma']
    assert not restore.paused()


@pytest.mark.parametrize('act', [
    lambda: snapshot.save_outcome('work'),
    lambda: snapshot.save_outcome('_autosave'),                    # nothing to save
    lambda: snapshot.cmd_prepare_logout(['--cancel']),
])
def test_only_a_saved_autosave_drops_the_record(owned, monkeypatch, act):
    job(B)
    monkeypatch.setattr(ccm_core, 'tmux_query', lambda *a, **k: '')
    act()
    assert restore.paused()


def test_a_restore_that_may_still_matter_holds_saving_back(owned, monkeypatch):
    job(A)                                                          # this server's own
    assert snapshot.save_outcome('_autosave') == 'paused'
    job(B, finishing={'stage': 'save', 'dropped': [], 'archive': None})
    assert snapshot.save_outcome('_autosave') == 'paused'
    job(B)
    monkeypatch.setattr(owner, 'running', lambda server: None)
    assert snapshot.save_outcome('_autosave') == 'paused'


def test_the_owners_own_unfinished_restore_outlives_its_restart(owned):
    """A few windows opened after the restart must not replace the
    checkpoint the restore was working through."""
    job(A)
    owned.me, owned.running = A_AGAIN, {}
    for asked in (False, True):
        assert snapshot.save_outcome('_autosave', asked=asked) == 'paused'
    with pytest.raises(SystemExit):
        snapshot.cmd_prepare_logout([])
    assert restore.paused()


@pytest.fixture
def left_by_b(owned):
    """B ended while it restored `work`; the owner has restarted since."""
    assert snapshot.save_outcome('work') == 'saved'
    work = store.read(store.directory() / 'work.json')
    job(B, source='work', digest=restore.identity(work))
    owned.me, owned.running = A_AGAIN, {}


def test_the_owner_goes_on_after_a_restart_despite_anothers_restore(left_by_b, begun):
    with pytest.raises(SystemExit):
        restore.load('_autosave')
    assert len(begun) == 1                            # it got to its preflight
    assert snapshot.save_outcome('_autosave') == 'unchanged'
    assert not restore.paused()


def test_deleting_the_snapshot_of_an_ended_restore_drops_its_record(left_by_b):
    snapshot.cmd_snapshot_delete('work')
    assert not restore.paused()


def test_deleting_another_snapshot_keeps_the_record(left_by_b):
    assert snapshot.save_outcome('other') == 'saved'
    snapshot.cmd_snapshot_delete('other')
    assert restore.paused()


def test_a_job_that_does_not_say_how_it_began_holds_saving_back(owned):
    job(B, as_owner=None)
    assert snapshot.save_outcome('_autosave') == 'paused'


@pytest.mark.parametrize('taken', [False, True])
def test_a_takeover_that_stops_part_way_keeps_the_checkpoint(owned, begun, monkeypatch, tmp_path, taken):
    """B goes on with the restore A left, and stops as it takes over."""
    job(A)
    owned.me, owned.running = B, {}
    monkeypatch.setattr(restore, 'preflight', lambda *a: ({}, {}))
    monkeypatch.setattr(restore, 'shell_command', lambda session: 'sh')
    take = owner.take

    def stop(*args):
        if taken:
            take(*args)
        raise OSError('disk full')
    monkeypatch.setattr(owner, 'take', stop)
    with pytest.raises(SystemExit):
        restore.load('_autosave')
    monkeypatch.setattr(owner, 'take', take)
    assert json.loads(restore.job_path().read_text())['server'] == B.key()

    owned.me = A_AGAIN
    show(monkeypatch, tmp_path, 'beta')
    assert snapshot.save_outcome('_autosave') == 'paused'
    assert saved_names() == ['alpha']


def test_a_restore_beside_the_owner_says_so(owned, begun, monkeypatch):
    owned.me = B
    monkeypatch.setattr(restore, 'preflight', lambda *a: ({}, {}))
    monkeypatch.setattr(restore, 'shell_command', lambda session: 'sh')
    monkeypatch.setattr(restore, '_create', Mock(side_effect=OSError('stop here')))
    with pytest.raises(SystemExit):
        restore.load('_autosave')
    assert json.loads(restore.job_path().read_text())['as_owner'] is False
    assert recorded() == A


@pytest.mark.parametrize('earlier', ['unchecked', 'unsigned'])
def test_going_on_with_the_owners_restore_keeps_it_protected(
        owned, begun, monkeypatch, tmp_path, earlier):
    """B may not save, and still goes on with a restore the owner began."""
    monkeypatch.setattr(restore, 'preflight', lambda *a: ({}, {}))
    monkeypatch.setattr(restore, 'shell_command', lambda session: 'sh')
    monkeypatch.setattr(restore, '_create', Mock(side_effect=OSError('stop here')))
    owned.me = B
    if earlier == 'unchecked':  # A ends between the two looks at it
        job(A)
        answers = [None, False]
        with monkeypatch.context() as m:
            m.setattr(owner, 'running', lambda server: answers.pop(0))
            with pytest.raises(SystemExit):
                restore.load('_autosave')
        assert answers == []
    else:                       # from before servers were recorded
        job(A, server=None, as_owner=None)
        with pytest.raises(SystemExit):
            restore.load('_autosave')
    assert json.loads(restore.job_path().read_text())['server'] == B.key()

    owned.me, owned.running = A_AGAIN, {}
    show(monkeypatch, tmp_path, 'beta')
    before = contents()
    assert snapshot.save_outcome('_autosave') == 'paused'
    assert contents() == before


def test_a_save_whose_record_fails_is_completed_by_the_next(owned, monkeypatch, tmp_path):
    owned.me, owned.running = B, {}
    show(monkeypatch, tmp_path, 'beta')
    take = owner.take
    monkeypatch.setattr(owner, 'take', Mock(side_effect=OSError('disk full')))
    with pytest.raises(SystemExit):
        snapshot.cmd_snapshot_save('_autosave')
    monkeypatch.setattr(owner, 'take', take)
    snapshot.cmd_snapshot_save('_autosave')
    assert saved_names() == ['beta']
    assert recorded() == B


def test_restoring_again_starts_over_after_the_server_ended(owned, begun):
    job(A)
    for me in (A, A_AGAIN):
        owned.me, owned.running = me, {}
        with pytest.raises(SystemExit):
            restore.load('_autosave')
    assert begun[0] == 'x' * 32
    assert begun[1] != 'x' * 32


def test_another_snapshot_does_not_replace_an_unfinished_restore(owned, begun, capsys):
    assert snapshot.save_outcome('work') == 'saved'
    job(A)
    owned.me, owned.running = A_AGAIN, {}
    with pytest.raises(SystemExit):
        restore.load('work')
    assert begun == []
    assert 'Another restore is incomplete' in capsys.readouterr().err


def test_doctor_names_why_this_server_is_not_autosaved(owned):
    assert not any('not autosaved' in text for _, text in snapshot.snapshot_diagnostics())
    owned.me = B
    assert (True, f'not autosaved from this tmux server: {owner.REASONS[owner.OTHER]}') \
        in snapshot.snapshot_diagnostics()


@pytest.mark.parametrize('save', [
    lambda: snapshot.save_outcome('_autosave'),
    lambda: snapshot.cmd_prepare_logout(['--yes'])])
def test_the_owner_is_recorded_before_the_snapshot_is_written(owned, monkeypatch, save):
    """A save cut off after the snapshot must not leave it to be taken
    by another server."""
    owner.path().unlink()
    seen = []
    monkeypatch.setattr(store, 'write', lambda *a, **k: seen.append(recorded()) or True)
    save()
    assert seen == [A]


def test_a_first_save_that_fails_leaves_no_owner(owned, monkeypatch):
    owner.path().unlink()
    monkeypatch.setattr(store, 'write', Mock(side_effect=OSError('disk full')))
    with pytest.raises(OSError):
        snapshot.save_outcome('_autosave')
    assert recorded() is None


@pytest.mark.parametrize('error', [OSError, KeyboardInterrupt])
def test_a_snapshot_that_stays_written_keeps_its_owner(owned, monkeypatch, tmp_path, error):
    """Cut off after the snapshot was replaced, whatever it says."""
    owner.path().unlink()
    show(monkeypatch, tmp_path, 'beta')
    write = store.write

    def cut_off(*args, **kwargs):
        write(*args, **kwargs)
        raise error
    monkeypatch.setattr(store, 'write', cut_off)
    with pytest.raises(error):
        snapshot.save_outcome('_autosave')
    assert saved_names() == ['beta']
    assert recorded() == A
