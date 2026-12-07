"""Activity identity, bounded transcript reads, and ambiguous Stop recovery."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import ccm_activity
import ccm_agentview
import ccm_core
import ccm_detection
import ccm_jsonl
import ccm_rules
from ccm_constants import JSONL_AFTER_REPLY_SUMMARY, JSONL_USER_PENDING
from conftest import iso_ts

SOURCE = '11111111-1111-4111-8111-111111111111'
TARGET = '22222222-2222-4222-8222-222222222222'
SHORT = TARGET[:8]
NOW = 1700001000


def record(kind='assistant', stop='end_turn', ts=NOW - 100):
    return {'type': kind, 'timestamp': iso_ts(ts),
            'message': {'stop_reason': stop, 'content': 'synthetic'}}


def write_lines(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(r) + '\n' for r in records))
    return path


@pytest.fixture
def pane(tmp_path, monkeypatch):
    project = str(tmp_path / 'work')
    projects = tmp_path / 'projects'
    sessions = tmp_path / 'sessions'
    hooks = tmp_path / 'hooks'
    hooks.mkdir()
    sessions.mkdir()
    monkeypatch.setattr(ccm_jsonl, 'CLAUDE_PROJECTS_DIR', str(projects))
    monkeypatch.setattr(ccm_jsonl, 'CLAUDE_SESSIONS_DIR', str(sessions))
    monkeypatch.setattr(ccm_core, 'CCM_HOOK_DIR', str(hooks))
    monkeypatch.setattr(ccm_agentview, 'DAEMON_ROSTER_PATH', str(tmp_path / 'roster.json'))
    monkeypatch.setattr(ccm_agentview, 'JOBS_DIR', str(tmp_path / 'jobs'))
    monkeypatch.delenv('CLAUDE_CONFIG_DIR', raising=False)
    monkeypatch.setattr(ccm_detection, 'detect_window_raw', lambda *a, **k: 'IDLE')
    monkeypatch.setattr(ccm_detection, 'read_work_clock', lambda *a, **k: None)
    monkeypatch.setattr(ccm_detection, 'find_claude_pid', lambda *a: '42')
    monkeypatch.setattr(ccm_core, 'find_process_age', lambda *a: 1000)
    monkeypatch.setattr(ccm_detection.time, 'time', lambda: NOW)
    tmux = Mock(return_value='')
    monkeypatch.setattr(ccm_core, 'tmux_cmd', tmux)
    info = {'sessionId': SOURCE, 'cwd': project, 'kind': 'interactive',
            'startedAt': (NOW - 1000) * 1000, 'parkedJobId': SHORT}
    registration = sessions / '42.json'
    registration.write_text(json.dumps(info))
    roster = tmp_path / 'roster.json'
    roster.write_text(json.dumps({'workers': {SHORT: {'sessionId': TARGET, 'cwd': project}}}))
    transcript_dir = projects / ccm_jsonl._project_slug(project)
    source = write_lines(transcript_dir / (SOURCE + '.jsonl'), [record()])
    target = write_lines(transcript_dir / (TARGET + '.jsonl'), [record(stop='tool_use')])
    write_lines(hooks / (SOURCE + '.events.jsonl'), [{'type': 'stop', 'ts': NOW - 100}])
    write_lines(hooks / (TARGET + '.events.jsonl'), [{'type': 'permit_req', 'ts': NOW - 90}])
    (hooks / TARGET).write_text(f'{NOW - 90} PERMIT\n')

    def context():
        return ccm_detection.build_detection_context(
            'test:1', project, 'BUSY', [('test:1', '40', '%1', 'claude', '1', '48')],
            [], '999', cached_session_id=SOURCE)

    return SimpleNamespace(**locals())


def test_parked_routes_events_transcript_and_cache_to_target(pane):
    ctx = pane.context()
    assert ctx.session_id == TARGET
    assert ctx.jsonl_last_stop_reason == 'tool_use'
    assert ctx.hook_state == 'PERMIT'
    assert ccm_detection.resolve_state_from_context(ctx, pane.project)[0] == 'PERMIT'
    pane.tmux.assert_any_call('set-option', '-w', '-t', 'test:1', '@ccm_session_id', TARGET)


def test_registration_read_once(pane, monkeypatch):
    reader = Mock(wraps=ccm_agentview.read_registry_record)
    monkeypatch.setattr(ccm_agentview, 'read_registry_record', reader)
    pane.context()
    reader.assert_called_once_with('42')


@pytest.mark.parametrize('mode', ['missing', 'malformed', 'conflict', 'bad_short', 'wrong_prefix', 'custom_home'])
def test_unresolved_parked_never_uses_old_terminal(pane, monkeypatch, mode):
    if mode == 'missing':
        pane.roster.unlink()
    elif mode == 'malformed':
        pane.roster.write_text('{')
    elif mode == 'conflict':
        job = pane.tmp_path / 'jobs' / SHORT / 'state.json'
        job.parent.mkdir(parents=True)
        job.write_text(json.dumps({'sessionId': SOURCE}))
    elif mode == 'bad_short':
        pane.info['parkedJobId'] = '../elsewhere'
        pane.registration.write_text(json.dumps(pane.info))
    elif mode == 'wrong_prefix':
        pane.roster.write_text(json.dumps({'workers': {SHORT: {'sessionId': SOURCE}}}))
    else:
        monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(pane.tmp_path / 'other'))
    ctx = pane.context()
    assert ctx.session_id is None
    assert ctx.jsonl_age == -1
    assert ctx.hook_state == ''
    assert ccm_detection.resolve_state_from_context(ctx, pane.project)[0] == 'BUSY'
    pane.tmux.assert_any_call('set-option', '-w', '-t', 'test:1', '-u', '@ccm_session_id')


def test_unresolved_still_honours_visible_permit(pane, monkeypatch):
    pane.roster.unlink()
    monkeypatch.setattr(ccm_detection, 'detect_window_raw', lambda *a, **k: 'PERMIT')
    assert ccm_detection.resolve_state_from_context(pane.context(), pane.project)[0] == 'PERMIT'


def test_saved_job_resolves_identity_without_claiming_liveness(pane):
    pane.roster.unlink()
    job = pane.tmp_path / 'jobs' / SHORT / 'state.json'
    job.parent.mkdir(parents=True)
    job.write_text(json.dumps({'sessionId': TARGET, 'cwd': pane.project, 'state': 'stopped'}))
    assert pane.context().session_id == TARGET


def test_unpark_returns_to_own_session(pane):
    assert pane.context().session_id == TARGET
    del pane.info['parkedJobId']
    pane.registration.write_text(json.dumps(pane.info))
    ctx = pane.context()
    assert ctx.session_id == SOURCE
    assert ccm_detection.resolve_state_from_context(ctx, pane.project)[0] == 'IDLE'


def test_target_missing_transcript_does_not_borrow_source(pane):
    pane.target.unlink()
    ctx = pane.context()
    assert ctx.jsonl_last_stop_reason is None
    assert ccm_detection.resolve_state_from_context(ctx, pane.project)[0] == 'PERMIT'


def test_target_stop_and_housekeeping_reaches_idle(pane):
    write_lines(pane.target, [record(), {'type': 'attachment', 'data': 'x' * 170000}])
    write_lines(pane.hooks / (TARGET + '.events.jsonl'), [{'type': 'stop', 'ts': NOW - 90}])
    (pane.hooks / TARGET).unlink()
    ctx = pane.context()
    assert ctx.session_id == TARGET
    assert ctx.jsonl_last_stop_reason == 'end_turn'
    assert ccm_detection.resolve_state_from_context(ctx, pane.project)[0] == 'IDLE'


@pytest.mark.parametrize('sid', [TARGET, ''])
def test_fast_known_identity_never_borrows_newest(pane, sid):
    pane.target.unlink()
    ctx = ccm_rules.build_fast_context('BUSY', pane.project, session_id=sid)
    assert ctx.jsonl_last_stop_reason is None


def test_connected_window_has_no_launch_warning(pane, monkeypatch):
    blocker = Mock(side_effect=AssertionError('running panes have no launch'))
    monkeypatch.setattr(ccm_agentview, 'continue_blocker', blocker)
    for state in ('BUSY', 'IDLE', 'PERMIT'):
        p = SimpleNamespace(state=state, dir=pane.project, win_target='test:1')
        assert ccm_agentview.continue_blockers([p]) == {}
    blocker.assert_not_called()


@pytest.mark.parametrize('kind,size', [('attachment', 170000), ('file-history-snapshot', 65000),
                                     ('cost-state', 41000)])
def test_large_housekeeping_keeps_terminal(tmp_path, kind, size):
    path = write_lines(tmp_path / 'tail.jsonl', [record('user', ts=NOW - 110), record(),
                       {'type': kind, 'data': 'x' * size}])
    assert ccm_jsonl._parse_jsonl_tail(str(path), 1, path.stat().st_size) == (NOW - 100, 'end_turn', None, None, '')


def test_large_new_prompt_is_not_skipped(tmp_path):
    prompt = record('user', ts=NOW)
    prompt['message']['content'] = 'x' * 170000
    path = write_lines(tmp_path / 'tail.jsonl', [record(), prompt])
    assert ccm_jsonl._parse_jsonl_tail(str(path), 1, path.stat().st_size) == (NOW, JSONL_USER_PENDING, None, None, '')


def test_reverse_read_budget_and_no_partial_record(tmp_path, monkeypatch):
    path = write_lines(tmp_path / 'tail.jsonl', [record(), {'type': 'attachment', 'data': 'x' * 2000000}])
    opened = []
    real_open = open

    class Reader:
        def __init__(self):
            self.f = real_open(path, 'rb')
            self.total = 0
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.f.close()
        def seek(self, *args):
            return self.f.seek(*args)
        def tell(self):
            return self.f.tell()
        def read(self, size=-1):
            assert 0 <= size <= 32768
            data = self.f.read(size)
            self.total += len(data)
            return data

    def tracked(*args, **kwargs):
        reader = Reader()
        opened.append(reader)
        return reader
    # `open` is the builtin; the module has no such attribute to replace.
    monkeypatch.setattr(ccm_jsonl, 'open', tracked, raising=False)
    assert ccm_jsonl._parse_jsonl_tail(str(path), 1, path.stat().st_size) == (None, None, None, None, '')
    assert opened[0].total == 1024 * 1024
    assert ccm_jsonl._parse_jsonl_tail(str(path), 1, path.stat().st_size) == (None, None, None, None, '')
    assert len(opened) == 1


@pytest.mark.parametrize('padding', [32700, 32768, 32800, 65536])
def test_block_boundaries_and_utf8(tmp_path, padding):
    path = write_lines(tmp_path / 'tail.jsonl', [record('user', ts=NOW - 110), record(),
                                              {'type': 'attachment', 'data': '界' * padding}])
    assert ccm_jsonl._parse_jsonl_tail(str(path), 1, path.stat().st_size)[1] == 'end_turn'


@pytest.mark.parametrize('stop', [None, '', 'unknown'])
@pytest.mark.parametrize('age', [-1, 61, 1000])
def test_ambiguous_stop_releases_after_quiet_window(stop, age):
    assert ccm_activity.derive_state_from_events(
        [{'ts': NOW - 61, 'type': 'stop'}], stop, True, 1000,
        raw='IDLE', jsonl_age=age, now=NOW) is None


@pytest.mark.parametrize('stop', ['tool_use', JSONL_USER_PENDING])
def test_known_in_progress_stop_is_not_released(stop):
    assert ccm_activity.derive_state_from_events(
        [{'ts': NOW - 10000, 'type': 'stop'}], stop, True, 1000,
        raw='IDLE', jsonl_age=10000, now=NOW) == 'BUSY'


@pytest.mark.parametrize('event_age,jsonl_age,raw', [
    (60, -1, 'IDLE'), (1, 1000, 'IDLE'), (61, 60, 'IDLE'),
    (-1, 1000, 'IDLE'), (100, -1, 'BUSY'), (100, -1, 'PERMIT'),
])
def test_ambiguous_stop_preserves_recent_or_visible_work(event_age, jsonl_age, raw):
    assert ccm_activity.derive_state_from_events(
        [{'ts': NOW - event_age, 'type': 'stop'}], None, True, 1000,
        raw=raw, jsonl_age=jsonl_age, now=NOW) == ('PERMIT' if raw == 'PERMIT' else 'BUSY')


def test_housekeeping_line_limit(tmp_path):
    path = write_lines(tmp_path / 'tail.jsonl', [record()] +
                       [{'type': 'cost-state'}] * 201)
    assert ccm_jsonl._parse_jsonl_tail(str(path), 1, path.stat().st_size) == (None, None, None, None, '')


def test_fresh_assistant_stops_before_old_large_history(tmp_path, monkeypatch):
    path = write_lines(tmp_path / 'tail.jsonl', [
        {'type': 'attachment', 'data': 'x' * 2000000}, record()])
    reader = ccm_jsonl._reverse_tail_lines
    seen = []

    def tracked(path):
        for line in reader(path):
            seen.append(len(line))
            yield line
    monkeypatch.setattr(ccm_jsonl, '_reverse_tail_lines', tracked)
    assert ccm_jsonl._parse_jsonl_tail(str(path), 1, path.stat().st_size)[1] == 'end_turn'
    assert len(seen) <= 2


def test_nanosecond_cache_key_detects_same_size_rewrite(pane):
    import os
    write_lines(pane.target, [record(stop='tool_use')])
    os.utime(pane.target, ns=(NOW * 10**9, NOW * 10**9 + 1))
    assert ccm_jsonl.read_jsonl_tail_info_for_session(pane.project, TARGET)[1] == 'tool_use'
    write_lines(pane.target, [record(stop='end_turn')])
    os.utime(pane.target, ns=(NOW * 10**9, NOW * 10**9 + 2))
    assert ccm_jsonl.read_jsonl_tail_info_for_session(pane.project, TARGET)[1] == 'end_turn'


def test_pid_reuse_does_not_resolve_parked_mapping(pane, monkeypatch):
    pane.info['startedAt'] = (NOW - 5000) * 1000
    pane.registration.write_text(json.dumps(pane.info))
    resolver = Mock(wraps=ccm_agentview.resolve_pane_session)
    monkeypatch.setattr(ccm_agentview, 'resolve_pane_session', resolver)
    assert pane.context().session_id is None
    resolver.assert_called_once_with(None)


def test_ambiguous_stop_without_event_timestamp_stays_busy():
    assert ccm_activity.derive_state_from_events(
        [{'type': 'stop'}], None, True, 1000,
        raw='IDLE', jsonl_age=10000, now=NOW) == 'BUSY'


def test_subagent_activity_reaches_the_context(pane):
    write_lines(pane.hooks / (TARGET + '.events.jsonl'),
                [{'type': 'stop', 'ts': NOW - 100}])
    (pane.hooks / (TARGET + '.agent-activity')).write_text(f'{NOW - 5}\n')
    assert pane.context().agent_ts == NOW - 5


def test_reported_background_work_reaches_the_context(pane):
    write_lines(pane.hooks / (TARGET + '.events.jsonl'),
                [{'type': 'stop', 'ts': NOW - 100}])
    assert not pane.context().background_work
    write_lines(pane.hooks / (TARGET + '.events.jsonl'),
                [{'type': 'stop', 'ts': NOW - 100, 'bg': 1}])
    assert pane.context().background_work


def test_the_kept_stop_count_reaches_the_context(pane):
    """A turn interrupted with Esc can push the reporting Stop out of
    the tail the context reads."""
    write_lines(pane.hooks / (TARGET + '.events.jsonl'),
                [{'type': 'stop', 'ts': NOW - 100, 'bg': 1}]
                + [{'type': 'pretool', 'ts': NOW - 99 + i} for i in range(25)])
    assert not pane.context().background_work
    (pane.hooks / (TARGET + '.stop-bg')).write_text('1\n')
    assert pane.context().background_work


def test_subagent_activity_alone_is_not_background_work(pane):
    """Claude Code 2.1.300 sends a SubagentStop after an ordinary
    turn; a subagent's hook time after the Stop is not background
    work."""
    write_lines(pane.hooks / (TARGET + '.events.jsonl'),
                [{'type': 'stop', 'ts': NOW - 100}])
    (pane.hooks / (TARGET + '.agent-activity')).write_text(f'{NOW - 98}\n')
    assert not pane.context().background_work


def test_an_open_subagent_request_reaches_the_context(pane):
    write_lines(pane.hooks / (TARGET + '.events.jsonl'),
                [{'type': 'stop', 'ts': NOW - 100}])
    assert pane.context().agent_permit_ts == 0
    (pane.hooks / (TARGET + '.agent-permit.a1')).write_text(f'{NOW - 5} PERMIT Bash')
    assert pane.context().agent_permit_ts == NOW - 5


# ─── The end of a manual compaction ───

SUMMARY = {'type': 'user', 'isCompactSummary': True, 'timestamp': iso_ts(NOW - 2),
           'message': {'content': 'This session is being continued.'}}
DEQUEUE = {'type': 'queue-operation', 'operation': 'dequeue', 'timestamp': iso_ts(NOW - 1)}
INTERRUPT = {'type': 'user', 'timestamp': iso_ts(NOW - 1),
             'message': {'content': '[Request interrupted by user]'}}
UNTIMED_END = {'type': 'assistant', 'message': {'stop_reason': 'end_turn', 'content': 'x'}}


def _compacted_transcript(tmp_path, *after):
    """The records a manual /compact leaves after a finished turn: the
    boundary, the summary, and the command's own records."""
    return write_lines(tmp_path / 'compact.jsonl', [
        record('user', ts=NOW - 40),
        record(ts=NOW - 35),
        {'type': 'system', 'subtype': 'compact_boundary', 'timestamp': iso_ts(NOW - 2)},
        SUMMARY,
        {'type': 'user', 'isMeta': True, 'timestamp': iso_ts(NOW - 14),
         'message': {'content': '<local-command-caveat>x</local-command-caveat>'}},
        {'type': 'user', 'timestamp': iso_ts(NOW - 14),
         'message': {'content': '<command-name>/compact</command-name>'}},
        {'type': 'user', 'timestamp': iso_ts(NOW - 2),
         'message': {'content': '<local-command-stdout>Compacted</local-command-stdout>'}},
        *after,
    ])


def _parse(path):
    return ccm_jsonl._parse_jsonl_tail(str(path), 1, path.stat().st_size)


COMPACTED = [{'ts': NOW - 40, 'type': 'prompt'}, {'ts': NOW - 35, 'type': 'stop'},
             {'ts': NOW - 14, 'type': 'compact'}, {'ts': NOW - 2, 'type': 'compacted'}]


def _derive(events, parsed, raw='IDLE', now=NOW):
    real_ts, stop, interrupt_ts, _, after = parsed
    return ccm_activity.derive_state_from_events(
        events, stop, True, 1000, raw=raw,
        jsonl_age=now - real_ts if real_ts else -1, now=now,
        interrupt_age=now - interrupt_ts if interrupt_ts else -1, after_reply=after)


def _fast(monkeypatch, path, events, event_log='on'):
    def read(d, sid, after_reply_out=None, **kw):
        real_ts, stop, _, _, after = _parse(path)
        if after_reply_out is not None and after:
            after_reply_out.append(after)
        return NOW - real_ts, stop
    monkeypatch.setattr(ccm_jsonl, 'read_jsonl_tail_info_for_session', read)
    monkeypatch.setattr('ccm_signals.read_hook_signal', lambda *a, **k: None)
    monkeypatch.setattr('ccm_signals.read_events_tail', lambda *a, **k: tuple(events))
    monkeypatch.setenv('CCM_USE_EVENT_LOG', event_log)
    return ccm_rules.evaluate_fast('IDLE', '/p/q', now=NOW, session_id=TARGET)


def test_manual_compaction_end_with_nothing_after_is_idle(tmp_path):
    parsed = _parse(_compacted_transcript(tmp_path))
    assert parsed[1] == JSONL_USER_PENDING
    assert parsed[4] == JSONL_AFTER_REPLY_SUMMARY
    assert _derive(COMPACTED, parsed) == 'IDLE'


def test_manual_compaction_end_with_work_on_screen_stays_busy(tmp_path):
    assert _derive(COMPACTED, _parse(_compacted_transcript(tmp_path)), raw='BUSY') == 'BUSY'


@pytest.mark.parametrize('records', [
    [record(ts=NOW - 100)],
    [record(ts=NOW - 100), SUMMARY, record('user', ts=NOW - 1)],
    [record(ts=NOW - 100), record('user', ts=NOW - 3), SUMMARY],
    [record(ts=NOW - 100), SUMMARY, DEQUEUE],
    [record(ts=NOW - 100), DEQUEUE, SUMMARY],
    [record(ts=NOW - 100), SUMMARY, INTERRUPT],
    [record(ts=NOW - 100), INTERRUPT, SUMMARY],
    [record(ts=NOW - 100), SUMMARY, UNTIMED_END],
    [record(stop='tool_use', ts=NOW - 100), SUMMARY],
    [SUMMARY],
], ids=['no-summary', 'prompt-after', 'prompt-before', 'dequeue-after', 'dequeue-before',
        'interrupt-after', 'interrupt-before', 'untimed-reply-after', 'tool-use-reply',
        'no-reply'])
def test_summary_only_after_a_finished_reply(tmp_path, records):
    assert _parse(write_lines(tmp_path / 'n.jsonl', records))[4] == ''


# Anything else reads as the compaction did: BUSY, with the stale
# release.

@pytest.mark.parametrize('after', [
    [DEQUEUE],
    [DEQUEUE, record('user', ts=NOW - 1)],
    [record('user', ts=NOW - 2)],
], ids=['dequeue', 'dequeue-then-prompt', 'prompt-same-second'])
def test_work_after_a_manual_compaction_reads_as_the_compaction(tmp_path, after):
    path = _compacted_transcript(tmp_path, *after)
    parsed = _parse(path)
    assert parsed[4] == ''
    as_compact = COMPACTED[:-1] + [{'ts': NOW - 2, 'type': 'compact'}]
    assert _derive(COMPACTED, parsed) == _derive(as_compact, parsed) == 'BUSY'


@pytest.mark.parametrize('event_age,jsonl_age,expected', [
    (62, 62, None), (62, 30, 'BUSY'), (5, -1, 'BUSY'), (61, -1, None),
], ids=['both-old', 'fresh-activity', 'fresh-event-no-transcript', 'old-event-no-transcript'])
def test_unsettled_compaction_end_releases_like_the_compaction(event_age, jsonl_age, expected):
    for kind in ('compacted', 'compact'):
        assert ccm_activity.derive_state_from_events(
            [{'ts': NOW - event_age, 'type': kind}],
            JSONL_USER_PENDING if jsonl_age >= 0 else None, True, 1000,
            raw='IDLE', jsonl_age=jsonl_age, now=NOW) == expected


def test_automatic_compaction_summary_keeps_its_clock(tmp_path):
    """Every compaction event but the end of a manual one is logged as
    `compact`. Its summary is fresh activity: an old reply before it
    does not release the window."""
    parsed = _parse(write_lines(tmp_path / 'auto.jsonl', [record(ts=NOW - 101), SUMMARY]))
    assert parsed[0] == NOW - 2
    assert _derive([{'ts': NOW - 2, 'type': 'compact'}], parsed) == 'BUSY'


def test_fast_path_keeps_a_settled_compaction_idle(tmp_path, monkeypatch):
    """full → fast → a new prompt → fast."""
    path = _compacted_transcript(tmp_path)
    assert _derive(COMPACTED, _parse(path)) == 'IDLE'
    assert _fast(monkeypatch, path, COMPACTED) == 'IDLE'
    path = _compacted_transcript(tmp_path, record('user', ts=NOW - 1))
    assert _fast(monkeypatch, path, COMPACTED) == 'BUSY'


@pytest.mark.parametrize('events,event_log', [
    ([{'ts': NOW - 2, 'type': 'compact'}], 'on'),
    (COMPACTED, 'off'),
    ([], 'on'),
], ids=['automatic', 'event-log-off', 'no-events'])
def test_summary_is_pending_without_a_known_manual_end(tmp_path, monkeypatch,
                                                       events, event_log):
    path = write_lines(tmp_path / 'auto.jsonl', [record(ts=NOW - 101), SUMMARY])
    assert _fast(monkeypatch, path, events, event_log) == 'BUSY'


def test_legacy_rule_passes_over_only_a_settled_summary():
    def ctx(settled):
        return ccm_rules.DetectionContext(
            raw='IDLE', hook_state='', hook_ts=0, hook_age=-1, prev_state='IDLE',
            jsonl_age=1, jsonl_last_stop_reason=JSONL_USER_PENDING,
            jsonl_after_reply=JSONL_AFTER_REPLY_SUMMARY, compaction_settled=settled,
            now=NOW)
    assert ccm_rules.evaluate_rules(ctx(False))[1] == 'BUSY'
    assert ccm_rules.evaluate_rules(ctx(True))[1] == 'IDLE'


def test_subagent_after_compacted_is_a_phantom(tmp_path, monkeypatch):
    """full → fast, and a real prompt after it is not passed over."""
    path = _compacted_transcript(tmp_path)
    events = COMPACTED + [{'ts': NOW - 1, 'type': 'subagent'}]
    assert _derive(events, _parse(path)) == 'IDLE'
    assert _fast(monkeypatch, path, events) == 'IDLE'
    events = events + [{'ts': NOW - 1, 'type': 'prompt'}]
    assert _fast(monkeypatch, path, events) == 'BUSY'


@pytest.mark.parametrize('parked', [True, False])
@pytest.mark.parametrize('event,after,settled,state', [
    ('compacted', [], True, 'IDLE'),
    ('compact', [], False, 'BUSY'),
    ('compacted', [record('user', ts=NOW - 1)], False, 'BUSY'),
], ids=['manual-end', 'automatic', 'prompt-after'])
def test_context_carries_a_settled_compaction(pane, parked, event, after, settled, state):
    if not parked:
        del pane.info['parkedJobId']
        pane.registration.write_text(json.dumps(pane.info))
    sid = TARGET if parked else SOURCE
    write_lines(pane.transcript_dir / (sid + '.jsonl'),
                [record(ts=NOW - 100), SUMMARY, *after])
    write_lines(pane.hooks / (sid + '.events.jsonl'), [{'type': event, 'ts': NOW - 2}])
    (pane.hooks / TARGET).unlink()
    ctx = pane.context()
    assert ctx.session_id == sid
    assert ctx.jsonl_after_reply == ('' if after else JSONL_AFTER_REPLY_SUMMARY)
    assert ctx.compaction_settled is settled
    assert ccm_detection.resolve_state_from_context(ctx, pane.project)[0] == state



def test_subagent_after_an_unsettled_compaction_reads_as_after_compact():
    """Subagent events are dropped only to find a settled compaction."""
    for kind in ('compacted', 'compact'):
        events = [{'ts': NOW - 10, 'type': kind}, {'ts': NOW - 1, 'type': 'subagent'}]
        assert ccm_activity.derive_state_from_events(
            events, 'end_turn', True, 1000, raw='IDLE', jsonl_age=5, now=NOW,
            after_reply='') == 'BUSY'



def test_classify_reads_an_iterator_once():
    events = [{'ts': NOW - 1, 'type': 'prompt'}]
    assert ccm_activity.classify_activity(
        iter(events), JSONL_USER_PENDING, 1, 'IDLE', NOW,
        after_reply=JSONL_AFTER_REPLY_SUMMARY)[0] == ccm_activity.classify_activity(
        events, JSONL_USER_PENDING, 1, 'IDLE', NOW,
        after_reply=JSONL_AFTER_REPLY_SUMMARY)[0]
