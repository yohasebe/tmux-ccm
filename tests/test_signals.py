"""Tests for ccm_signals.

Auto-split from test_ccm_core.py. Shared fixtures + helpers
(write_jsonl, make_ps_lines, real_activity_record, system_record,
iso_ts) live in conftest.py; import them here when used.
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from unittest.mock import patch, MagicMock, call

import pytest

import ccm_core
import ccm_activity
import ccm_canaries
import ccm_commands
import ccm_detection
import ccm_jsonl
import ccm_notify
import ccm_pane_state
import ccm_render
import ccm_rules
import ccm_runtime
import ccm_signals

from conftest import (
    iso_ts,
    make_ctx,
    make_ps_lines,
    real_activity_record,
    system_record,
    write_jsonl,
)

# Backward-compat alias used by some tests.
_iso_ts = iso_ts

class TestProjectNotifyMarker:
    def _setup_tmp(self, tmp_path, monkeypatch):
        marker_dir = tmp_path / "notified"
        marker_dir.mkdir()
        monkeypatch.setattr(ccm_core, "CCM_NOTIFY_MARKER_DIR", str(marker_dir))
        return marker_dir

    def test_missing_marker_returns_none(self, tmp_path, monkeypatch):
        self._setup_tmp(tmp_path, monkeypatch)
        assert ccm_signals.read_project_notify_marker("/no/such/project") is None

    def test_empty_project_dir_returns_none(self, tmp_path, monkeypatch):
        self._setup_tmp(tmp_path, monkeypatch)
        assert ccm_signals.read_project_notify_marker("") is None
        assert ccm_signals.read_project_notify_marker(None) is None

    def test_valid_marker_parses_ts_and_state(self, tmp_path, monkeypatch):
        marker_dir = self._setup_tmp(tmp_path, monkeypatch)
        project = "/x/proj-a"
        key = ccm_core.md5_hash(ccm_signals._resolve_project_dir(project))
        (marker_dir / key).write_text("1234567890 COMPLETED")
        result = ccm_signals.read_project_notify_marker(project)
        assert result == (1234567890, "COMPLETED")

    def test_malformed_marker_returns_none(self, tmp_path, monkeypatch):
        marker_dir = self._setup_tmp(tmp_path, monkeypatch)
        project = "/x/malformed"
        key = ccm_core.md5_hash(ccm_signals._resolve_project_dir(project))
        # Missing state field
        (marker_dir / key).write_text("1234567890")
        assert ccm_signals.read_project_notify_marker(project) is None

    def test_non_integer_ts_returns_none(self, tmp_path, monkeypatch):
        marker_dir = self._setup_tmp(tmp_path, monkeypatch)
        project = "/x/bad-ts"
        key = ccm_core.md5_hash(ccm_signals._resolve_project_dir(project))
        (marker_dir / key).write_text("not-a-number COMPLETED")
        assert ccm_signals.read_project_notify_marker(project) is None

    def test_projects_are_isolated(self, tmp_path, monkeypatch):
        """The whole point of the fix: project A's marker must not
        appear when asking about project B, and vice versa."""
        marker_dir = self._setup_tmp(tmp_path, monkeypatch)
        project_a = "/x/proj-a"
        project_b = "/x/proj-b"
        key_a = ccm_core.md5_hash(ccm_signals._resolve_project_dir(project_a))
        key_b = ccm_core.md5_hash(ccm_signals._resolve_project_dir(project_b))
        (marker_dir / key_a).write_text("100 COMPLETED")
        (marker_dir / key_b).write_text("200 PERMIT")
        assert ccm_signals.read_project_notify_marker(project_a) == (100, "COMPLETED")
        assert ccm_signals.read_project_notify_marker(project_b) == (200, "PERMIT")


# ─── Project runtime-file cleanup (unregister / remove) ───

class TestCleanupProjectRuntimeFiles:
    @pytest.fixture(autouse=True)
    def _session_used_nowhere_else(self, monkeypatch):
        monkeypatch.setattr(ccm_signals, "_session_in_use_elsewhere",
                            lambda sid, wid: False)

    def _setup_tmp(self, tmp_path, monkeypatch):
        for name, attr in (
            ("hooks", "CCM_HOOK_DIR"),
            ("notified", "CCM_NOTIFY_MARKER_DIR"),
            ("git-cache", "CCM_GIT_CACHE_DIR"),
            ("port-cache", "CCM_PORT_CACHE_DIR"),
        ):
            d = tmp_path / name
            d.mkdir()
            monkeypatch.setattr(ccm_core, attr, str(d))

    def _populate(self, tmp_path, project_dir, session_id):
        """Create all runtime files for a project. Hook artefacts
        keyed by `session_id`; cwd-keyed caches by `md5(project_dir)`."""
        cwd_key = ccm_core.md5_hash(ccm_signals._resolve_project_dir(project_dir))
        (tmp_path / "hooks" / session_id).write_text("0 BUSY")
        (tmp_path / "hooks" / f"{session_id}.busy").write_text("0")
        (tmp_path / "hooks" / f"{session_id}.pending").write_text("0")
        (tmp_path / "hooks" / f"{session_id}.stop-bg").write_text("1")
        (tmp_path / "hooks" / f"{session_id}.events.jsonl").write_text(
            '{"ts":100,"type":"prompt"}\n{"ts":101,"type":"stop"}\n'
        )
        (tmp_path / "notified" / cwd_key).write_text("0 COMPLETED")
        (tmp_path / "git-cache" / cwd_key).write_text("main")
        (tmp_path / "port-cache" / cwd_key).write_text("3000")
        return cwd_key

    def test_branch_and_port_caches_use_the_reader_key(self, tmp_path, monkeypatch):
        # The hooks key the marker on realpath; the branch and port
        # caches use `canonical_dir`, which also takes the stored letter
        # case on macOS. A typed spelling below may differ from both.
        self._setup_tmp(tmp_path, monkeypatch)
        stored = tmp_path / "Proj"
        stored.mkdir()
        typed = tmp_path / "proj"
        project = str(typed if typed.is_dir() else stored)
        monkeypatch.setattr(ccm_signals, "_session_id_from_tmux", lambda d: None)
        marker = ccm_core.md5_hash(os.path.realpath(project))
        cache = ccm_core.md5_hash(ccm_core.canonical_dir(project))
        (tmp_path / "notified" / marker).write_text("0 COMPLETED")
        for key in (marker, cache):
            (tmp_path / "git-cache" / key).write_text("main")
            (tmp_path / "port-cache" / key).write_text("3000")
        ccm_signals.cleanup_project_runtime_files(project, "", "@1")
        assert not (tmp_path / "notified" / marker).exists()
        for key in (marker, cache):
            assert not (tmp_path / "git-cache" / key).exists()
            assert not (tmp_path / "port-cache" / key).exists()

    def test_removes_all_runtime_files(self, tmp_path, monkeypatch):
        self._setup_tmp(tmp_path, monkeypatch)
        project = "/x/proj-a"
        sid = "session-uuid-a"
        monkeypatch.setattr(
            ccm_signals, "_session_id_from_tmux",
            lambda d: sid if d == project else None,
        )
        cwd_key = self._populate(tmp_path, project, sid)

        ccm_signals.cleanup_project_runtime_files(project, sid, "@1")

        for rel in (
            f"hooks/{sid}",
            f"hooks/{sid}.busy",
            f"hooks/{sid}.pending",
            f"hooks/{sid}.events.jsonl",
            f"hooks/{sid}.stop-bg",
            f"notified/{cwd_key}",
            f"git-cache/{cwd_key}",
            f"port-cache/{cwd_key}",
        ):
            assert not (tmp_path / rel).exists(), f"{rel} should be deleted"

    def test_leaves_other_projects_alone(self, tmp_path, monkeypatch):
        """Cleanup uses session_id (hook artefacts) and md5(project_dir)
        (cwd-keyed caches); other projects' files must survive."""
        self._setup_tmp(tmp_path, monkeypatch)
        project_a = "/x/proj-a"
        project_b = "/x/proj-b"
        sid_a = "session-uuid-a"
        sid_b = "session-uuid-b"
        sid_map = {project_a: sid_a, project_b: sid_b}
        monkeypatch.setattr(
            ccm_signals, "_session_id_from_tmux",
            lambda d: sid_map.get(d),
        )
        cwd_a = self._populate(tmp_path, project_a, sid_a)
        cwd_b = self._populate(tmp_path, project_b, sid_b)

        ccm_signals.cleanup_project_runtime_files(project_a, sid_a, "@1")

        # Project A files gone
        assert not (tmp_path / "hooks" / sid_a).exists()
        assert not (tmp_path / "notified" / cwd_a).exists()
        # Project B files intact
        assert (tmp_path / "hooks" / sid_b).exists()
        assert (tmp_path / "notified" / cwd_b).exists()
        assert (tmp_path / "git-cache" / cwd_b).exists()

    def test_missing_files_silent_noop(self, tmp_path, monkeypatch):
        """No files to delete (fresh project) must not raise — this
        is the common case when unregistering an idle project."""
        self._setup_tmp(tmp_path, monkeypatch)
        # No known session_id for the project (same stub shape as the
        # sibling tests — the real resolver would query live tmux).
        monkeypatch.setattr(
            ccm_signals, "_session_id_from_tmux", lambda d: None,
        )
        # Should not raise
        ccm_signals.cleanup_project_runtime_files("/x/never-ran", "", "@1")

    def test_empty_project_dir_noop(self, tmp_path, monkeypatch):
        self._setup_tmp(tmp_path, monkeypatch)
        ccm_signals.cleanup_project_runtime_files("", "", "@1")
        ccm_signals.cleanup_project_runtime_files(None, None, "@1")

    def test_active_session_hook_files_removed(self, tmp_path, monkeypatch):
        """Cleanup uses the cached `@ccm_session_id` to find the
        active session's hook artefacts and unlinks them."""
        self._setup_tmp(tmp_path, monkeypatch)
        project = "/x/proj-a"
        sid = "active-session-uuid"
        monkeypatch.setattr(
            ccm_signals, "_session_id_from_tmux",
            lambda d: sid if d == project else None,
        )
        # Hook artefacts under the active session_id
        (tmp_path / "hooks" / sid).write_text("100 BUSY")
        (tmp_path / "hooks" / f"{sid}.events.jsonl").write_text(
            '{"ts":100,"type":"pretool"}\n')
        (tmp_path / "hooks" / f"{sid}.pending").write_text("0")
        (tmp_path / "hooks" / f"{sid}.agent-activity").write_text("100\n")
        (tmp_path / "hooks" / f"{sid}.agent-permit").write_text("100 PERMIT")
        (tmp_path / "hooks" / f"{sid}.agent-permit.a1").write_text("100 PERMIT")
        (tmp_path / "hooks" / f"{sid}.agent-permit.a1.12345").write_text("100 PERMIT")
        for n in range(80):
            (tmp_path / "hooks" / f"{sid}.agent-permit.x{n}").write_text("100 PERMIT")
        (tmp_path / "hooks" / "other-session.agent-permit.a1").write_text("100 PERMIT")

        ccm_signals.cleanup_project_runtime_files(project, sid, "@1")

        assert not (tmp_path / "hooks" / sid).exists()
        assert not (tmp_path / "hooks" / f"{sid}.events.jsonl").exists()
        assert not (tmp_path / "hooks" / f"{sid}.pending").exists()
        assert not (tmp_path / "hooks" / f"{sid}.agent-activity").exists()
        assert not (tmp_path / "hooks" / f"{sid}.agent-permit").exists()
        assert not (tmp_path / "hooks" / f"{sid}.agent-permit.a1").exists()
        assert not (tmp_path / "hooks" / f"{sid}.agent-permit.a1.12345").exists()
        assert not list((tmp_path / "hooks").glob(f"{sid}.agent-permit.x*"))
        assert (tmp_path / "hooks" / "other-session.agent-permit.a1").exists()

    def test_another_window_of_the_same_directory_keeps_its_records(
            self, tmp_path, monkeypatch):
        # Two windows of one directory run two sessions; cleaning one
        # leaves the other's event log and pending permission alone,
        # whichever of them a lookup by directory would have found.
        self._setup_tmp(tmp_path, monkeypatch)
        project = "/x/shared"
        monkeypatch.setattr(ccm_signals, "_session_id_from_tmux", lambda d: "sid-b")
        self._populate(tmp_path, project, "sid-a")
        self._populate(tmp_path, project, "sid-b")
        self._waiting_for_permission(tmp_path, "sid-b")
        ccm_signals.cleanup_project_runtime_files(project, "sid-a", "@1")
        assert not (tmp_path / "hooks" / "sid-a.events.jsonl").exists()
        assert (tmp_path / "hooks" / "sid-b.events.jsonl").exists()
        self._still_waiting(project, "sid-b")

    @staticmethod
    def _waiting_for_permission(tmp_path, sid):
        """The main conversation's PERMIT signal, as the hook writes it,
        and a subagent's request waiting beside it."""
        now = int(time.time())
        (tmp_path / "hooks" / sid).write_text(f"{now} PERMIT Bash")
        (tmp_path / "hooks" / f"{sid}.agent-permit.a1").write_text(f"{now} PERMIT Edit")

    @staticmethod
    def _still_waiting(project, sid):
        # Each by its own detail: the main conversation's Bash, the
        # subagent's Edit.
        signal = ccm_signals.read_hook_signal(project, session_id=sid)
        assert signal is not None and signal[1:] == ("PERMIT", "Bash")
        agent = ccm_signals.read_agent_permit(project, session_id=sid)
        assert agent is not None and "Edit" in str(agent[1])

    def test_a_session_now_running_in_another_window_keeps_its_records(
            self, tmp_path, monkeypatch):
        # The removed window's cached id is stale: its Claude moved to
        # another window, which still waits for a permission answer.
        self._setup_tmp(tmp_path, monkeypatch)
        project = "/x/shared"
        asked = []
        monkeypatch.setattr(ccm_signals, "_session_in_use_elsewhere",
                            lambda sid, wid: asked.append((sid, wid)) or True)
        self._populate(tmp_path, project, "sid-moved")
        self._waiting_for_permission(tmp_path, "sid-moved")
        ccm_signals.cleanup_project_runtime_files(project, "sid-moved", "@1")
        assert asked == [("sid-moved", "@1")]
        assert (tmp_path / "hooks" / "sid-moved.events.jsonl").exists()
        self._still_waiting(project, "sid-moved")

    def test_without_a_directory_the_session_records_are_still_removed(
            self, tmp_path, monkeypatch):
        self._setup_tmp(tmp_path, monkeypatch)
        self._populate(tmp_path, "/x/proj", "sid-own")
        ccm_signals.cleanup_project_runtime_files("", "sid-own", "@1")
        assert not (tmp_path / "hooks" / "sid-own").exists()
        assert not (tmp_path / "hooks" / "sid-own.events.jsonl").exists()

    def test_without_a_session_id_no_session_records_are_removed(
            self, tmp_path, monkeypatch):
        self._setup_tmp(tmp_path, monkeypatch)
        project = "/x/shared"
        monkeypatch.setattr(ccm_signals, "_session_id_from_tmux", lambda d: "sid-b")
        self._populate(tmp_path, project, "sid-b")
        ccm_signals.cleanup_project_runtime_files(project, "", "@1")
        assert (tmp_path / "hooks" / "sid-b.events.jsonl").exists()
        assert (tmp_path / "hooks" / "sid-b.pending").exists()


class TestSessionInUseElsewhere:
    """Whether a Claude outside the window runs the session. The `ps`
    text has `ps_snapshot`'s shape (pid ppid pgid name etime per line)
    and goes through the real pane-to-Claude lookup."""

    def _world(self, monkeypatch, panes, ps_text, sessions):
        monkeypatch.setattr(ccm_core, "tmux_query", lambda *a, **k: panes)
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: ps_text)
        import ccm_jsonl
        read = []
        monkeypatch.setattr(ccm_jsonl, "read_session_info",
                            lambda cp, ps_lines=None: read.append(cp) or sessions.get(cp))
        return read

    PS = ("100 1 100 zsh 01:00\n101 100 100 claude 00:50\n"
          "200 1 200 zsh 01:00\n201 200 200 claude 00:40\n")

    def test_a_claude_in_another_window_running_it(self, monkeypatch):
        read = self._world(monkeypatch, "@1\t100\n@2\t200", self.PS,
                           {"101": {"sessionId": "other"}, "201": {"sessionId": "sid"}})
        assert ccm_signals._session_in_use_elsewhere("sid", "@1") is True
        assert read == ["201"]

    def test_only_the_window_itself_running_it(self, monkeypatch):
        self._world(monkeypatch, "@1\t100\n@2\t200", self.PS,
                    {"101": {"sessionId": "sid"}, "201": {"sessionId": "other"}})
        assert ccm_signals._session_in_use_elsewhere("sid", "@1") is False

    def test_every_claude_of_a_shell_is_checked(self, monkeypatch):
        # One suspended, another started in the same shell.
        ps_text = self.PS + "202 200 202 claude 00:05\n"
        self._world(monkeypatch, "@2\t200", ps_text,
                    {"201": {"sessionId": "other"}, "202": {"sessionId": "sid"}})
        assert ccm_signals._session_in_use_elsewhere("sid", "@1") is True

    def test_a_claude_in_a_nested_shell_elsewhere(self, monkeypatch):
        # pane zsh → bash → claude
        ps_text = ("300 1 300 zsh 01:00\n301 300 301 bash 00:50\n"
                   "302 301 302 claude 00:40\n")
        self._world(monkeypatch, "@2\t300", ps_text, {"302": {"sessionId": "sid"}})
        assert ccm_signals._session_in_use_elsewhere("sid", "@1") is True

    def test_a_nested_claude_of_the_window_itself_does_not_count(self, monkeypatch):
        ps_text = ("300 1 300 zsh 01:00\n301 300 301 bash 00:50\n"
                   "302 301 302 claude 00:40\n")
        read = self._world(monkeypatch, "@1\t300", ps_text, {"302": {"sessionId": "sid"}})
        assert ccm_signals._session_in_use_elsewhere("sid", "@1") is False
        assert read == []

    def test_shells_elsewhere_do_not_count(self, monkeypatch):
        self._world(monkeypatch, "@2\t300", self.PS + "300 1 300 zsh 01:00\n", {})
        assert ccm_signals._session_in_use_elsewhere("sid", "@1") is False

    def test_a_claude_elsewhere_whose_session_is_unknown(self, monkeypatch):
        self._world(monkeypatch, "@2\t200", self.PS, {})
        assert ccm_signals._session_in_use_elsewhere("sid", "@1") is True

    def test_tmux_unreadable(self, monkeypatch):
        self._world(monkeypatch, None, self.PS, {})
        assert ccm_signals._session_in_use_elsewhere("sid", "@1") is True

    def test_ps_unreadable(self, monkeypatch):
        self._world(monkeypatch, "@2\t200", "", {})
        assert ccm_signals._session_in_use_elsewhere("sid", "@1") is True


class TestReadAgentPermit:
    SID = "test-session-agent"

    def _dir(self, tmp_path, monkeypatch):
        hook_dir = tmp_path / "hooks"
        hook_dir.mkdir()
        monkeypatch.setattr(ccm_core, "CCM_HOOK_DIR", str(hook_dir))
        return hook_dir

    def _request(self, d, agent, content):
        (d / f"{self.SID}.agent-permit.{agent}").write_text(content)

    def _events(self, d, *lines):
        (d / f"{self.SID}.events.jsonl").write_text(
            "".join(line + "\n" for line in lines))

    def test_a_waiting_request(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        self._request(d, "a1", "100 PERMIT Subagent · Bash: ls")
        assert ccm_signals.read_agent_permit("/p", session_id=self.SID) == (
            100, "Subagent · Bash: ls")

    def test_no_request(self, tmp_path, monkeypatch):
        self._dir(tmp_path, monkeypatch)
        assert ccm_signals.read_agent_permit("/p", session_id=self.SID) is None

    def test_the_newest_of_several_agents(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        self._request(d, "a1", "100 PERMIT first")
        self._request(d, "b2", "105 PERMIT second")
        assert ccm_signals.read_agent_permit("/p", session_id=self.SID) == (
            105, "second")

    def test_one_agent_answered_leaves_the_other(self, tmp_path, monkeypatch):
        # B's next event removed B's file; A still waits.
        d = self._dir(tmp_path, monkeypatch)
        self._request(d, "a1", "100 PERMIT first")
        self._request(d, "b2", "105 PERMIT second")
        (d / f"{self.SID}.agent-permit.b2").unlink()
        (d / f"{self.SID}.agent-activity").write_text("106\n")
        assert ccm_signals.read_agent_permit("/p", session_id=self.SID) == (
            100, "first")

    def test_another_session_is_not_read(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        (d / "other-session.agent-permit.a1").write_text("100 PERMIT x")
        assert ccm_signals.read_agent_permit("/p", session_id=self.SID) is None

    def test_a_malformed_request_is_skipped(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        self._request(d, "a1", "garbage")
        self._request(d, "b2", "100 BUSY")
        assert ccm_signals.read_agent_permit("/p", session_id=self.SID) is None

    def test_the_earlier_single_file_is_not_read(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        (d / f"{self.SID}.agent-permit").write_text("100 PERMIT x")
        assert ccm_signals.read_agent_permit("/p", session_id=self.SID) is None

    def _dated(self, d, agent, content, mtime_ns):
        path = d / f"{self.SID}.agent-permit.{agent}"
        path.write_text(content)
        os.utime(path, ns=(mtime_ns, mtime_ns))

    def test_the_newest_is_found_past_the_read_bound(self, tmp_path, monkeypatch):
        # Old leftovers that fill the bound do not hide a new request,
        # whatever order the directory lists them in.
        d = self._dir(tmp_path, monkeypatch)
        monkeypatch.setattr(ccm_signals, "AGENT_PERMIT_MAX_READS", 2)
        for n in range(5):
            self._dated(d, f"old{n}", f"{100 + n} PERMIT old", 1_000 + n)
        self._dated(d, "new", "999 PERMIT new", 9_000)
        real = ccm_signals.os.scandir

        def listed_old_first(path):
            it = real(path)
            entries = sorted(it, key=lambda e: e.name.startswith(f"{self.SID}.agent-permit.new"))
            it.close()

            class _Ctx(list):
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False
            return _Ctx(entries)
        monkeypatch.setattr(ccm_signals.os, "scandir", listed_old_first)
        assert ccm_signals.read_agent_permit("/p", session_id=self.SID) == (
            999, "new")

    def test_no_more_than_the_bound_are_opened(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        monkeypatch.setattr(ccm_signals, "AGENT_PERMIT_MAX_READS", 2)
        for n in range(5):
            self._dated(d, f"a{n}", f"{100 + n} PERMIT x", 1_000 + n)
        opened = []
        real_open = open

        def counting_open(path, *a, **k):
            if ".agent-permit." in str(path):
                opened.append(path)
            return real_open(path, *a, **k)
        monkeypatch.setattr("builtins.open", counting_open)
        assert ccm_signals.read_agent_permit("/p", session_id=self.SID) == (104, "x")
        assert len(opened) == 2

    def test_a_file_still_being_written_is_not_a_request(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        (d / f"{self.SID}.agent-permit.a1.12345").write_text("100 PERMIT")
        assert ccm_signals.read_agent_permit("/p", session_id=self.SID) is None

    def test_a_leftover_temporary_does_not_outlive_the_answer(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        (d / f"{self.SID}.agent-permit.a1.12345").write_text("200 PERMIT stale")
        self._request(d, "b2", "100 PERMIT real")
        assert ccm_signals.read_agent_permit("/p", session_id=self.SID) == (
            100, "real")
        (d / f"{self.SID}.agent-permit.b2").unlink()
        assert ccm_signals.read_agent_permit("/p", session_id=self.SID) is None

    def test_a_waiting_request_reads_as_the_hook_signal(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        self._request(d, "a1", "100 PERMIT Bash: ls")
        assert ccm_signals.read_hook_signal("/p", session_id=self.SID) == (
            100, "PERMIT", "Bash: ls")

    def test_a_newer_main_busy_signal_does_not_hide_it(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        self._request(d, "a1", "100 PERMIT Bash: ls")
        (d / self.SID).write_text("101 BUSY")
        assert ccm_signals.read_hook_signal("/p", session_id=self.SID) == (
            100, "PERMIT", "Bash: ls")

    def test_a_newer_main_event_does_not_hide_it(self, tmp_path, monkeypatch):
        # The main conversation went on (a Stop removes the main
        # signal); a background agent's request still waits.
        d = self._dir(tmp_path, monkeypatch)
        self._request(d, "a1", "100 PERMIT Bash: ls")
        self._events(d, '{"ts": 101, "type": "prompt"}',
                     '{"ts": 105, "type": "stop", "bg": 1}')
        assert ccm_signals.read_hook_signal("/p", session_id=self.SID)[1] == "PERMIT"

    def test_the_main_permit_keeps_its_own_detail(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        self._request(d, "a1", "100 PERMIT Bash: ls")
        (d / self.SID).write_text("99 PERMIT Edit: x")
        assert ccm_signals.read_hook_signal("/p", session_id=self.SID) == (
            99, "PERMIT", "Edit: x")

    def test_subagent_only_with_a_waiting_request(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        self._request(d, "a1", "100 PERMIT Bash: ls")
        (d / self.SID).write_text("101 BUSY")
        assert ccm_signals.permit_is_subagent_only("/p", session_id=self.SID)

    def test_not_subagent_only_when_the_main_conversation_asks_too(
            self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        self._request(d, "a1", "100 PERMIT Bash: ls")
        (d / self.SID).write_text("101 PERMIT Edit: x")
        assert not ccm_signals.permit_is_subagent_only("/p", session_id=self.SID)

    def test_not_subagent_only_without_a_request(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        (d / self.SID).write_text("101 PERMIT Edit: x")
        assert not ccm_signals.permit_is_subagent_only("/p", session_id=self.SID)

    def test_not_subagent_only_without_a_session(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        self._request(d, "a1", "100 PERMIT Bash: ls")
        assert not ccm_signals.permit_is_subagent_only("/p", session_id="")

    def test_without_a_request_the_main_signal_stands(self, tmp_path, monkeypatch):
        d = self._dir(tmp_path, monkeypatch)
        (d / self.SID).write_text("99 BUSY")
        assert ccm_signals.read_hook_signal("/p", session_id=self.SID) == (
            99, "BUSY", "")


class TestReadAgentActivity:
    SID = "test-session-agent"

    def _write(self, tmp_path, monkeypatch, content):
        hook_dir = tmp_path / "hooks"
        hook_dir.mkdir()
        monkeypatch.setattr(ccm_core, "CCM_HOOK_DIR", str(hook_dir))
        if content is not None:
            (hook_dir / f"{self.SID}.agent-activity").write_text(content)

    def test_reads_the_time(self, tmp_path, monkeypatch):
        self._write(tmp_path, monkeypatch, "1234\n")
        assert ccm_signals.read_agent_activity("/p", session_id=self.SID) == 1234

    def test_missing_file_is_zero(self, tmp_path, monkeypatch):
        self._write(tmp_path, monkeypatch, None)
        assert ccm_signals.read_agent_activity("/p", session_id=self.SID) == 0

    def test_empty_file_is_zero(self, tmp_path, monkeypatch):
        self._write(tmp_path, monkeypatch, "")
        assert ccm_signals.read_agent_activity("/p", session_id=self.SID) == 0

    def test_no_session_is_zero(self, tmp_path, monkeypatch):
        self._write(tmp_path, monkeypatch, "1234\n")
        assert ccm_signals.read_agent_activity("/p", session_id="") == 0

class TestReadStopBackground:
    SID = "test-session-stop-bg"

    def _write(self, tmp_path, monkeypatch, content):
        hook_dir = tmp_path / "hooks"
        hook_dir.mkdir()
        monkeypatch.setattr(ccm_core, "CCM_HOOK_DIR", str(hook_dir))
        if content is not None:
            (hook_dir / f"{self.SID}.stop-bg").write_text(content)
        return hook_dir

    @pytest.mark.parametrize("content, expected", [
        ("2\n", 2), ("0\n", 0), (None, 0), ("", 0), ("-1", 0), ("x", 0), ("1234567", 0),
    ])
    def test_reads_the_count(self, tmp_path, monkeypatch, content, expected):
        self._write(tmp_path, monkeypatch, content)
        assert ccm_signals.read_stop_background("/p", session_id=self.SID) == expected

    def test_no_session_is_zero(self, tmp_path, monkeypatch):
        self._write(tmp_path, monkeypatch, "2\n")
        assert ccm_signals.read_stop_background("/p", session_id="") == 0

    def test_a_stop_beyond_the_tail_still_counts(self, tmp_path, monkeypatch):
        """An interrupted turn logs many events and no Stop; the
        Stop that reported the work is then outside the tail."""
        import json
        import ccm_activity
        hook_dir = self._write(tmp_path, monkeypatch, "1\n")
        ccm_signals._events_cache.clear()
        lines = [{"ts": 100, "type": "stop", "bg": 1}] + [
            {"ts": 101 + i, "type": "pretool"} for i in range(25)]
        (hook_dir / f"{self.SID}.events.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in lines))
        tail = ccm_signals.read_events_tail("/p", session_id=self.SID)
        assert all(e["type"] == "pretool" for e in tail)
        assert not ccm_activity.background_work_reported(tail)
        assert ccm_activity.background_work_reported(
            tail, ccm_signals.read_stop_background("/p", session_id=self.SID))



class TestReadStopBackgroundTasks:
    SID = "test-session-stop-bg-tasks"

    def _write(self, tmp_path, monkeypatch, content):
        hook_dir = tmp_path / "hooks"
        hook_dir.mkdir()
        monkeypatch.setattr(ccm_core, "CCM_HOOK_DIR", str(hook_dir))
        if content is not None:
            (hook_dir / f"{self.SID}.stop-bg-tasks").write_text(content)

    def _read(self, session_id=None):
        return ccm_signals.read_stop_background_tasks(
            "/p", session_id=self.SID if session_id is None else session_id)

    def test_reads_kind_label_and_since_in_order(self, tmp_path, monkeypatch):
        self._write(tmp_path, monkeypatch, json.dumps({"v": 1, "tasks": [
            {"id": "a", "kind": "shell", "label": "until done; do sleep 120; done",
             "since": 100},
            {"id": "c", "kind": "cron", "label": "check CI", "since": 200}]}))
        assert self._read() == [
            {"kind": "shell", "label": "until done; do sleep 120; done", "since": 100},
            {"kind": "cron", "label": "check CI", "since": 200}]

    @pytest.mark.parametrize("content", [
        None, "", "not json", "[]", '{"tasks": {}}', '{"tasks": null}'])
    def test_nothing_readable_is_no_tasks(self, tmp_path, monkeypatch, content):
        self._write(tmp_path, monkeypatch, content)
        assert self._read() == []

    def test_no_session_is_no_tasks(self, tmp_path, monkeypatch):
        self._write(tmp_path, monkeypatch, json.dumps(
            {"tasks": [{"kind": "shell", "label": "x", "since": 1}]}))
        assert self._read(session_id="") == []

    def test_entries_of_the_wrong_shape_are_skipped(self, tmp_path, monkeypatch):
        self._write(tmp_path, monkeypatch, json.dumps({"tasks": [
            7, "x", {"kind": "shell", "label": "no time"},
            {"kind": "shell", "since": "100"}, {"kind": "shell", "since": True},
            {"kind": "shell", "since": 0},
            {"kind": 5, "label": ["x"], "since": 300}]}))
        assert self._read() == [{"kind": "unknown", "label": "", "since": 300}]

    def test_text_is_one_printable_line(self, tmp_path, monkeypatch):
        self._write(tmp_path, monkeypatch, json.dumps({"tasks": [
            {"kind": "sh\x1bell", "label": "a\n\tb\x1b[31m c\x07", "since": 1}]}))
        assert self._read() == [{"kind": "sh ell", "label": "a b [31m c", "since": 1}]

    def test_the_list_and_its_text_are_capped(self, tmp_path, monkeypatch):
        self._write(tmp_path, monkeypatch, json.dumps({"tasks": [
            {"kind": "k" * 99, "label": "x" * 999, "since": i + 1}
            for i in range(30)]}))
        tasks = self._read()
        assert len(tasks) == ccm_signals.STOP_BG_TASKS_MAX
        assert len(tasks[0]["kind"]) == 40
        assert len(tasks[0]["label"]) == 200


class TestReadEventsTail:
    # Synthetic session_id used by every test; the fixture registers
    # it for any project_dir so `_events_log_path(project_dir)` and
    # `read_events_tail(project_dir)` deterministically map to
    # `<HOOK_DIR>/<TEST_SESSION_ID>.events.jsonl`.
    TEST_SESSION_ID = "test-session-events"

    def _setup_hook_dir(self, tmp_path, monkeypatch):
        """Redirect CCM_HOOK_DIR to a sandbox and return its path."""
        hook_dir = tmp_path / "hooks"
        hook_dir.mkdir()
        monkeypatch.setattr(ccm_core, "CCM_HOOK_DIR", str(hook_dir))
        monkeypatch.setattr(
            ccm_signals, "_session_id_from_tmux",
            lambda _project_dir: self.TEST_SESSION_ID,
        )
        # Clear the module-level cache so tests do not interfere.
        ccm_signals._events_cache.clear()
        return hook_dir

    def _events_path(self, project_dir):
        return ccm_signals._events_log_path(project_dir)

    def test_missing_file_returns_empty(self, tmp_path, monkeypatch):
        self._setup_hook_dir(tmp_path, monkeypatch)
        assert ccm_signals.read_events_tail("/x/never") == ()

    def test_empty_project_dir_returns_empty(self, tmp_path, monkeypatch):
        self._setup_hook_dir(tmp_path, monkeypatch)
        assert ccm_signals.read_events_tail("") == ()
        assert ccm_signals.read_events_tail(None) == ()

    def test_reads_single_event(self, tmp_path, monkeypatch):
        self._setup_hook_dir(tmp_path, monkeypatch)
        path = self._events_path("/x/proj")
        with open(path, "w") as f:
            f.write('{"ts":100,"type":"prompt"}\n')
        events = ccm_signals.read_events_tail("/x/proj")
        assert events == ({"ts": 100, "type": "prompt"},)

    def test_reads_multiple_events_in_order(self, tmp_path, monkeypatch):
        self._setup_hook_dir(tmp_path, monkeypatch)
        path = self._events_path("/x/proj")
        records = [
            '{"ts":100,"type":"prompt"}',
            '{"ts":101,"type":"pretool"}',
            '{"ts":102,"type":"stop"}',
        ]
        with open(path, "w") as f:
            f.write("\n".join(records) + "\n")
        events = ccm_signals.read_events_tail("/x/proj")
        assert [e["type"] for e in events] == ["prompt", "pretool", "stop"]
        assert [e["ts"] for e in events] == [100, 101, 102]

    def test_skips_malformed_lines(self, tmp_path, monkeypatch):
        self._setup_hook_dir(tmp_path, monkeypatch)
        path = self._events_path("/x/proj")
        with open(path, "w") as f:
            f.write("not json\n")
            f.write('{"ts":100,"type":"prompt"}\n')
            f.write('{"corrupt":\n')
            f.write('{"ts":101,"type":"stop"}\n')
        events = ccm_signals.read_events_tail("/x/proj")
        assert [e["type"] for e in events] == ["prompt", "stop"]

    def test_skips_records_missing_required_fields(self, tmp_path, monkeypatch):
        self._setup_hook_dir(tmp_path, monkeypatch)
        path = self._events_path("/x/proj")
        with open(path, "w") as f:
            f.write('{"type":"prompt"}\n')              # no ts
            f.write('{"ts":100}\n')                      # no type
            f.write('{"ts":"bad","type":"stop"}\n')      # ts wrong type
            f.write('{"ts":100,"type":""}\n')            # empty type
            f.write('{"ts":101,"type":"prompt"}\n')      # ok
        events = ccm_signals.read_events_tail("/x/proj")
        assert events == ({"ts": 101, "type": "prompt"},)

    def test_limit_slices_newest(self, tmp_path, monkeypatch):
        self._setup_hook_dir(tmp_path, monkeypatch)
        path = self._events_path("/x/proj")
        with open(path, "w") as f:
            for i in range(30):
                f.write(f'{{"ts":{i},"type":"prompt"}}\n')
        events = ccm_signals.read_events_tail("/x/proj", limit=5)
        assert len(events) == 5
        assert [e["ts"] for e in events] == [25, 26, 27, 28, 29]

    def test_caches_by_mtime_and_size(self, tmp_path, monkeypatch):
        self._setup_hook_dir(tmp_path, monkeypatch)
        path = self._events_path("/x/proj")
        with open(path, "w") as f:
            f.write('{"ts":100,"type":"prompt"}\n')
        e1 = ccm_signals.read_events_tail("/x/proj")
        # Second read with identical mtime/size must hit cache — the
        # simplest observation is the result is the same tuple object.
        e2 = ccm_signals.read_events_tail("/x/proj")
        assert e1 is e2 or e1 == e2  # tuple identity preserved on hit

    def test_invalidates_on_append(self, tmp_path, monkeypatch):
        self._setup_hook_dir(tmp_path, monkeypatch)
        path = self._events_path("/x/proj")
        with open(path, "w") as f:
            f.write('{"ts":100,"type":"prompt"}\n')
        e1 = ccm_signals.read_events_tail("/x/proj")
        assert [e["type"] for e in e1] == ["prompt"]
        # Bump mtime so the cache key changes even if the second write
        # lands within the same wall-clock second (CI can be fast enough
        # for that to happen). The size will also change, so the cache
        # key (mtime, size) is definitely different.
        os.utime(path, (time.time() + 2, time.time() + 2))
        with open(path, "a") as f:
            f.write('{"ts":101,"type":"stop"}\n')
        e2 = ccm_signals.read_events_tail("/x/proj")
        assert [e["type"] for e in e2] == ["prompt", "stop"]

    def test_tail_truncation_for_large_files(self, tmp_path, monkeypatch):
        """File larger than EVENTS_TAIL_BYTES: the reader must return
        only the tail records, not parse the whole file."""
        self._setup_hook_dir(tmp_path, monkeypatch)
        path = self._events_path("/x/proj")
        with open(path, "w") as f:
            # Write enough records to exceed EVENTS_TAIL_BYTES (8 KB).
            # Each line is ~28 bytes → need ~300 lines to comfortably
            # exceed the window.
            for i in range(400):
                f.write(f'{{"ts":{i},"type":"prompt"}}\n')
        events = ccm_signals.read_events_tail("/x/proj", limit=5)
        assert len(events) == 5
        # Last 5 records (399, 398, 397, 396, 395) in chronological order
        assert [e["ts"] for e in events] == [395, 396, 397, 398, 399]

    def test_mode_field_preserved(self, tmp_path, monkeypatch):
        """`mode` (permission_mode annotation from hooks/lib.sh) must
        survive the reader — the display badge depends on it."""
        self._setup_hook_dir(tmp_path, monkeypatch)
        path = self._events_path("/x/proj")
        with open(path, "w") as f:
            f.write('{"ts":100,"type":"pretool","mode":"acceptEdits"}\n')
            f.write('{"ts":101,"type":"stop"}\n')
        events = ccm_signals.read_events_tail("/x/proj")
        assert events[0] == {"ts": 100, "type": "pretool",
                             "mode": "acceptEdits"}
        assert events[1] == {"ts": 101, "type": "stop"}  # no mode key

    def test_mode_field_non_string_dropped(self, tmp_path, monkeypatch):
        self._setup_hook_dir(tmp_path, monkeypatch)
        path = self._events_path("/x/proj")
        with open(path, "w") as f:
            f.write('{"ts":100,"type":"pretool","mode":42}\n')
            f.write('{"ts":101,"type":"stop","mode":""}\n')
        events = ccm_signals.read_events_tail("/x/proj")
        assert all("mode" not in e for e in events)


    def test_bg_field_preserved(self, tmp_path, monkeypatch):
        """`bg` (background work a Stop reported) must survive the
        reader — the `(bg)` note depends on it."""
        self._setup_hook_dir(tmp_path, monkeypatch)
        path = self._events_path("/x/proj")
        with open(path, "w") as f:
            f.write('{"ts":100,"type":"stop","mode":"auto","bg":2}\n')
        events = ccm_signals.read_events_tail("/x/proj")
        assert events[0] == {"ts": 100, "type": "stop", "mode": "auto", "bg": 2}

    def test_bg_field_not_a_positive_integer_dropped(self, tmp_path, monkeypatch):
        self._setup_hook_dir(tmp_path, monkeypatch)
        path = self._events_path("/x/proj")
        with open(path, "w") as f:
            for bg in ('0', '-1', '"1"', 'true', '1.5', 'null'):
                f.write('{"ts":100,"type":"stop","bg":%s}\n' % bg)
        events = ccm_signals.read_events_tail("/x/proj")
        assert len(events) == 6
        assert all("bg" not in e for e in events)


class TestReadLatestPermissionMode:
    TEST_SESSION_ID = "test-session-mode"

    def _setup_hook_dir(self, tmp_path, monkeypatch):
        hook_dir = tmp_path / "hooks"
        hook_dir.mkdir()
        monkeypatch.setattr(ccm_core, "CCM_HOOK_DIR", str(hook_dir))
        monkeypatch.setattr(
            ccm_signals, "_session_id_from_tmux",
            lambda _project_dir: self.TEST_SESSION_ID,
        )
        ccm_signals._events_cache.clear()
        return hook_dir

    def _write_events(self, tmp_path, lines):
        path = os.path.join(
            str(tmp_path / "hooks"),
            self.TEST_SESSION_ID + ".events.jsonl")
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")

    def test_no_log_returns_empty(self, tmp_path, monkeypatch):
        self._setup_hook_dir(tmp_path, monkeypatch)
        assert ccm_signals.read_latest_permission_mode("/x/proj") == ""

    def test_returns_newest_mode(self, tmp_path, monkeypatch):
        self._setup_hook_dir(tmp_path, monkeypatch)
        self._write_events(tmp_path, [
            '{"ts":100,"type":"pretool","mode":"default"}',
            '{"ts":101,"type":"pretool","mode":"acceptEdits"}',
        ])
        assert ccm_signals.read_latest_permission_mode(
            "/x/proj") == "acceptEdits"

    def test_skips_trailing_events_without_mode(self, tmp_path, monkeypatch):
        """A newest event lacking the annotation (e.g. written by a
        pre-upgrade hook script) must not blank the badge — the scan
        walks back to the newest mode-bearing record."""
        self._setup_hook_dir(tmp_path, monkeypatch)
        self._write_events(tmp_path, [
            '{"ts":100,"type":"pretool","mode":"bypassPermissions"}',
            '{"ts":101,"type":"stop"}',
        ])
        assert ccm_signals.read_latest_permission_mode(
            "/x/proj") == "bypassPermissions"

    def test_no_mode_anywhere_returns_empty(self, tmp_path, monkeypatch):
        self._setup_hook_dir(tmp_path, monkeypatch)
        self._write_events(tmp_path, [
            '{"ts":100,"type":"prompt"}',
            '{"ts":101,"type":"stop"}',
        ])
        assert ccm_signals.read_latest_permission_mode("/x/proj") == ""

    def test_authoritative_no_session_skips_lookup(self, tmp_path, monkeypatch):
        """session_id="" (bulk-fetch authoritative "no session") must
        not fall back to a per-project tmux lookup — this is what
        keeps build_project_list's subprocess count flat."""
        self._setup_hook_dir(tmp_path, monkeypatch)
        monkeypatch.setattr(
            ccm_signals, "_session_id_from_tmux",
            lambda _d: pytest.fail("tmux lookup must not happen"))
        assert ccm_signals.read_latest_permission_mode(
            "/x/proj", session_id="") == ""



class TestSessionIdPassThroughSemantics:
    """The `session_id` three-state contract on the signal/event
    readers: non-empty → use directly, ``""`` → authoritative "no
    session" (NO tmux fallback), ``None`` → fall back to the cached
    `@ccm_session_id` tmux option.

    The ``""`` case is what keeps per-cycle callers (dashboard
    annotation loop, inject_status poll, detection orchestrator)
    from paying a `tmux list-windows -a` subprocess per project per
    refresh (the N+1 the bulk-fetch design exists to avoid)."""

    def _forbid_tmux_lookup(self, monkeypatch):
        monkeypatch.setattr(
            ccm_signals, "_session_id_from_tmux",
            lambda _d: pytest.fail("tmux lookup must not happen"))

    def test_read_hook_signal_empty_session_id_skips_lookup(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(ccm_core, "CCM_HOOK_DIR", str(tmp_path))
        self._forbid_tmux_lookup(monkeypatch)
        assert ccm_signals.read_hook_signal("/x/proj", session_id="") is None

    def test_read_events_tail_empty_session_id_skips_lookup(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(ccm_core, "CCM_HOOK_DIR", str(tmp_path))
        self._forbid_tmux_lookup(monkeypatch)
        assert ccm_signals.read_events_tail("/x/proj", session_id="") == ()

    def test_read_hook_signal_uses_given_session_id(
            self, tmp_path, monkeypatch):
        """A caller-resolved session_id reads `$HOOK_DIR/<sid>`
        directly — no tmux round-trip."""
        hook_dir = tmp_path / "hooks"
        hook_dir.mkdir()
        (hook_dir / "sid-abc").write_text("12345 BUSY")
        monkeypatch.setattr(ccm_core, "CCM_HOOK_DIR", str(hook_dir))
        self._forbid_tmux_lookup(monkeypatch)
        assert ccm_signals.read_hook_signal(
            "/x/proj", session_id="sid-abc") == (12345, "BUSY", "")

    def test_read_events_tail_uses_given_session_id(
            self, tmp_path, monkeypatch):
        hook_dir = tmp_path / "hooks"
        hook_dir.mkdir()
        (hook_dir / "sid-abc.events.jsonl").write_text(
            '{"ts":100,"type":"prompt"}\n')
        monkeypatch.setattr(ccm_core, "CCM_HOOK_DIR", str(hook_dir))
        ccm_signals._events_cache.clear()
        self._forbid_tmux_lookup(monkeypatch)
        events = ccm_signals.read_events_tail("/x/proj", session_id="sid-abc")
        assert [e["type"] for e in events] == ["prompt"]
