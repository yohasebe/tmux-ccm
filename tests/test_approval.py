"""The external approval tool's record (`ccm_approval`) and how a
waiting request it reports reaches the window state and the rows."""

import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import ccm_approval
import ccm_core
import ccm_detection
import ccm_render
import ccm_rules
import ccm_signals
from ccm_constants import PERMIT_MAX_TIMEOUT
from conftest import make_ctx

SID = "0123abcd-0000-4000-8000-00000000000a"
OTHER = "0123abcd-0000-4000-8000-00000000000b"
NOW = 1_000_000


def _write(path, value, mode=0o600):
    path.write_text(value if isinstance(value, str) else json.dumps(value))
    os.chmod(path, mode)


@pytest.fixture(autouse=True)
def _fresh_caches(monkeypatch):
    monkeypatch.setattr(ccm_approval, "_PROVIDER", (None, 0.0, None))
    monkeypatch.setattr(ccm_detection, "_PANE_SESSIONS", (None, None, None))


@pytest.fixture
def trusted_tmp(tmp_path, monkeypatch):
    """`tmp_path`, with the directories above it (a shared temporary
    area on some systems) taken as trusted. The tool's directory and
    anything created under `tmp_path` still meet the real checks."""
    above = set()
    d = tmp_path
    while True:
        st = os.stat(d)
        above.add((st.st_dev, st.st_ino))
        if d == d.parent:
            break
        d = d.parent
    real = ccm_approval._trusted_ancestor
    monkeypatch.setattr(
        ccm_approval, "_trusted_ancestor",
        lambda st, uid: (st.st_dev, st.st_ino) in above or real(st, uid))
    return tmp_path


@pytest.fixture
def root(trusted_tmp):
    """A provider directory with a live writer and one waiting session."""
    tmp_path = trusted_tmp
    base = tmp_path / "tool"
    sessions = base / "v1" / "sessions"
    sessions.mkdir(parents=True)
    for d in (base, base / "v1", sessions):
        os.chmod(d, 0o700)
    _write(base / "v1" / "provider.json",
           {"v": 1, "name": "tool", "gen": "g1", "alive_until": NOW + 90})
    _write(sessions / f"{SID}.json",
           {"v": 1, "gen": "g1", "session_id": SID, "waiting": 1,
            "since": NOW - 5, "until": NOW + 500})
    return base


def _waiting(root, ids=(SID,)):
    return ccm_approval.waiting_where(str(root), list(ids), NOW)


def _session(root):
    return root / "v1" / "sessions" / f"{SID}.json"


def _edit_session(root, **fields):
    rec = json.loads(_session(root).read_text())
    rec.update(fields)
    _write(_session(root), rec)


class TestRecord:
    def test_waiting_session_gives_tool_name(self, root):
        assert _waiting(root) == "tool"

    def test_other_session_is_not_waiting(self, root):
        assert _waiting(root, [OTHER]) is None

    def test_any_of_several_sessions(self, root):
        assert _waiting(root, [OTHER, SID]) == "tool"

    def test_unset_dir_opens_nothing(self):
        with patch.object(ccm_approval.os, "open") as opened:
            assert ccm_approval.waiting_where("", [SID], NOW) is None
        opened.assert_not_called()

    def test_relative_dir_is_ignored(self, root):
        assert ccm_approval.waiting_where("tool", [SID], NOW) is None

    def test_id_that_is_not_a_uuid_is_skipped(self, root):
        _write(root / "v1" / "sessions" / "x.json",
               {"v": 1, "gen": "g1", "session_id": "x", "waiting": 1,
                "since": NOW, "until": NOW + 5})
        assert _waiting(root, ["x", "../x"]) is None

    @pytest.mark.parametrize("fields", [
        {"gen": "g0"},
        {"session_id": OTHER},
        {"waiting": 0},
        {"waiting": True},
        {"waiting": "1"},
        {"until": NOW},
        {"until": NOW + ccm_approval.MAX_WAIT_SEC + 1},
        {"since": NOW + 1},
        {"v": 2},
        {"v": True},
        {"v": 1.0},
    ])
    def test_session_record_out_of_contract(self, root, fields):
        _edit_session(root, **fields)
        assert _waiting(root) is None

    @pytest.mark.parametrize("fields", [
        {"alive_until": NOW},
        {"alive_until": NOW + ccm_approval.MAX_LEASE_SEC + 1},
        {"alive_until": True},
        {"gen": ""},
        {"gen": "a/b"},
        {"gen": "g" * 65},
        {"v": 2},
        {"v": True},
    ])
    def test_provider_out_of_contract(self, root, fields):
        path = root / "v1" / "provider.json"
        rec = json.loads(path.read_text())
        rec.update(fields)
        _write(path, rec)
        assert _waiting(root) is None

    def test_missing_provider(self, root):
        (root / "v1" / "provider.json").unlink()
        assert _waiting(root) is None

    @pytest.mark.parametrize("name", ["", "a" * 17, "x\x1b[31m", "#[fg=red]", 5])
    def test_unusable_name_reads_as_generic(self, root, name):
        path = root / "v1" / "provider.json"
        rec = json.loads(path.read_text())
        rec["name"] = name
        _write(path, rec)
        assert _waiting(root) == ccm_approval.GENERIC_NAME

    def _padded(self, root, size):
        body = _session(root).read_text()
        _write(_session(root), body + " " * (size - len(body)))
        assert _session(root).stat().st_size == size

    def test_record_at_the_size_limit(self, root):
        self._padded(root, ccm_approval.MAX_RECORD_BYTES)
        assert _waiting(root) == "tool"

    def test_record_over_the_size_limit(self, root):
        self._padded(root, ccm_approval.MAX_RECORD_BYTES + 1)
        assert _waiting(root) is None

    def test_deeply_nested_record(self, root):
        _write(_session(root), "[" * 4000)
        assert _waiting(root) is None

    def test_malformed_record(self, root):
        _write(_session(root), "{")
        assert _waiting(root) is None

    def test_record_readable_by_others(self, root):
        os.chmod(_session(root), 0o644)
        assert _waiting(root) is None

    @pytest.mark.parametrize("sub", ["", "v1", "v1/sessions"])
    def test_directory_open_to_others(self, root, sub):
        os.chmod(root / sub if sub else root, 0o755)
        assert _waiting(root) is None

    def test_symlinked_record(self, root, tmp_path):
        real = tmp_path / "real.json"
        _write(real, _session(root).read_text())
        _session(root).unlink()
        _session(root).symlink_to(real)
        assert _waiting(root) is None

    def test_symlinked_root(self, root, tmp_path):
        link = tmp_path / "link"
        link.symlink_to(root)
        assert ccm_approval.waiting_where(str(link), [SID], NOW) is None

    def test_symlinked_ancestor(self, root, tmp_path):
        link = tmp_path / "up"
        link.symlink_to(tmp_path)
        assert ccm_approval.waiting_where(
            str(link / "tool"), [SID], NOW) is None

    def test_ancestor_open_to_others(self, root, trusted_tmp):
        shared = trusted_tmp / "shared"
        shared.mkdir()
        os.chmod(shared, 0o777)
        os.rename(root, shared / "tool")
        assert ccm_approval.waiting_where(
            str(shared / "tool"), [SID], NOW) is None
        os.chmod(shared, 0o755)
        assert ccm_approval.waiting_where(
            str(shared / "tool"), [SID], NOW) == "tool"

    @pytest.mark.parametrize("uid,mode,ok", [
        (501, 0o40700, True),
        (0, 0o40755, True),
        (501, 0o40750, True),
        (502, 0o40755, False),
        (0, 0o41777, False),
        (501, 0o40770, False),
    ])
    def test_trusted_ancestor(self, uid, mode, ok):
        st = SimpleNamespace(st_uid=uid, st_mode=mode)
        assert ccm_approval._trusted_ancestor(st, 501) is ok

    def test_fifo_is_not_read(self, root):
        _session(root).unlink()
        os.mkfifo(_session(root), 0o600)
        assert _waiting(root) is None


def _ctx(**kw):
    base = dict(raw="IDLE", hook_state="", hook_ts=0, hook_age=-1,
                prev_state="IDLE", jsonl_age=5,
                jsonl_last_stop_reason="end_turn", claude_pid_age=100)
    base.update(kw)
    return make_ctx(**base)


class TestOverlay:
    def _state(self, ctx):
        with patch.object(ccm_signals, "read_events_tail", return_value=[]):
            return ccm_detection.resolve_state_from_context(ctx, "/p")[0]

    def test_external_wait_makes_idle_window_permit(self):
        assert self._state(_ctx()) == "IDLE"
        assert self._state(_ctx(external_wait="tool")) == "PERMIT"

    def test_busy_window_becomes_permit(self):
        assert self._state(_ctx(raw="BUSY", external_wait="tool")) == "PERMIT"

    @pytest.mark.parametrize("raw", ["SHELL", "DOWN", "IGNORED"])
    def test_window_without_live_claude_keeps_its_state(self, raw):
        assert (self._state(_ctx(raw=raw, external_wait="tool"))
                == self._state(_ctx(raw=raw)))

    def test_old_local_request_still_counts_while_tool_waits(self):
        # A local request past the idle-screen limit stops counting on
        # its own; the tool's report keeps the window PERMIT.
        old = NOW - PERMIT_MAX_TIMEOUT - 60
        assert self._state(_ctx(now=NOW, agent_permit_ts=old)) == "IDLE"
        assert self._state(_ctx(now=NOW, agent_permit_ts=old,
                                external_wait="tool")) == "PERMIT"


class TestWhereLabel:
    def _apply(self, ctx, state):
        rule, _ = ccm_rules.evaluate_rules(ctx)
        out = []
        with patch.object(ccm_detection, "_set_win_state"), \
             patch.object(ccm_core, "tmux_cmd") as tmux:
            ccm_detection.apply_actions("0:5", "/p", ctx, rule, state,
                                        where_out=out)
        writes = [c.args for c in tmux.call_args_list
                  if ccm_detection.PERMIT_WHERE_OPTION in c.args]
        return out[0], writes

    def test_label_when_only_the_tool_can_answer(self):
        where, writes = self._apply(_ctx(external_wait="tool"), "PERMIT")
        assert where == "tool"
        assert writes == [("set-option", "-wt", "0:5",
                           ccm_detection.PERMIT_WHERE_OPTION, "tool")]

    def test_no_label_while_a_dialog_is_on_screen(self):
        where, _ = self._apply(_ctx(raw="PERMIT", external_wait="tool"), "PERMIT")
        assert where == ""

    def test_no_label_while_main_conversation_asks(self):
        where, _ = self._apply(
            _ctx(external_wait="tool", main_permit=True), "PERMIT")
        assert where == ""

    def test_label_cleared_when_wait_ends(self):
        where, writes = self._apply(_ctx(prev_permit_where="tool"), "IDLE")
        assert where == ""
        assert writes == [("set-option", "-wut", "0:5",
                           ccm_detection.PERMIT_WHERE_OPTION)]

    def test_unchanged_label_is_not_rewritten(self):
        _where, writes = self._apply(
            _ctx(external_wait="tool", prev_permit_where="tool"), "PERMIT")
        assert writes == []

    def test_held_rule_still_commits_external_permit(self):
        # Startup transient: the rule holds without writing state.
        ctx = _ctx(raw="BUSY", prev_state="SHELL", jsonl_age=-1,
                   claude_pid_age=5, external_wait="tool")
        rule, _ = ccm_rules.evaluate_rules(ctx)
        assert rule.action == ccm_rules.Action.HOLD_NO_WRITE
        with patch.object(ccm_detection, "_set_win_state") as set_state, \
             patch.object(ccm_core, "tmux_cmd"):
            ccm_detection.apply_actions("0:5", "/p", ctx, rule, "PERMIT")
        set_state.assert_called_once_with("0:5", "PERMIT")


class TestNote:
    @pytest.mark.parametrize("state,where,note", [
        ("PERMIT", "tool", "· tool"),
        ("PERMIT", "", ""),
        ("IDLE", "tool", ""),
    ])
    def test_note(self, state, where, note):
        p = SimpleNamespace(state=state, permit_where=where)
        assert ccm_render.permit_where_note(p) == note


class TestSendGate:
    def test_external_wait_does_not_open_the_send_gate(self, root, monkeypatch):
        # Only ccm's own request files let a PERMIT through to the
        # screen check; the tool's report does not.
        monkeypatch.setattr(ccm_signals, "_read_main_signal",
                            lambda d, s: (None, SID))
        monkeypatch.setattr(ccm_signals, "read_agent_permit",
                            lambda d, session_id=None: None)
        with patch.object(ccm_approval, "waiting_where") as waiting:
            assert not ccm_signals.permit_is_subagent_only("/p", SID)
        waiting.assert_not_called()


class TestFastPath:
    def _row(self, prev, where):
        return {"prev_state": prev, "proj_dir": "/p", "cached_session_id": SID,
                "permit_where": where, "project": "p", "window_id": "@1"}

    def test_external_permit_stands_on_fast_pass(self):
        with patch.object(ccm_core.ccm_rules, "evaluate_fast",
                          return_value="BUSY") as fast:
            assert ccm_core._resolve_window_state(
                self._row("PERMIT", "tool"), True, [], [], "1") == "PERMIT"
        fast.assert_not_called()

    def test_external_permit_stands_over_newer_busy(self):
        with patch.object(ccm_core.ccm_rules, "evaluate_fast",
                          return_value="BUSY"):
            assert ccm_core._resolve_window_state(
                self._row("BUSY", "tool"), True, [], [], "1") == "PERMIT"

    def test_label_does_not_revive_a_closed_session(self):
        with patch.object(ccm_core.ccm_rules, "evaluate_fast",
                          return_value="SHELL"):
            assert ccm_core._resolve_window_state(
                self._row("SHELL", "tool"), True, [], [], "1") == "SHELL"

    def test_label_alone_does_not_restore_a_cleared_state(self):
        with patch.object(ccm_core.ccm_rules, "evaluate_fast",
                          return_value="IDLE"):
            assert ccm_core._resolve_window_state(
                self._row("", "tool"), True, [], [], "1") == "IDLE"

    def test_reset_clears_the_label(self):
        import ccm_commands
        assert ccm_detection.PERMIT_WHERE_OPTION in ccm_commands._RESET_WINDOW_OPTIONS

    def test_unregister_clears_the_label(self):
        import ccm_commands
        with patch.object(ccm_commands, "_autosave_trigger"), \
             patch.object(ccm_core, "tmux_batch") as batch, \
             patch.object(ccm_core, "tmux_cmd", return_value=""), \
             patch.object(ccm_core, "find_window", return_value="2"), \
             patch.object(ccm_core, "get_session", return_value="main"), \
             patch.object(ccm_signals, "cleanup_project_runtime_files"):
            ccm_commands.cmd_unregister("p")
        unset = [c for c in batch.call_args[0] if "-u" in c]
        assert ("set-option", "-wt", "main:2", "-u",
                ccm_detection.PERMIT_WHERE_OPTION) in unset

    def test_without_label_fast_rules_decide(self):
        with patch.object(ccm_core.ccm_rules, "evaluate_fast",
                          return_value="BUSY"):
            assert ccm_core._resolve_window_state(
                self._row("PERMIT", ""), True, [], [], "1") == "BUSY"


def _pane(target, pid, pane_id, ignored=""):
    return (target, pid, pane_id, "claude", "1", "40", ignored, "")


class TestWindowSessions:
    """Which sessions a window asks the tool about (`_external_wait`)."""

    def _ask(self, panes, sids, signals=None, target="s:1"):
        signals = signals or {}
        seen = []

        def waiting(_dir, ids, _now):
            seen.extend(ids)
            return "tool" if ids else None
        with patch.object(ccm_detection, "find_claude_pid",
                          side_effect=lambda pid, _ps: pid), \
             patch.object(ccm_detection.ccm_jsonl, "read_session_info",
                          side_effect=lambda pid, ps_lines=None: sids.get(pid)), \
             patch.object(ccm_signals, "main_signal_state",
                          side_effect=lambda _d, sid: signals.get(sid, "")), \
             patch.object(ccm_approval, "waiting_where", side_effect=waiting):
            result = ccm_detection._external_wait(
                "/x", target, "/p", panes, [], NOW)
        return seen, result

    def test_every_watched_pane_of_the_window(self):
        panes = [_pane("s:1", "10", "%1"), _pane("s:1", "11", "%2"),
                 _pane("s:2", "12", "%3")]
        sids = {"10": {"sessionId": SID}, "11": {"sessionId": OTHER},
                "12": {"sessionId": "c" * 8 + SID[8:]}}
        seen, (where, main) = self._ask(panes, sids)
        assert seen == [SID, OTHER]
        assert where == "tool"
        assert main is False

    def test_ignored_and_parked_panes_are_left_out(self):
        panes = [_pane("s:1", "10", "%1", ignored="1"), _pane("s:1", "11", "%2")]
        sids = {"10": {"sessionId": SID},
                "11": {"sessionId": OTHER, "parkedJobId": "abc"}}
        seen, _ = self._ask(panes, sids)
        assert seen == []

    def test_id_on_two_panes_anywhere_is_left_out(self):
        panes = [_pane("s:1", "10", "%1"), _pane("s:2", "11", "%2")]
        sids = {"10": {"sessionId": SID}, "11": {"sessionId": SID}}
        seen, _ = self._ask(panes, sids)
        assert seen == []

    def test_linked_window_pane_counts_once(self):
        panes = [_pane("s:1", "10", "%1"), _pane("t:4", "10", "%1")]
        sids = {"10": {"sessionId": SID}}
        seen, _ = self._ask(panes, sids)
        assert seen == [SID]

    def test_ended_session_is_left_out(self):
        panes = [_pane("s:1", "10", "%1"), _pane("s:1", "11", "%2")]
        sids = {"10": {"sessionId": SID}, "11": {"sessionId": OTHER}}
        seen, _ = self._ask(panes, sids, signals={SID: "SHELL"})
        assert seen == [OTHER]

    def test_main_permit_of_a_window_session(self):
        panes = [_pane("s:1", "10", "%1")]
        seen, (_where, main) = self._ask(
            panes, {"10": {"sessionId": SID}}, signals={SID: "PERMIT"})
        assert main is True

    def test_registration_alias_is_read_as_the_tracked_pane_reads_it(self):
        panes = [_pane("s:1", "10", "%1")]
        seen, _ = self._ask(panes, {"10": {"session_id": SID}})
        assert seen == [SID]


class TestUnset:
    def test_no_tool_lookups_when_option_is_unset(self, monkeypatch):
        monkeypatch.setattr(ccm_detection, "detect_window_raw",
                            lambda *a, **k: "IDLE")
        monkeypatch.setattr(ccm_detection, "read_work_clock",
                            lambda *a, **k: None)
        with patch.object(ccm_detection, "_pane_sessions") as table, \
             patch.object(ccm_approval, "waiting_where") as waiting, \
             patch.object(ccm_core, "tmux_cmd", return_value="") as tmux:
            ctx = ccm_detection.build_detection_context(
                "s:1", "", "IDLE", [], [], "1", cached_session_id="",
                cached_unresolved_idle="", approval_dir="",
                prev_permit_where="")
        table.assert_not_called()
        waiting.assert_not_called()
        assert not [c for c in tmux.call_args_list
                    if ccm_approval.APPROVAL_DIR_OPTION in c.args
                    or ccm_detection.PERMIT_WHERE_OPTION in c.args]
        assert ctx.external_wait is None

    def test_read_only_pass_does_not_fetch_the_label(self, monkeypatch):
        monkeypatch.setattr(ccm_detection, "detect_window_raw",
                            lambda *a, **k: "IDLE")
        monkeypatch.setattr(ccm_detection, "read_work_clock",
                            lambda *a, **k: None)
        with patch.object(ccm_signals, "approval_dir", return_value=""), \
             patch.object(ccm_core, "tmux_cmd", return_value="") as tmux:
            ccm_detection.build_detection_context(
                "s:1", "", "IDLE", [], [], "1",
                cached_unresolved_idle="", write_session_cache=False)
        assert not [c for c in tmux.call_args_list
                    if ccm_detection.PERMIT_WHERE_OPTION in c.args]


class TestSendToSecondWindow:
    """A send to the second window of a directory, whose own sessions
    the tool reports waiting, while the first window is IDLE."""

    def _setup(self, monkeypatch, configured, shared, own_found=True,
               window_id="@9"):
        import ccm_send
        shared = str(shared)
        sibling = ccm_core.Project(win_target="0:5", win_idx="5", name="main",
                                   directory=shared, state="IDLE")
        own = ccm_core.Project(win_target="0:9", win_idx="9", name="dup",
                               directory=shared, state="PERMIT",
                               permit_where="tool", window_id="@9")
        calls = {"by_window": []}

        def projects(fast=False, window_id=None, strict=False, **_kw):
            if window_id is None:
                return [sibling]
            calls["by_window"].append(window_id)
            return [own] if own_found and window_id == "@9" else []
        monkeypatch.setattr(ccm_core, "require_session", lambda: "0")
        monkeypatch.setattr(ccm_core, "find_window",
                            lambda sess, name: "9" if name == "dup" else None)
        monkeypatch.setattr(ccm_core, "build_project_list", projects)
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")
        monkeypatch.setattr(ccm_signals, "approval_dir_checked",
                            lambda: "/x" if configured else "")
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)
        queued = []
        monkeypatch.setattr(ccm_send, "_queue_message",
                            lambda name, msg, why: queued.append((name, why)))

        def fake_tmux(*args):
            if args[0] == "show-option":
                if "@ccm_project" in args:
                    return "dup"
                if "@ccm_dir" in args:
                    return shared
            if args[0] == "display-message" and "#{window_id}" in args:
                return window_id
            return ""
        return ccm_send, fake_tmux, queued, calls

    def _typed(self, tmux):
        return [c.args for c in tmux.call_args_list if c.args[:1] == ("send-keys",)]

    def test_default_send_is_queued(self, monkeypatch, tmp_path):
        ccm_send, fake_tmux, queued, calls = self._setup(monkeypatch, True, tmp_path)
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux) as tmux:
            ccm_send.cmd_send(["dup", "hello"])
        assert calls["by_window"] == ["@9"]
        assert queued == [("dup", "target is in PERMIT state")]
        assert self._typed(tmux) == []

    def test_now_send_is_refused(self, monkeypatch, tmp_path):
        ccm_send, fake_tmux, _queued, _calls = self._setup(monkeypatch, True, tmp_path)
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux) as tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["dup", "--now", "hello"])
        assert self._typed(tmux) == []

    @pytest.mark.parametrize("window_id,own_found", [("", True), ("@9", False)])
    def test_unreadable_target_is_refused(self, monkeypatch, tmp_path,
                                          window_id, own_found):
        ccm_send, fake_tmux, queued, _calls = self._setup(
            monkeypatch, True, tmp_path, own_found=own_found,
            window_id=window_id)
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux) as tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["dup", "hello"])
        assert queued == []
        assert self._typed(tmux) == []

    def test_unconfigured_keeps_borrowing_the_sibling(self, monkeypatch, tmp_path):
        ccm_send, fake_tmux, queued, calls = self._setup(monkeypatch, False, tmp_path)
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux):
            ccm_send.cmd_send(["dup", "hello"])
        assert calls["by_window"] == []
        assert queued == []


class TestSealedSnapshot:
    def _collect(self, tmp_path, monkeypatch, windows, extra_panes=()):
        import ccm_snapshot_store as store
        from snapshot_fixture import inventory_query
        monkeypatch.setattr(ccm_core, "CCM_SNAPSHOT_DIR", str(tmp_path / "s"))
        monkeypatch.setattr(ccm_core, "CCM_TMP_DIR", str(tmp_path))
        base = inventory_query(windows)

        def query(command, *args, **kwargs):
            out = base(command, *args, **kwargs)
            if command == "list-panes" and extra_panes:
                out = "\n".join([out, *extra_panes])
            return out
        monkeypatch.setattr(ccm_core, "tmux_query", query)
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "1 0 1 zsh 00:10")
        seen = []
        monkeypatch.setattr(store, "_observed_state",
                            lambda w, cache, ps: seen.append(
                                (w["window_id"], cache)) or "IDLE")
        store.collect("x", sealed=True)
        return seen

    def test_every_window_is_observed_against_one_table(self, tmp_path, monkeypatch):
        a, b = tmp_path / "a", tmp_path / "b"
        seen = self._collect(tmp_path, monkeypatch,
                             f"1\tw\talpha\t{a}\n2\tw\tbeta\t{b}")
        assert [wid for wid, _ in seen] == ["@1", "@2"]
        assert seen[0][1] is seen[1][1]
        assert {row[0] for row in seen[0][1]} == {"@1", "@2"}

    def test_table_holds_unmanaged_panes_but_not_the_dock(self, tmp_path, monkeypatch):
        a = tmp_path / "a"
        unmanaged = "\t".join(("@7", "%7", "0", "70", "claude", str(a),
                               "", "1", "24", "", "", "0", "END"))
        dock = "\t".join(("@8", "%8", "0", "80", "python3", str(a),
                          "", "0", "24", "", "1", "0", "END"))
        seen = self._collect(tmp_path, monkeypatch, f"1\tw\talpha\t{a}",
                             extra_panes=(unmanaged, dock))
        panes = {row[2] for row in seen[0][1]}
        assert "%7" in panes
        assert "%8" not in panes


class TestSpoolForSecondWindow:
    def _run(self, tmp_path, monkeypatch, listed, windows, resolved):
        import ccm_spool
        monkeypatch.setattr(ccm_spool, "SPOOL_ROOT", str(tmp_path / "spool"))
        delivered = []

        def deliver(project, pdir, batch):
            delivered.append(project.win_target)
            for m in batch:
                os.remove(os.path.join(pdir, m))
        monkeypatch.setattr(ccm_spool, "_deliver", deliver)
        asked = []

        def resolve(window_id, name):
            asked.append((window_id, name))
            return resolved.get(window_id)
        return ccm_spool, delivered, asked, (lambda: ccm_spool.reconcile_spools(
            listed, registry=lambda: windows, resolve=resolve))

    def _p(self, name, state, target, wid, detect_failed=False):
        return SimpleNamespace(name=name, state=state, win_target=target,
                               window_id=wid, dir="", cached_session_id="",
                               detect_failed=detect_failed,
                               window_ref=wid or target)

    def test_hidden_window_held_while_permit_then_delivered_once(
            self, tmp_path, monkeypatch):
        own = self._p("dup", "PERMIT", "0:9", "@9")
        spool, delivered, _asked, run = self._run(
            tmp_path, monkeypatch, [self._p("main", "IDLE", "0:5", "@5")],
            {"main": {"@5"}, "dup": {"@9"}}, {"@9": own})
        spool.enqueue("dup", "tester", "hello")
        run()
        assert delivered == []
        own.state = "IDLE"
        run()
        run()
        assert delivered == ["0:9"]

    def test_name_on_two_windows_holds_even_when_one_is_listed(
            self, tmp_path, monkeypatch):
        spool, delivered, asked, run = self._run(
            tmp_path, monkeypatch, [self._p("dup", "IDLE", "0:9", "@9")],
            {"dup": {"@9", "@12"}}, {})
        spool.enqueue("dup", "tester", "hello")
        run()
        assert delivered == []
        assert asked == []
        assert len(_pending_in(tmp_path, "dup")) == 1

    def test_listed_project_of_another_window_is_not_used(
            self, tmp_path, monkeypatch):
        # The list shows a window that no longer carries the name's one
        # registration; the registered window is resolved instead.
        other = self._p("dup", "IDLE", "0:3", "@3")
        own = self._p("dup", "PERMIT", "0:9", "@9")
        spool, delivered, asked, run = self._run(
            tmp_path, monkeypatch, [other], {"dup": {"@9"}}, {"@9": own})
        spool.enqueue("dup", "tester", "hello")
        run()
        assert asked == [("@9", "dup")]
        assert delivered == []

    def test_listed_project_of_the_one_window_is_used(self, tmp_path, monkeypatch):
        spool, delivered, asked, run = self._run(
            tmp_path, monkeypatch, [self._p("demo", "IDLE", "0:5", "@5")],
            {"demo": {"@5"}}, {})
        spool.enqueue("demo", "tester", "hello")
        run()
        assert asked == []
        assert delivered == ["0:5"]

    def test_registry_read_failure_holds(self, tmp_path, monkeypatch):
        spool, delivered, _asked, run = self._run(
            tmp_path, monkeypatch, [self._p("demo", "IDLE", "0:5", "@5")],
            None, {})
        spool.enqueue("demo", "tester", "hello")
        run()
        assert delivered == []

    def test_registry_is_read_once_and_only_with_pending(self, tmp_path, monkeypatch):
        import ccm_spool
        monkeypatch.setattr(ccm_spool, "SPOOL_ROOT", str(tmp_path / "spool"))
        calls = []
        ccm_spool.enqueue("a", "tester", "x")
        ccm_spool.enqueue("b", "tester", "y")
        ccm_spool.reconcile_spools([], registry=lambda: calls.append(1) or {},
                                   resolve=lambda w, n: None)
        assert calls == [1]
        for name in ("a", "b"):
            for m in ccm_spool._pending(os.path.join(ccm_spool.SPOOL_ROOT, name)):
                os.remove(os.path.join(ccm_spool.SPOOL_ROOT, name, m))
        calls.clear()
        ccm_spool.reconcile_spools([], registry=lambda: calls.append(1) or {},
                                   resolve=lambda w, n: None)
        assert calls == []

    def test_registered_windows_counts_a_linked_window_once(self):
        import ccm_spool
        with patch.object(ccm_core, "tmux_query",
                          return_value="@5\tmain\n@9\tdup\n@9\tdup\n@7\t"):
            assert ccm_spool.registered_windows() == {
                "main": {"@5"}, "dup": {"@9"}}
        with patch.object(ccm_core, "tmux_query", return_value=None):
            assert ccm_spool.registered_windows() is None

    @pytest.mark.parametrize("found", [
        [SimpleNamespace(name="renamed", window_id="@9")],
        [SimpleNamespace(name="dup", window_id="@8")],
        [],
    ])
    def test_resolve_window_checks_what_it_found(self, monkeypatch, found):
        import ccm_spool
        monkeypatch.setattr(ccm_core, "build_project_list",
                            lambda fast=False, window_id=None, strict=False: found)
        assert ccm_spool.resolve_window("@9", "dup") is None

    def test_resolve_window_refuses_a_failed_detection(self, monkeypatch):
        import ccm_spool

        def fail(**_kw):
            raise ccm_core.DetectionFailed("dup")
        monkeypatch.setattr(ccm_core, "build_project_list",
                            lambda fast=False, window_id=None, strict=False: fail())
        assert ccm_spool.resolve_window("@9", "dup") is None


def _pending_in(tmp_path, name):
    import ccm_spool
    return ccm_spool._pending(os.path.join(str(tmp_path / "spool"), name))


class TestStrictDetection:
    def test_failed_detection_raises_only_when_strict(self, monkeypatch):
        row = {"prev_state": "IDLE", "project": "p"}

        def boom(*a, **k):
            raise RuntimeError("detector failed")
        monkeypatch.setattr(ccm_core.ccm_detection, "detect_window_state", boom)
        r = dict(row, proj_dir="", cached_session_id="", bg_active_str="",
                 work_clock="", work_clock_ts="", unresolved_idle="",
                 status_interval="", approval_dir="", permit_where="",
                 win_target="s:1")
        assert ccm_core._resolve_window_state(r, False, [], [], "1") == "IDLE"
        assert r["detect_failed"] is True

    def test_send_refuses_when_target_detection_fails(self, monkeypatch, tmp_path):
        t = TestSendToSecondWindow()
        ccm_send, fake_tmux, queued, _calls = t._setup(monkeypatch, True, tmp_path)

        def fail(fast=False, window_id=None, strict=False, **_kw):
            if window_id is None:
                return [ccm_core.Project(win_target="0:5", win_idx="5",
                                         name="main", directory=str(tmp_path),
                                         state="IDLE")]
            raise ccm_core.DetectionFailed("dup")
        monkeypatch.setattr(ccm_core, "build_project_list", fail)
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux) as tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["dup", "hello"])
        assert queued == []
        assert t._typed(tmux) == []

    def test_send_refuses_when_the_option_cannot_be_read(self, monkeypatch, tmp_path):
        t = TestSendToSecondWindow()
        ccm_send, fake_tmux, queued, _calls = t._setup(monkeypatch, True, tmp_path)
        monkeypatch.setattr(ccm_signals, "approval_dir_checked", lambda: None)
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux) as tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["dup", "hello"])
        assert queued == []
        assert t._typed(tmux) == []


class TestStrictProjectList:
    def _build(self, monkeypatch, strict):
        def failing(row, *a, **k):
            row["detect_failed"] = True
            return "IDLE"
        monkeypatch.setattr(ccm_core, "_resolve_window_state", failing)
        monkeypatch.setattr(ccm_core, "_force_mock_state", lambda: False)
        line = "\t".join(["s:1", "p", "", "IDLE", "", "", "", "", "", "", "",
                          "", "", "", "@1", "", ""])
        with patch.object(ccm_core, "tmux_cmd", return_value=""), \
             patch.object(ccm_core, "ps_snapshot", return_value=""):
            return ccm_core.build_project_list(
                fast=False, window_id="@1", windows=line, strict=strict)

    def test_strict_raises(self, monkeypatch):
        with pytest.raises(ccm_core.DetectionFailed):
            self._build(monkeypatch, True)

    def test_display_list_carries_on(self, monkeypatch):
        assert [p.state for p in self._build(monkeypatch, False)] == ["IDLE"]


class TestSpoolSettledThisPass:
    def test_queue_filled_after_the_check_waits_and_then_holds(
            self, tmp_path, monkeypatch):
        t = TestSpoolForSecondWindow()
        reads = []
        spool, delivered, asked, _run = t._run(
            tmp_path, monkeypatch, [t._p("dup", "IDLE", "0:9", "@9")],
            {"dup": {"@9", "@12"}}, {})
        os.makedirs(os.path.join(str(tmp_path / "spool"), "dup"))
        real_expire = spool._expire_and_prune

        def expire_then_enqueue(pdir, now, senders):
            fresh = real_expire(pdir, now, senders)
            if not reads:
                reads.append(1)
                spool.enqueue("dup", "tester", "hello")
            return fresh
        monkeypatch.setattr(spool, "_expire_and_prune", expire_then_enqueue)
        registry_calls = []

        def registry():
            registry_calls.append(1)
            return {"dup": {"@9", "@12"}}
        listed = [t._p("dup", "IDLE", "0:9", "@9")]
        spool.reconcile_spools(listed, registry=registry,
                               resolve=lambda w, n: None)
        assert registry_calls == []
        assert delivered == []
        spool.reconcile_spools(listed, registry=registry,
                               resolve=lambda w, n: None)
        assert registry_calls == [1]
        assert delivered == []
        assert len(_pending_in(tmp_path, "dup")) == 1


class TestDeliverByWindowId:
    def test_panes_are_looked_up_by_the_settled_window_id(
            self, tmp_path, monkeypatch):
        import ccm_spool
        monkeypatch.setattr(ccm_spool, "SPOOL_ROOT", str(tmp_path / "spool"))
        ccm_spool.enqueue("dup", "tester", "hello")
        pdir = os.path.join(ccm_spool.SPOOL_ROOT, "dup")
        asked = []
        monkeypatch.setattr(ccm_spool, "_deliverable_pane",
                            lambda target, expected_pane=None:
                            asked.append(target) or (None, "no panes"))
        project = TestSpoolForSecondWindow()._p("dup", "IDLE", "0:2", "@9")
        assert ccm_spool._deliver(project, pdir, ccm_spool._pending(pdir)) is False
        assert asked == ["@9"]
        assert len(ccm_spool._pending(pdir)) == 1


class TestDetectFailedTarget:
    def test_spool_redetects_a_listed_window_whose_detection_failed(
            self, tmp_path, monkeypatch):
        t = TestSpoolForSecondWindow()
        spool, delivered, asked, run = t._run(
            tmp_path, monkeypatch,
            [t._p("dup", "IDLE", "0:9", "@9", detect_failed=True)],
            {"dup": {"@9"}}, {})
        spool.enqueue("dup", "tester", "hello")
        run()
        assert asked == [("@9", "dup")]
        assert delivered == []
        assert len(_pending_in(tmp_path, "dup")) == 1

    def test_spool_without_registry_holds_a_failed_window(
            self, tmp_path, monkeypatch):
        t = TestSpoolForSecondWindow()
        spool, delivered, _asked, _run = t._run(
            tmp_path, monkeypatch, [], {}, {})
        spool.enqueue("dup", "tester", "hello")
        spool.reconcile_spools(
            [t._p("dup", "IDLE", "0:9", "@9", detect_failed=True)])
        assert delivered == []

    def _send_setup(self, monkeypatch, tmp_path, own):
        t = TestSendToSecondWindow()
        ccm_send, fake_tmux, queued, calls = t._setup(monkeypatch, False, tmp_path)
        listed = ccm_core.Project(win_target="0:9", win_idx="9", name="dup",
                                  directory=str(tmp_path), state="IDLE",
                                  window_id="@9", detect_failed=True)

        def projects(fast=False, window_id=None, strict=False, **_kw):
            if window_id is None:
                return [listed]
            calls["by_window"].append((window_id, strict))
            if own is None:
                raise ccm_core.DetectionFailed("dup")
            return [own]
        monkeypatch.setattr(ccm_core, "build_project_list", projects)
        return t, ccm_send, fake_tmux, queued, calls

    def test_send_redetects_a_listed_target_whose_detection_failed(
            self, monkeypatch, tmp_path):
        own = ccm_core.Project(win_target="0:9", win_idx="9", name="dup",
                               directory=str(tmp_path), state="PERMIT",
                               window_id="@9")
        t, ccm_send, fake_tmux, queued, calls = self._send_setup(
            monkeypatch, tmp_path, own)
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux) as tmux:
            ccm_send.cmd_send(["dup", "hello"])
        assert calls["by_window"] == [("@9", True)]
        assert queued == [("dup", "target is in PERMIT state")]
        assert t._typed(tmux) == []

    def test_send_refuses_when_the_second_detection_fails_too(
            self, monkeypatch, tmp_path):
        t, ccm_send, fake_tmux, queued, _calls = self._send_setup(
            monkeypatch, tmp_path, None)
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux) as tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["dup", "hello"])
        assert queued == []
        assert t._typed(tmux) == []

    def test_project_list_carries_the_failure(self, monkeypatch):
        projects = TestStrictProjectList()._build(monkeypatch, False)
        assert [p.detect_failed for p in projects] == [True]


class TestSendKeepsItsWindow:
    """A send stays on the window it settled, by id and registered
    name, even when window numbers change while it runs."""

    def _setup(self, monkeypatch, tmp_path, listed, by_window):
        t = TestSendToSecondWindow()
        ccm_send, fake_tmux, queued, calls = t._setup(monkeypatch, False, tmp_path)

        def projects(fast=False, window_id=None, strict=False, **_kw):
            if window_id is None:
                return listed
            calls["by_window"].append(window_id)
            return by_window
        monkeypatch.setattr(ccm_core, "build_project_list", projects)
        return t, ccm_send, fake_tmux, queued, calls

    def _project(self, tmp_path, name, wid, state="IDLE", detect_failed=False):
        return ccm_core.Project(win_target="0:9", win_idx="9", name=name,
                                directory=str(tmp_path), state=state,
                                window_id=wid, detect_failed=detect_failed)

    @pytest.mark.parametrize("found", [("other", "@12"), ("other", "@9"),
                                       ("dup", "@12")])
    def test_redetection_that_finds_another_window_is_refused(
            self, monkeypatch, tmp_path, found):
        listed = [self._project(tmp_path, "dup", "@9", detect_failed=True)]
        again = [self._project(tmp_path, found[0], found[1], state="PERMIT")]
        t, ccm_send, fake_tmux, queued, calls = self._setup(
            monkeypatch, tmp_path, listed, again)
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux) as tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["dup", "hello"])
        assert calls["by_window"] == ["@9"]
        assert queued == []
        assert t._typed(tmux) == []

    def test_listed_window_under_another_name_is_refused(
            self, monkeypatch, tmp_path):
        listed = [self._project(tmp_path, "other", "@12")]
        t, ccm_send, fake_tmux, queued, _calls = self._setup(
            monkeypatch, tmp_path, listed, [])
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux) as tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["dup", "hello"])
        assert queued == []
        assert t._typed(tmux) == []

    def test_unlisted_window_under_another_name_is_refused(
            self, monkeypatch, tmp_path):
        t = TestSendToSecondWindow()
        ccm_send, fake_tmux, queued, _calls = t._setup(monkeypatch, True, tmp_path)
        other = self._project(tmp_path, "other", "@9", state="PERMIT")
        sibling = ccm_core.Project(win_target="0:5", win_idx="5", name="main",
                                   directory=str(tmp_path), state="IDLE")
        monkeypatch.setattr(
            ccm_core, "build_project_list",
            lambda fast=False, window_id=None, strict=False, **_kw:
            [sibling] if window_id is None else [other])
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux) as tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["dup", "hello"])
        assert queued == []
        assert t._typed(tmux) == []

    def test_panes_are_chosen_in_the_settled_window(self, monkeypatch, tmp_path):
        listed = [self._project(tmp_path, "dup", "@9")]
        t, ccm_send, fake_tmux, queued, _calls = self._setup(
            monkeypatch, tmp_path, listed, [])
        chosen = []

        def stop(target):
            chosen.append(target)
            raise SystemExit(1)
        monkeypatch.setattr(ccm_send, "_resolve_delivery_pane", stop)
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["dup", "hello"])
        assert chosen == ["@9"]


class TestSiblingPathKeepsItsWindow:
    def _setup(self, monkeypatch, tmp_path, window_id, renumbered=True):
        import ccm_send
        sibling = ccm_core.Project(win_target="0:5", win_idx="5", name="main",
                                   directory=str(tmp_path), state="IDLE")
        monkeypatch.setattr(ccm_core, "require_session", lambda: "0")
        monkeypatch.setattr(ccm_core, "find_window",
                            lambda sess, name: "9" if name == "dup" else None)
        monkeypatch.setattr(ccm_core, "build_project_list",
                            lambda fast=False, **_kw: [sibling])
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")
        monkeypatch.setattr(ccm_signals, "approval_dir_checked", lambda: "")
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)
        queued = []
        monkeypatch.setattr(ccm_send, "_queue_message",
                            lambda name, msg, why: queued.append(name))

        def fake_tmux(*args):
            if args[0] == "display-message" and "#{window_id}" in args:
                return window_id
            if args[0] == "show-option":
                # By id the window is `dup`; its old number now shows
                # another project.
                mine = (not renumbered or "-t" in args
                        and args[args.index("-t") + 1] == "@9")
                if "@ccm_project" in args:
                    return "dup" if mine else "other"
                if "@ccm_dir" in args:
                    return str(tmp_path) if mine else str(tmp_path / "other")
            return ""
        return ccm_send, fake_tmux, queued

    def test_tags_are_read_from_the_settled_window(self, monkeypatch, tmp_path):
        ccm_send, fake_tmux, _queued = self._setup(monkeypatch, tmp_path, "@9")
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux) as tmux:
            ccm_send.cmd_send(["dup", "hello"])
        typed = [c.args for c in tmux.call_args_list
                 if c.args[:1] == ("send-keys",) and "hello" in c.args]
        assert typed == [("send-keys", "-t", "@9", "-l", "--", "hello")]

    def test_unreadable_window_id_is_refused(self, monkeypatch, tmp_path):
        ccm_send, fake_tmux, queued = self._setup(
            monkeypatch, tmp_path, "", renumbered=False)
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux) as tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["dup", "hello"])
        assert queued == []
        assert [c for c in tmux.call_args_list
                if c.args[:1] == ("send-keys",)] == []


class TestStartWaitKeepsItsWindow:
    def _wait(self, monkeypatch, tmp_path, name_now):
        import ccm_send
        own = ccm_core.Project(win_target="0:9", win_idx="9", name=name_now,
                               directory=str(tmp_path), state="IDLE",
                               window_id="@9")
        main = ccm_core.Project(win_target="0:5", win_idx="5", name="main",
                                directory=str(tmp_path), state="IDLE",
                                window_id="@5")
        monkeypatch.setattr(
            ccm_core, "build_project_list",
            lambda fast=False, window_id=None, **_kw:
            [own] if window_id == "@9" else [main])
        monkeypatch.setattr(ccm_send, "_start_composer_ready", lambda t: True)
        clock = [1000.0]
        monkeypatch.setattr(ccm_send.time, "time", lambda: clock[0])
        monkeypatch.setattr(ccm_send.time, "sleep",
                            lambda s: clock.__setitem__(0, clock[0] + s))
        return ccm_send._wait_for_target_idle(
            "dup", timeout_sec=5, pane_target="%9", window_id="@9")

    def test_second_window_of_a_directory_is_waited_on_itself(
            self, monkeypatch, tmp_path):
        assert self._wait(monkeypatch, tmp_path, "dup") == "IDLE"

    def test_renamed_window_reads_as_down(self, monkeypatch, tmp_path):
        assert self._wait(monkeypatch, tmp_path, "other") == "DOWN"


class TestStartWaitIsGivenTheWindow:
    def test_start_waits_on_the_window_it_launched_in(self, monkeypatch, tmp_path):
        import ccm_send
        import ccm_window
        shell = ccm_core.Project(win_target="0:9", win_idx="9", name="dup",
                                 directory=str(tmp_path), state="SHELL",
                                 window_id="@9")
        monkeypatch.setattr(ccm_core, "require_session", lambda: "0")
        monkeypatch.setattr(ccm_core, "tmux_query", lambda *a, **kw: "")
        monkeypatch.setattr(ccm_core, "find_window",
                            lambda sess, name: "9" if name == "dup" else None)
        monkeypatch.setattr(ccm_core, "build_project_list",
                            lambda fast=False, **_kw: [shell])
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)
        monkeypatch.setattr(ccm_send, "_resolve_delivery_pane",
                            lambda target: ("%9", "zsh"))
        monkeypatch.setattr(
            ccm_window, "launch_claude",
            lambda target, honour_setting=True, exclude_pane=None:
            SimpleNamespace(outcome=ccm_window.LAUNCHED, pane="%9", notice=None))
        waited = []
        monkeypatch.setattr(ccm_send, "_wait_for_target_idle",
                            lambda *a, **k: waited.append(k.get("window_id"))
                            or "SHELL")
        with patch("ccm_core.tmux_cmd", return_value=""), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["dup", "--start", "hello"])
        assert waited == ["@9"]


class TestPaneThatLeftItsWindow:
    def _panes(self, monkeypatch, panes, pane_window):
        import ccm_send
        from ccm_pane_state import PaneInfo
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")
        monkeypatch.setattr(
            ccm_send, "enumerate_window_panes",
            lambda target, ps: [PaneInfo(p, "100", True, "claude", False, "200")
                                for p in panes])
        monkeypatch.setattr(
            ccm_send, "_window_id_of",
            lambda target: target if target.startswith("@") else pane_window)
        return ccm_send

    @pytest.mark.parametrize("panes,pane_window,expected", [
        (["%82"], "@12", "UNPLACED"),  # moved; its old window still there
        ([], "@12", "UNPLACED"),       # moved; its old window gone with it
        ([], "", "UNPLACED"),          # whereabouts unknown, window unread
        (["%82"], "", "UNPLACED"),     # whereabouts unknown, window read
        (["%82"], "@9", None),         # in the window by its own id
    ])
    def test_recheck_tells_a_moved_pane(self, monkeypatch, panes,
                                        pane_window, expected):
        ccm_send = self._panes(monkeypatch, panes, pane_window)
        assert ccm_send._recheck_delivery_state("@9", "%51") == expected

    def test_recheck_of_a_window_target_is_not_a_move(self, monkeypatch):
        ccm_send = self._panes(monkeypatch, ["%82"], "@12")
        assert ccm_send._recheck_delivery_state("@9", "@9") is None

    @pytest.mark.parametrize("panes,pane_window", [
        (["%82"], "@12"), ([], "@12"), (["%82"], ""), ([], "")])
    def test_send_types_nothing_into_a_moved_pane(self, monkeypatch, tmp_path,
                                                  panes, pane_window):
        listed = [ccm_core.Project(win_target="0:9", win_idx="9", name="dup",
                                   directory=str(tmp_path), state="IDLE",
                                   window_id="@9")]
        t, ccm_send, fake_tmux, queued, _calls = TestSendKeepsItsWindow()._setup(
            monkeypatch, tmp_path, listed, [])
        self._panes(monkeypatch, panes, pane_window)
        monkeypatch.setattr(ccm_send, "_resolve_delivery_pane",
                            lambda target: ("%51", "claude"))
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux) as tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["dup", "hello"])
        assert queued == []
        assert t._typed(tmux) == []


class TestSpoolTypesOnlyIntoTheSettledWindow:
    def _deliver(self, tmp_path, monkeypatch, in_window=True, fail=None):
        import ccm_send
        import ccm_spool
        monkeypatch.setattr(ccm_spool, "SPOOL_ROOT", str(tmp_path / "spool"))
        ccm_spool.enqueue("dup", "tester", "hello")
        pdir = os.path.join(ccm_spool.SPOOL_ROOT, "dup")
        monkeypatch.setattr(ccm_spool, "_deliverable_pane",
                            lambda target, expected_pane=None: ("%51", None))
        monkeypatch.setattr(ccm_send, "pane_in_window",
                            lambda pane, window: in_window)
        typed = []

        def send_keys(pane, *keys, label="", checked=False):
            # `fail` names the keystroke tmux refuses: the body's first
            # line or the final Enter. Unchecked keys never report it.
            if checked and (fail == "body" and "-l" in keys
                            or fail == "enter" and keys == ("Enter",)):
                raise OSError("tmux did not confirm send-keys")
            typed.append(keys)
        monkeypatch.setattr(ccm_send, "_send_keys", send_keys)
        monkeypatch.setattr(ccm_send, "held_after_submit",
                            lambda pane, **kw: False)
        project = TestSpoolForSecondWindow()._p("dup", "IDLE", "0:9", "@9")
        result = ccm_spool._deliver(project, pdir, ccm_spool._pending(pdir))
        return ccm_spool, pdir, result, typed

    def test_pane_moved_after_it_was_chosen_holds(self, tmp_path, monkeypatch):
        spool, pdir, result, typed = self._deliver(
            tmp_path, monkeypatch, in_window=False)
        assert result is False
        assert typed == []
        assert len(spool._pending(pdir)) == 1

    @pytest.mark.parametrize("fail", ["body", "enter"])
    def test_keys_tmux_refused_leave_no_second_copy(
            self, tmp_path, monkeypatch, fail):
        spool, pdir, result, typed = self._deliver(
            tmp_path, monkeypatch, fail=fail)
        assert result is False
        assert not os.path.isdir(os.path.join(pdir, "delivered"))
        if fail == "body":
            assert ("Enter",) not in typed
        # What arrived is in the input box, for its user to send or clear.
        assert spool._pending(pdir) == []
        assert spool.spool_summary()["held"] == 1

    def test_settled_pane_delivers(self, tmp_path, monkeypatch):
        spool, pdir, result, typed = self._deliver(tmp_path, monkeypatch)
        assert result is True
        assert typed
        assert spool._pending(pdir) == []


class TestSpoolRechecksUnderLock:
    def test_name_moved_while_an_earlier_queue_was_delivered(
            self, tmp_path, monkeypatch):
        import ccm_spool
        monkeypatch.setattr(ccm_spool, "SPOOL_ROOT", str(tmp_path / "spool"))
        windows = {"a": {"@1"}, "demo": {"@9"}}
        delivered = []

        def deliver(project, pdir, batch):
            delivered.append(project.name)
            for m in batch:
                os.remove(os.path.join(pdir, m))
            windows["demo"] = {"@9", "@12"}
        monkeypatch.setattr(ccm_spool, "_deliver", deliver)
        p = TestSpoolForSecondWindow()._p
        ccm_spool.enqueue("a", "tester", "x")
        ccm_spool.enqueue("demo", "tester", "y")
        ccm_spool.reconcile_spools(
            [p("a", "IDLE", "0:1", "@1"), p("demo", "IDLE", "0:9", "@9")],
            registry=lambda: {k: set(v) for k, v in windows.items()},
            resolve=lambda w, n: None)
        assert delivered == ["a"]
        assert len(_pending_in(tmp_path, "demo")) == 1


class TestStartWaitAfterAFailedDetection:
    def test_a_failed_poll_restarts_the_ready_second(self, monkeypatch, tmp_path):
        import ccm_send
        seq = [False, True, False, False, False, False]
        polls = []

        def build(fast=False, window_id=None, **_kw):
            failed = seq[len(polls)] if len(polls) < len(seq) else False
            polls.append(1)
            return [ccm_core.Project(win_target="0:9", win_idx="9", name="dup",
                                     directory=str(tmp_path), state="IDLE",
                                     window_id="@9", detect_failed=failed)]
        monkeypatch.setattr(ccm_core, "build_project_list", build)
        monkeypatch.setattr(ccm_send, "_start_composer_ready", lambda t: True)
        clock = [1000.0]
        monkeypatch.setattr(ccm_send.time, "time", lambda: clock[0])
        monkeypatch.setattr(ccm_send.time, "sleep",
                            lambda s: clock.__setitem__(0, clock[0] + s))
        assert ccm_send._wait_for_target_idle(
            "dup", timeout_sec=10, pane_target="%9", window_id="@9") == "IDLE"
        assert len(polls) == 5


class TestPaneInWindow:
    @pytest.mark.parametrize("answers,window,expected", [
        ({"%51": "@9"}, "@9", True),
        ({"%51": "@12"}, "@9", False),
        ({"%51": ""}, "@9", False),
        ({"%51": "@9", "0:9": "@9"}, "0:9", True),
        ({"%51": "@9", "0:9": ""}, "0:9", False),
    ])
    def test_answers_by_tmux_window_id(self, answers, window, expected):
        import ccm_send

        def tmux(*args):
            assert args[:3] == ("display-message", "-p", "-t")
            return answers.get(args[3], "")
        with patch.object(ccm_core, "tmux_cmd", side_effect=tmux):
            assert ccm_send.pane_in_window("%51", window) is expected
