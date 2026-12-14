"""Tests for ccm_core.py — state detection, helpers, and batch tmux commands."""

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from unittest.mock import patch, MagicMock, call

import subprocess

import pytest

# Add lib to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import ccm_core
import ccm_activity
import ccm_pane_state
import ccm_commands
import ccm_detection
import ccm_render
import ccm_rules
import ccm_canaries
import ccm_jsonl
import ccm_notify
import ccm_signals


# ─── Fixtures ───

@pytest.fixture(autouse=True)
def reset_state():
    """Reset any module-level state between tests."""
    yield


def _iso_ts(unix_ts):
    """Format a unix timestamp as the ISO 8601 string Claude Code writes
    into JSONL records (UTC, milliseconds, trailing Z)."""
    return datetime.fromtimestamp(unix_ts, tz=timezone.utc).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def write_jsonl(path, records):
    """Write a list of dict records as one JSON-per-line to `path`.
    `records` may include `system/away_summary`, `user`, `assistant`,
    etc. — whatever the test needs to simulate."""
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")


def real_activity_record(unix_ts, role="assistant"):
    """Build a minimal user/assistant JSONL record at the given ts."""
    return {"type": role, "timestamp": _iso_ts(unix_ts), "message": {"content": "x"}}


def system_record(unix_ts, subtype="away_summary"):
    """Build a minimal system metadata record (e.g. recap)."""
    return {"type": "system", "subtype": subtype, "timestamp": _iso_ts(unix_ts)}


def make_ps_lines(*entries):
    """Build ps output lines. Each entry: (pid, ppid, pgid, comm)."""
    lines = ["  PID  PPID  PGID COMM"]
    for pid, ppid, pgid, comm in entries:
        lines.append(f"  {pid}   {ppid}   {pgid} {comm}")
    return lines


# ─── find_claude_pid ───

class TestParseEtime:
    """Unit tests for the ps `etime` parser that feeds claude_pid_age
    into the detection context. Malformed input must return -1 so
    detection rules keyed on `claude_pid_age_lt` cleanly skip rather
    than false-match."""

    def test_seconds_only(self):
        assert ccm_core._parse_etime("45") == 45

    def test_minutes_seconds(self):
        assert ccm_core._parse_etime("01:30") == 90
        assert ccm_core._parse_etime("2:15") == 135

    def test_hours_minutes_seconds(self):
        assert ccm_core._parse_etime("01:02:03") == 3723

    def test_days_prefix(self):
        # "1-02:03:04" → 1 day + 2h + 3m + 4s
        assert ccm_core._parse_etime("1-02:03:04") == 86400 + 2*3600 + 3*60 + 4

    def test_empty(self):
        assert ccm_core._parse_etime("") == -1

    def test_malformed(self):
        assert ccm_core._parse_etime("not-a-time") == -1
        assert ccm_core._parse_etime("abc:def") == -1



class TestFindProcessAge:
    """`find_process_age` reads the etime column from `ps_snapshot`
    output. Pin the expected column position: etime is `parts[4]` in
    the `pid ppid pgid comm etime` format."""

    def test_returns_age_for_matching_pid(self):
        ps_lines = [
            "  PID  PPID  PGID COMM              ELAPSED",
            "  100     1     1 claude             01:30",
            "  200   100   100 node               00:45",
        ]
        assert ccm_core.find_process_age(100, ps_lines) == 90
        assert ccm_core.find_process_age(200, ps_lines) == 45

    def test_returns_minus_one_for_missing_pid(self):
        ps_lines = ["  100     1     1 claude             01:30"]
        assert ccm_core.find_process_age(999, ps_lines) == -1

    def test_returns_minus_one_when_etime_missing(self):
        # Old ps_snapshot format (pre-etime); parts[4] doesn't exist.
        ps_lines = ["  100     1     1 claude"]
        assert ccm_core.find_process_age(100, ps_lines) == -1

    def test_returns_minus_one_when_etime_unparseable(self):
        ps_lines = ["  100     1     1 claude   garbage"]
        assert ccm_core.find_process_age(100, ps_lines) == -1



class TestHooksConfigured:
    def test_unknown_when_no_settings(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-home"))
        assert ccm_core.hooks_configured() is None


# ─── tmux_batch ───


class TestTmuxBatch:
    @patch("subprocess.run")
    def test_single_command(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0)
        ccm_core.tmux_batch(("set-option", "-wt", "0:1", "@key", "val"))
        args = mock_run.call_args[0][0]
        assert args == ["tmux", "set-option", "-wt", "0:1", "@key", "val"]

    @patch("subprocess.run")
    def test_multiple_commands(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0)
        ccm_core.tmux_batch(
            ("set-option", "-wt", "0:1", "@key1", "val1"),
            ("set-option", "-wt", "0:1", "@key2", "val2"),
        )
        args = mock_run.call_args[0][0]
        assert ";" in args
        assert args.count(";") == 1

    @patch("subprocess.run")
    def test_empty_batch_no_call(self, mock_run):
        ccm_core.tmux_batch()
        mock_run.assert_not_called()



class TestNonUtf8Output:
    """`ps` and `capture-pane` can emit byte sequences that are not
    valid UTF-8: macOS truncates the `comm` column at a fixed byte
    width, slicing multi-byte characters mid-codepoint, and
    capture-pane returns whatever bytes the pane currently shows.
    Both `ps_snapshot` and `tmux_cmd` must survive — a UnicodeDecodeError
    here would propagate up and silently kill the entire detection
    cycle, leaving every project's `@ccm_prev_state` frozen."""

    @patch("subprocess.run")
    def test_ps_snapshot_survives_truncated_multibyte(self, mock_run):
        # `⌘` is U+2318 → bytes \xe2\x8c\x98. macOS ps truncated the
        # comm column mid-codepoint, leaving an orphan \xe2\x8c.
        bad_bytes = b"100 1 100 01:17:15 /Applications/\xe2\x8c\n"
        mock_run.return_value = MagicMock(returncode=0, stdout=bad_bytes)
        out = ccm_core.ps_snapshot()
        # Should not raise; the name is only matched, never displayed.
        assert out.startswith("100 1 100 ")

    @patch("subprocess.run")
    def test_ps_snapshot_keeps_the_process_name(self, mock_run, tmp_path):
        """`comm` is asked last, where macOS does not cut it, and only
        the name is kept: a Claude started by its full path reads
        `claude`, a login shell its shell, a name with spaces stays one
        column, and a process with no name stays in the tree."""
        claude = tmp_path / "bin" / "claude"
        app = tmp_path / "Some App.app" / "Some App"
        mock_run.return_value = MagicMock(returncode=0, stdout=(
            "  PID  PPID  PGID ELAPSED COMM\n"
            f"  101   100   101   05:00 {claude}\n"
            "  100     1   100   06:00 -/bin/zsh\n"
            f"  102     1   102   07:00 {app}\n"
            "  103   101   103   01:00 \n").encode())
        lines = ccm_core.ps_snapshot().splitlines()
        assert mock_run.call_args[0][0] == ["ps", "-eo", "pid,ppid,pgid,etime,comm"]
        assert lines[1:] == ["101 100 101 claude 05:00",
                             "100 1 100 zsh 06:00",
                             "102 1 102 Some_App 07:00",
                             "103 101 103 ? 01:00"]
        assert ccm_pane_state.find_claude_pid("100", lines) == "101"
        assert ccm_core.find_process_age("101", lines) == 300
        assert ccm_pane_state.has_children("101", lines, own_pgid="0")

    @patch("subprocess.run")
    def test_tmux_cmd_survives_invalid_utf8(self, mock_run):
        bad_bytes = b"line1\n\xe2\x8c truncated\nline3"
        mock_run.return_value = MagicMock(returncode=0, stdout=bad_bytes)
        out = ccm_core.tmux_cmd("capture-pane", "-p")
        assert "line1" in out
        assert "line3" in out



class TestLogCaughtException:
    """`log_caught_exception` records silent-catch sites so the next
    detection-cycle regression is debuggable without enabling
    CCM_DEBUG_TRACE in advance."""

    def test_writes_one_record_inside_except(self, tmp_path):
        log_path = tmp_path / "errors.log"
        with patch.object(ccm_core, "CCM_ERRORS_LOG", str(log_path)):
            try:
                raise ValueError("synthetic boom")
            except ValueError:
                ccm_core.log_caught_exception("test_scope")
        text = log_path.read_text()
        assert text.count("\n") == 1
        record = json.loads(text)
        assert record["scope"] == "test_scope"
        assert record["type"] == "ValueError"
        assert record["msg"] == "synthetic boom"
        assert "traceback" in record

    def test_outside_except_block_writes_nothing(self, tmp_path):
        log_path = tmp_path / "errors.log"
        with patch.object(ccm_core, "CCM_ERRORS_LOG", str(log_path)):
            ccm_core.log_caught_exception("never_called")
        assert not log_path.exists()

    def test_size_cap_rotates_to_dot_one(self, tmp_path):
        log_path = tmp_path / "errors.log"
        prev_path = tmp_path / "errors.log.1"
        # Pre-fill the log past the cap to simulate a long-running
        # process that has already accumulated errors.
        log_path.write_text("x" * (ccm_core.ERRORS_LOG_MAX_BYTES + 1))
        with patch.object(ccm_core, "CCM_ERRORS_LOG", str(log_path)), \
                patch.object(ccm_core, "CCM_ERRORS_LOG_PREV", str(prev_path)):
            try:
                raise RuntimeError("after-cap")
            except RuntimeError:
                ccm_core.log_caught_exception("rotated")
        # Old log moved aside, fresh log holds exactly the new record.
        assert prev_path.exists()
        new_text = log_path.read_text()
        assert new_text.count("\n") == 1
        record = json.loads(new_text)
        assert record["scope"] == "rotated"

    def test_subsequent_writes_after_rotation_go_to_active(self, tmp_path):
        log_path = tmp_path / "errors.log"
        prev_path = tmp_path / "errors.log.1"
        log_path.write_text("x" * (ccm_core.ERRORS_LOG_MAX_BYTES + 1))
        with patch.object(ccm_core, "CCM_ERRORS_LOG", str(log_path)), \
                patch.object(ccm_core, "CCM_ERRORS_LOG_PREV", str(prev_path)):
            for i in range(3):
                try:
                    raise RuntimeError(f"e{i}")
                except RuntimeError:
                    ccm_core.log_caught_exception(f"call_{i}")
        # Active log accumulates after the rotation; .1 still has the
        # pre-rotation epoch (unchanged).
        assert log_path.read_text().count("\n") == 3
        assert prev_path.stat().st_size == ccm_core.ERRORS_LOG_MAX_BYTES + 1



class TestBuildProjectListIsolation:
    """A bug in detection for one project must not freeze every
    other project's state. The per-project barrier carries forward
    `@ccm_prev_state` on detect-call failure (worst case: that
    project is stale for a tick) instead of letting the loop die
    and freezing all projects."""

    @patch.object(ccm_rules, "evaluate_fast")
    @patch.object(ccm_core, "tmux_cmd")
    def test_one_failing_project_does_not_break_others(
        self, mock_tmux, mock_evaluate
    ):
        # Two projects: first raises, second resolves to IDLE.
        mock_tmux.return_value = (
            "0:1\tproj-a\t/p/a\tBUSY\t0\t1234567890" + "\t" * 9 + "@1\n"
            "0:2\tproj-b\t/p/b\tIDLE\t0\t1234567890" + "\t" * 9 + "@2"
        )

        def evaluate_side_effect(prev_state, proj_dir, now=None, **kwargs):
            if proj_dir == "/p/a":
                raise RuntimeError("synthetic detection failure")
            return "IDLE"

        mock_evaluate.side_effect = evaluate_side_effect

        with patch.object(ccm_core, "log_caught_exception") as mock_log:
            projects = ccm_core.build_project_list(fast=True)

        assert len(projects) == 2
        names = {p.name: p.state for p in projects}
        # proj-a carries forward prev_state=BUSY (stale, but not lost)
        assert names["proj-a"] == "BUSY"
        # proj-b unaffected by proj-a's failure
        assert names["proj-b"] == "IDLE"
        # The silent failure was logged for diagnosis
        scopes = [c.args[0] for c in mock_log.call_args_list]
        assert any("proj-a" in s for s in scopes)
        assert not any("proj-b" in s for s in scopes)



class TestBuildProjectListFastWithPanes:
    """`panes` gives the fast path's rows what one pane listing and
    the event files hold, and nothing detection would have to run for."""

    WINDOWS = (
        "0:1\tproj-a\t/p/a\tIDLE\t0\t1234567890" + "\t" * 9 + "@1\n"
        "0:2\tproj-b\t/p/b\tSHELL\t0\t1234567890" + "\t" * 9 + "@2"
    )
    PANES = (
        "@1\t100\t%1\tclaude\t1\t40\t\t"
        '{"role":"primary","agent":"claude","ignore":false}' "\t\n"
        "@1\t101\t%2\tcodex\t0\t40\t\t\t\n"
        "@2\t102\t%3\tzsh\t1\t40\t\t\t"
    )

    def _build(self, monkeypatch, **kwargs):
        calls = []

        def tmux(*args, **kw):
            calls.append(args[0])
            return self.PANES if args[0] == "list-panes" else self.WINDOWS

        monkeypatch.setattr(ccm_core, "tmux_cmd", tmux)
        monkeypatch.setattr(
            ccm_rules, "evaluate_fast",
            lambda prev_state, proj_dir, now=None, **kw: prev_state)
        monkeypatch.setattr(
            ccm_signals, "read_latest_permission_mode",
            lambda proj_dir, session_id=None: "auto")
        monkeypatch.setattr(
            ccm_core, "ps_snapshot",
            lambda: pytest.fail("the fast path must not read ps"))
        self.detection_panes = []
        resolve = ccm_core._resolve_window_state

        def resolve_state(row, fast, panes_cache, *rest):
            self.detection_panes.append(list(panes_cache))
            return resolve(row, fast, panes_cache, *rest)

        monkeypatch.setattr(ccm_core, "_resolve_window_state", resolve_state)
        with patch("ccm_roles.reconcile") as reconcile:
            projects = ccm_core.build_project_list(fast=True, **kwargs)
        return {p.name: p for p in projects}, calls, reconcile

    def test_rows_carry_pane_count_agents_and_mode(self, monkeypatch):
        rows, calls, _ = self._build(monkeypatch, panes=True)
        assert rows["proj-a"].pane_count == 2
        assert rows["proj-a"].external_agents == ("codex",)
        assert rows["proj-a"].permission_mode == "auto"
        assert rows["proj-b"].pane_count == 1
        assert rows["proj-b"].external_agents == ()
        assert calls.count("list-panes") == 1

    def test_mode_is_shown_for_live_sessions_only(self, monkeypatch):
        rows, _, _ = self._build(monkeypatch, panes=True)
        assert rows["proj-b"].permission_mode == ""

    def test_the_pane_listing_does_not_reach_detection(self, monkeypatch):
        """Detection and the role records need ps beside the listing;
        without it they would take every pane for a shell."""
        _, _, reconcile = self._build(monkeypatch, panes=True)
        reconcile.assert_not_called()
        assert self.detection_panes == [[], []]

    def test_a_mock_state_shows_no_pane_details(self, monkeypatch):
        """Every build of a mock state is a fast one, so the first
        paint must not show what the next would take away."""
        monkeypatch.setattr(ccm_core, "_force_mock_state", lambda: True)
        rows, calls, _ = self._build(monkeypatch, panes=True)
        assert "list-panes" not in calls
        assert rows["proj-a"].pane_count == 1
        assert rows["proj-a"].external_agents == ()
        assert rows["proj-a"].permission_mode == ""

    def test_without_panes_the_fast_path_lists_no_panes(self, monkeypatch):
        rows, calls, _ = self._build(monkeypatch)
        assert "list-panes" not in calls
        assert rows["proj-a"].pane_count == 1
        assert rows["proj-a"].external_agents == ()
        assert rows["proj-a"].permission_mode == ""


class TestBuildProjectListSubprocessCount:
    """Regression guard against the N+1 tmux subprocess class of
    perf bug. `build_project_list` should issue a bounded number of
    tmux subprocess calls regardless of how many projects exist —
    the per-project session_id resolution must come from the bulk
    `list-windows` query, not a per-project lookup."""

    def _windows_raw(self, n):
        """Build a `list-windows` output for `n` projects, each with
        an `@ccm_session_id` field populated. The 8-column format
        matches the production query."""
        rows = []
        for i in range(n):
            rows.append(
                f"0:{i+1}\tproj-{i}\t/p/{i}\tIDLE\t0\t1234567890\t\t"
                f"sid-{i}-uuid-uuid-uuid-uuid-uuid"
            )
        return "\n".join(rows)

    def test_fast_path_subprocess_count_bounded(self, monkeypatch):
        """Fast path: list-windows for project metadata only. No
        per-project tmux lookup once cached_session_id is threaded
        through. Allowed: bounded constants for environment / mock
        checks and the one bulk list-windows."""
        n_projects = 10
        windows_out = self._windows_raw(n_projects)
        calls = []
        def fake_tmux(*args, **kwargs):
            calls.append(args)
            if args and args[0] == "list-windows":
                return windows_out
            return ""
        monkeypatch.setattr(ccm_core, "tmux_cmd", fake_tmux)
        # evaluate_fast doesn't need to touch the real path; stub.
        monkeypatch.setattr(ccm_rules, "evaluate_fast",
                            lambda *a, **k: "IDLE")

        ccm_core.build_project_list(fast=True)

        # One list-windows call for every project, not one per
        # project via _session_id_from_tmux.
        list_windows_calls = [c for c in calls if c and c[0] == "list-windows"]
        assert len(list_windows_calls) == 1, (
            f"fast path issued {len(list_windows_calls)} list-windows "
            f"calls for {n_projects} projects — N+1 regression"
        )

    def test_slow_path_show_option_count_bounded(self, monkeypatch):
        """Slow path: should NOT call show-option @ccm_session_id
        per project. The cached value from the bulk list-windows is
        passed through `cached_session_id`, so the per-project
        show-option in `build_detection_context` is bypassed."""
        n_projects = 10
        windows_out = self._windows_raw(n_projects)
        calls = []
        def fake_tmux(*args, **kwargs):
            # The whole argv: the option name is the last argument,
            # so a per-project `show-option -w -t <target> -qv
            # @ccm_session_id` is visible only in the full record.
            calls.append(args)
            if args and args[0] == "list-windows":
                return windows_out
            return ""
        monkeypatch.setattr(ccm_core, "tmux_cmd", fake_tmux)
        # Stub the heavy detection so we only exercise the dispatch
        # plumbing (we're measuring tmux calls, not detection logic).
        monkeypatch.setattr(ccm_detection, "detect_window_state",
                            lambda *a, **k: "IDLE")
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")

        ccm_core.build_project_list(fast=False)

        # show-option @ccm_session_id should be called 0 times
        # (cached_session_id from list-windows is passed through).
        # Other show-options (e.g. CCM_MOCK_STATE) are allowed but
        # bounded; we count only @ccm_session_id specifically.
        sid_show_options = [
            c for c in calls
            if c and c[0] == "show-option" and "@ccm_session_id" in c
        ]
        assert len(sid_show_options) == 0, (
            f"slow path issued {len(sid_show_options)} show-option "
            f"@ccm_session_id calls for {n_projects} projects — "
            "cached_session_id wasn't threaded through"
        )

    def _isolate_runtime(self, monkeypatch, tmp_path):
        """Point every on-disk source the slow path reads (session
        registry, transcripts, hook signals / events, git and port
        caches, attention markers) at empty directories under
        `tmp_path`. Without this the fixture's fake pids can hit real
        records on the machine running the suite — a matching
        registry record adds a session-id write and the count
        changes with the host, not the code."""
        import ccm_jsonl
        for mod, name in (
            (ccm_jsonl, "CLAUDE_SESSIONS_DIR"), (ccm_jsonl, "CLAUDE_PROJECTS_DIR"),
            (ccm_core, "CCM_HOOK_DIR"), (ccm_core, "CCM_GIT_CACHE_DIR"),
            (ccm_core, "CCM_PORT_CACHE_DIR"), (ccm_core, "CCM_ATTENTION_DIR"),
        ):
            d = tmp_path / "runtime" / name.lower()
            d.mkdir(parents=True, exist_ok=True)
            monkeypatch.setattr(mod, name, str(d))
        ccm_jsonl._jsonl_path_cache.clear()

    def _run_real_detection(self, monkeypatch, tmp_path, n_projects):
        """Drive `build_project_list(fast=False)` through the real
        detection pipeline with only the external answers faked:
        `n_projects` single-pane windows, each pane's foreground is
        claude (a child of the pane's shell), the prompt is visible,
        no hooks, no transcripts (see `_isolate_runtime`), and the
        windows' cached columns (session id, work clock) are empty
        and stay so — a steady state, so no per-window option writes
        are provoked. Returns the recorded tmux argv list."""
        self._isolate_runtime(monkeypatch, tmp_path)
        windows_out = "\n".join(
            f"0:{i+1}\tproj-{i}\t/p/{i}\tIDLE\t0\t1234567890" + "\t" * 9 + f"@{i+1}"
            for i in range(n_projects))
        panes_out = "\n".join(
            f"@{i+1}\t{1000+i}\t%{i}\tclaude\t1\t40\t" for i in range(n_projects))
        ps_out = "\n".join(
            f"{1000+i} 1 {1000+i} zsh 00:10:00\n{2000+i} {1000+i} {2000+i} claude 00:05:00"
            for i in range(n_projects)) + "\n"
        calls = []
        def fake_tmux(*args, **kwargs):
            calls.append(args)
            if args and args[0] == "list-windows":
                return windows_out
            if args and args[0] == "list-panes":
                return panes_out
            if args and args[0] == "capture-pane":
                return "some text\n\u276f \n"
            return ""
        monkeypatch.setattr(ccm_core, "tmux_cmd", fake_tmux)
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: ps_out)
        ccm_core.build_project_list(fast=False)
        return calls

    def test_slow_path_real_detection_stays_linear_in_panes(self, monkeypatch, tmp_path):
        """The dispatch tests above stub detection; this one runs it.
        The bulk queries (`list-windows`, `list-panes -a`) are issued
        once regardless of N; what grows with N is the per-pane
        `capture-pane` reads (a bounded number per pane). Any other
        per-project tmux call — the N+1 class this guards against —
        shows up as growth beyond that."""
        one = self._run_real_detection(monkeypatch, tmp_path, 1)
        ten = self._run_real_detection(monkeypatch, tmp_path, 10)

        def count(calls, name):
            return sum(1 for c in calls if c and c[0] == name)
        for calls in (one, ten):
            assert count(calls, "list-windows") == 1
            assert count(calls, "list-panes") == 1
            assert not any(c and c[0] == "show-option" and "@ccm_session_id" in c
                           for c in calls)
        per_pane_captures = count(ten, "capture-pane") - count(one, "capture-pane")
        assert per_pane_captures <= 9 * 3, per_pane_captures  # ≤ 3 reads per extra pane
        others_one = [c for c in one if c and c[0] not in ("capture-pane",)]
        others_ten = [c for c in ten if c and c[0] not in ("capture-pane",)]
        # In a steady state nothing but the per-pane captures grows
        # with N. (A state transition costs a few option writes per
        # window; the fixture provokes none.)
        assert len(others_ten) == len(others_one), (
            f"non-capture tmux calls grew from {len(others_one)} to "
            f"{len(others_ten)} for 1 → 10 projects:\n"
            + "\n".join(str(c) for c in others_ten))

    def test_real_detection_fixture_ignores_the_host_registry(self, monkeypatch, tmp_path):
        """A record on the host for one of the fixture's fake pids
        must not reach the measurement: the helper reads only its
        own empty directories. (Simulated by pointing the registry
        at a directory holding such a record before the helper runs.)"""
        import json, time
        import ccm_jsonl
        host = tmp_path / "host-sessions"
        host.mkdir()
        (host / "2001.json").write_text(json.dumps({
            "pid": 2001, "sessionId": "live-test-session", "kind": "interactive",
            "cwd": "/p/1", "startedAt": int(time.time() * 1000) - 300_000}))
        monkeypatch.setattr(ccm_jsonl, "CLAUDE_SESSIONS_DIR", str(host))
        one = self._run_real_detection(monkeypatch, tmp_path, 1)
        ten = self._run_real_detection(monkeypatch, tmp_path, 10)
        non_capture = lambda calls: [c for c in calls if c and c[0] != "capture-pane"]
        assert len(non_capture(ten)) == len(non_capture(one))
        assert not any(c and c[0] == "set-option" and "@ccm_session_id" in c for c in ten)


# ─── validate_name ───


class TestValidateName:
    def test_basic(self):
        assert ccm_core.validate_name("my-project") == "my-project"

    def test_whitespace_to_hyphens(self):
        assert ccm_core.validate_name("my project  name") == "my-project-name"

    def test_strip_dangerous_chars(self):
        assert ccm_core.validate_name("test;rm -rf") == "testrm-rf"

    def test_strip_quotes(self):
        assert ccm_core.validate_name("it's a \"test\"") == "its-a-test"

    def test_strip_leading_trailing_hyphens(self):
        assert ccm_core.validate_name("--foo--") == "foo"

    def test_empty_returns_empty(self):
        assert ccm_core.validate_name("") == ""

    def test_all_dangerous_returns_empty(self):
        assert ccm_core.validate_name("$();&") == ""

    def test_tabs_and_newlines(self):
        assert ccm_core.validate_name("a\tb\nc") == "a-b-c"

    def test_digit_only_rejected(self):
        """A digit-only name collides with window-index addressing in
        `ccm send` / `ccm attach` ("123" parses as index 123), so it
        is rejected at creation."""
        assert ccm_core.validate_name("123") == ""
        assert ccm_core.validate_name("0") == ""

    def test_name_with_digits_allowed(self):
        """Only digit-ONLY names are ambiguous; names that merely
        contain digits stay valid."""
        assert ccm_core.validate_name("proj123") == "proj123"
        assert ccm_core.validate_name("v2") == "v2"


# ─── find_window / project_exists ───


class TestFindWindow:
    @patch("ccm_core.tmux_cmd")
    def test_found(self, mock_tmux):
        # The window's id, which keeps naming it if it is renumbered.
        mock_tmux.return_value = "my-proj\t@4\nother\t@5"
        assert ccm_core.find_window("main", "my-proj") == "@4"
        assert mock_tmux.call_args.args[-1] == "#{@ccm_project}\t#{window_id}"

    @patch("ccm_core.tmux_cmd")
    def test_not_found(self, mock_tmux):
        mock_tmux.return_value = "other\t@1"
        assert ccm_core.find_window("main", "missing") is None

    @patch("ccm_core.tmux_cmd")
    def test_empty_output(self, mock_tmux):
        mock_tmux.return_value = ""
        assert ccm_core.find_window("main", "any") is None



class TestWindowNamed:
    def _world(self, monkeypatch, listing, here="@1\n@4"):
        def query(*a):
            if a[:2] == ("list-windows", "-a"):
                return listing
            return here
        monkeypatch.setattr(ccm_core, "tmux_query", query)
        monkeypatch.setattr(ccm_core, "get_session", lambda: "main")

    def test_the_one_window_of_that_name(self, monkeypatch):
        self._world(monkeypatch, "@1\talpha\n@2\tbeta")
        assert ccm_core.window_named("alpha") == ("@1", None)

    def test_a_window_the_project_list_leaves_out_still_counts(self, monkeypatch):
        # @1 (this session) is mid-restore and absent from the project
        # list; @9 is another session's. Neither is chosen for the other.
        self._world(monkeypatch, "@1\tdemo\n@9\tdemo", here="@1\n@4")
        assert ccm_core.window_named("demo") == ("@1", None)
        self._world(monkeypatch, "@1\tdemo\n@9\tdemo", here="@4")
        window, why = ccm_core.window_named("demo")
        assert window is None and "More than one project" in why

    def test_a_linked_window_counts_once(self, monkeypatch):
        self._world(monkeypatch, "@1\talpha\n@1\talpha", here="@7")
        assert ccm_core.window_named("alpha") == ("@1", None)

    def test_not_found_and_unreadable(self, monkeypatch):
        self._world(monkeypatch, "@1\tbeta")
        assert ccm_core.window_named("alpha")[0] is None
        self._world(monkeypatch, None)
        assert ccm_core.window_named("alpha")[0] is None


class TestSessionWindowIds:
    def test_ids_of_the_session(self, monkeypatch):
        seen = []
        monkeypatch.setattr(ccm_core, "tmux_query", lambda *a: seen.append(a) or "@1\n@4\n")
        assert ccm_core.session_window_ids("main") == {"@1", "@4"}
        assert seen == [("list-windows", "-t", "main", "-F", "#{window_id}")]

    def test_unreadable(self, monkeypatch):
        monkeypatch.setattr(ccm_core, "tmux_query", lambda *a: None)
        assert ccm_core.session_window_ids("main") is None


class TestProjectExists:
    @patch("ccm_core.find_window", return_value="1")
    def test_exists(self, _):
        assert ccm_core.project_exists("main", "proj") is True

    @patch("ccm_core.find_window", return_value=None)
    def test_not_exists(self, _):
        assert ccm_core.project_exists("main", "proj") is False


# ─── list_windows_raw ───


class TestListWindowsRaw:
    @patch("ccm_core.tmux_cmd")
    def test_returns_tagged_only(self, mock_tmux):
        mock_tmux.return_value = ("1\twin1\tproj1\t/dir1\t@4\n2\twin2\t\t/dir2\t@5\n"
                                  "3\twin3\tproj3\t/dir3\t@6")
        result = ccm_core.list_windows_raw("main")
        assert len(result) == 2
        assert result[0] == ("1", "win1", "proj1", "/dir1", "@4")
        assert result[1] == ("3", "win3", "proj3", "/dir3", "@6")
        assert mock_tmux.call_args.args[-1].endswith("\t#{window_id}")

    @patch("ccm_core.tmux_cmd")
    def test_empty(self, mock_tmux):
        mock_tmux.return_value = ""
        assert ccm_core.list_windows_raw("main") == []


# ─── snapshot save/list (with mocked tmux) ───


class TestDieHeadline:
    """A caller that keeps only the tail of the output must still see the
    verdict: a long message ends with its first line again."""

    @staticmethod
    def _stderr_lines(capsys, msg):
        with pytest.raises(SystemExit):
            ccm_core.ccm_die(msg)
        err = capsys.readouterr().err
        return [l for l in re.sub(r"\x1b\[[0-9;]*m", "", err).split("\n") if l]

    def test_long_message_ends_with_its_headline(self, capsys):
        msg = "demo did not start; nothing was typed.\n  hint\n  Pane tail:\n    ❯ \n    status"
        lines = self._stderr_lines(capsys, msg)
        assert lines[0] == "Error: demo did not start; nothing was typed."
        assert lines[-1] == "Error: demo did not start; nothing was typed."
        assert len(lines) == 6

    def test_short_message_is_not_repeated(self, capsys):
        lines = self._stderr_lines(capsys, "boom\n  hint\n  more")
        assert lines == ["Error: boom", "  hint", "  more"]

    def test_raised_error_carries_the_message_unchanged(self):
        msg = "a\nb\nc\nd\ne"
        with ccm_core.raise_on_die():
            with pytest.raises(ccm_core.CCMError) as caught:
                ccm_core.ccm_die(msg)
        assert str(caught.value) == msg


class TestRaiseOnDie:
    def test_ccm_die_exits_by_default(self):
        with pytest.raises(SystemExit):
            ccm_core.ccm_die("boom")

    def test_ccm_die_raises_inside_context(self):
        with ccm_core.raise_on_die():
            with pytest.raises(ccm_core.CCMError, match="boom"):
                ccm_core.ccm_die("boom")

    def test_context_restores_previous_mode(self):
        with ccm_core.raise_on_die():
            pass
        # After exit, default behavior (exit) must be restored
        with pytest.raises(SystemExit):
            ccm_core.ccm_die("after")

    def test_nested_context(self):
        with ccm_core.raise_on_die():
            with ccm_core.raise_on_die():
                with pytest.raises(ccm_core.CCMError):
                    ccm_core.ccm_die("inner")
            # Outer context still active
            with pytest.raises(ccm_core.CCMError):
                ccm_core.ccm_die("outer")

    def test_other_thread_unaffected(self):
        """raise_on_die() is thread-local: other threads keep exit behavior."""
        import threading
        result = {}

        def worker():
            try:
                ccm_core.ccm_die("from worker")
            except SystemExit:
                result["exited"] = True
            except ccm_core.CCMError:
                result["raised"] = True

        with ccm_core.raise_on_die():
            t = threading.Thread(target=worker)
            t.start()
            t.join()
        assert result.get("exited") is True
        assert "raised" not in result


# ─── _handle_add (CLI dispatch wrapper for `ccm add`) ───
# These exercise the tty-gated prompt that brings the dashboard's
# "create-on-missing-dir" affordance to CLI users. The hard
# contract: non-tty (script / CI) gets no prompt and no surprise
# mkdir. The tty case prompts the user.

class TestHandleAdd:
    def _args(self, directory, name=""):
        import argparse
        return argparse.Namespace(cmd="add", dir=directory, name=name)

    def test_non_tty_missing_dir_passes_through_unchanged(
        self, tmp_path, monkeypatch
    ):
        """Non-interactive callers (snapshot load, CI scripts) MUST
        receive the original "Directory does not exist" die — adding
        a prompt would either hang waiting on stdin or silently
        mkdir a path the script didn't intend to create."""
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        captured = {}
        monkeypatch.setattr(
            "ccm_commands.cmd_add",
            lambda *a, **kw: captured.update(kwargs=kw),
        )
        ccm_core._handle_add(self._args(str(tmp_path / "nope")))
        assert captured["kwargs"].get("create_dir") is False

    def test_tty_missing_dir_parent_exists_prompt_yes_passes_create_dir(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("builtins.input", lambda _p: "y")
        captured = {}
        monkeypatch.setattr(
            "ccm_commands.cmd_add",
            lambda *a, **kw: captured.update(kwargs=kw),
        )
        ccm_core._handle_add(self._args(str(tmp_path / "fresh")))
        assert captured["kwargs"].get("create_dir") is True

    def test_tty_missing_dir_prompt_no_skips_call(self, tmp_path, monkeypatch):
        """User declines — must NOT call cmd_add (otherwise it would
        die with "directory does not exist" AFTER the user already
        said no, which is confusing double-feedback)."""
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("builtins.input", lambda _p: "n")
        hit = {"v": False}
        monkeypatch.setattr(
            "ccm_commands.cmd_add",
            lambda *a, **kw: hit.__setitem__("v", True),
        )
        ccm_core._handle_add(self._args(str(tmp_path / "skip")))
        assert hit["v"] is False

    def test_tty_missing_dir_prompt_empty_treated_as_no(
        self, tmp_path, monkeypatch
    ):
        """Bare Enter at the [y/N] prompt defaults to NO. Treating
        an empty answer as yes would auto-create on accidental
        keystrokes — the capital-N convention is established."""
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("builtins.input", lambda _p: "")
        hit = {"v": False}
        monkeypatch.setattr(
            "ccm_commands.cmd_add",
            lambda *a, **kw: hit.__setitem__("v", True),
        )
        ccm_core._handle_add(self._args(str(tmp_path / "default-no")))
        assert hit["v"] is False

    def test_tty_missing_parent_does_not_prompt(self, tmp_path, monkeypatch):
        """Parent-must-exist gate (one-level mkdir only). Deep missing
        parent paths are almost always typos, and prompting only to
        die after `y` would be a confusing double step. Skip the
        prompt and let cmd_add die with the right message."""
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        prompts = {"n": 0}

        def fake_input(_):
            prompts["n"] += 1
            return "y"
        monkeypatch.setattr("builtins.input", fake_input)
        captured = {}
        monkeypatch.setattr(
            "ccm_commands.cmd_add",
            lambda *a, **kw: captured.update(kwargs=kw),
        )
        ccm_core._handle_add(
            self._args(str(tmp_path / "gone" / "leaf"))
        )
        assert prompts["n"] == 0
        assert captured["kwargs"].get("create_dir") is False

    def test_existing_dir_skips_prompt(self, tmp_path, monkeypatch):
        """A path that already exists must NOT trigger the prompt —
        even on tty. Otherwise every `ccm add <existing>` would
        ask "Create '<existing>'?" which is nonsensical."""
        existing = tmp_path / "exists"
        existing.mkdir()
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        prompts = {"n": 0}
        monkeypatch.setattr(
            "builtins.input",
            lambda _p: (prompts.__setitem__("n", prompts["n"] + 1), "y")[1],
        )
        monkeypatch.setattr("ccm_commands.cmd_add", lambda *a, **kw: None)
        ccm_core._handle_add(self._args(str(existing)))
        assert prompts["n"] == 0

    def test_eof_during_prompt_aborts(self, tmp_path, monkeypatch):
        """Ctrl-D / EOF at the prompt quietly aborts; never crashes
        with an unhandled EOFError."""
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)

        def fake_input(_):
            raise EOFError
        monkeypatch.setattr("builtins.input", fake_input)
        hit = {"v": False}
        monkeypatch.setattr(
            "ccm_commands.cmd_add",
            lambda *a, **kw: hit.__setitem__("v", True),
        )
        ccm_core._handle_add(self._args(str(tmp_path / "abort")))
        assert hit["v"] is False




class TestSaveTmuxConfSetting:
    """`save_tmux_conf_setting` replaces a setting in the user's own
    `~/.tmux.conf`, so a mistake here edits a file ccm does not own."""

    def _conf(self, tmp_path, monkeypatch, body):
        monkeypatch.setenv("HOME", str(tmp_path))
        conf = tmp_path / ".tmux.conf"
        conf.write_text(body, encoding="utf-8")
        return conf

    def test_replaces_the_same_key(self, tmp_path, monkeypatch):
        conf = self._conf(tmp_path, monkeypatch,
                          "set -g @ccm-status-line 1\n")
        ccm_core.save_tmux_conf_setting("set -g @ccm-status-line 2")
        text = conf.read_text(encoding="utf-8")
        assert "set -g @ccm-status-line 2" in text
        assert "set -g @ccm-status-line 1" not in text

    def test_keeps_settings_whose_name_extends_this_one(
            self, tmp_path, monkeypatch):
        """One option name can be a prefix of another. A substring test
        deletes the longer setting while saving the shorter one — from
        the user's config, silently, so it just stops working after an
        unrelated change."""
        conf = self._conf(
            tmp_path, monkeypatch,
            "set -g @ccm-status-line 1\n"
            "set -g @ccm-status-line-hide-shell on\n"
            "set -g @ccm-status-line-position left\n")
        ccm_core.save_tmux_conf_setting("set -g @ccm-status-line 2")
        text = conf.read_text(encoding="utf-8")
        assert "@ccm-status-line-hide-shell on" in text
        assert "@ccm-status-line-position left" in text

    def test_saving_the_longer_name_leaves_the_shorter_one(
            self, tmp_path, monkeypatch):
        conf = self._conf(
            tmp_path, monkeypatch,
            "set -g @ccm-status-line 1\n"
            "set -g @ccm-status-line-hide-shell off\n")
        ccm_core.save_tmux_conf_setting(
            "set -g @ccm-status-line-hide-shell on")
        text = conf.read_text(encoding="utf-8")
        assert "set -g @ccm-status-line 1" in text
        assert "@ccm-status-line-hide-shell on" in text
        assert "@ccm-status-line-hide-shell off" not in text

    def test_leaves_unrelated_settings_alone(self, tmp_path, monkeypatch):
        conf = self._conf(tmp_path, monkeypatch,
                          "set -g @ccm-notify permit\n"
                          "set -g status-interval 1\n")
        ccm_core.save_tmux_conf_setting("set -g @ccm-status-line 2")
        text = conf.read_text(encoding="utf-8")
        assert "@ccm-notify permit" in text
        assert "status-interval 1" in text

class TestHookTimeoutWarning:
    """The hook `timeout` field is in seconds — Claude Code multiplies
    it by 1000 — and earlier ccm versions wrote milliseconds into it.
    An install still carrying that value is named, with a remedy that
    actually rewrites it."""

    def _settings(self, tmp_path, monkeypatch, settings):
        import json
        path = tmp_path / "settings.json"
        path.write_text(json.dumps(settings))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        return ccm_core.hook_timeout_warning()

    @staticmethod
    def _ccm_hook(timeout, script=None):
        import os
        script = script or ccm_core.HOOK_SCRIPTS[0]
        return {"type": "command",
                "command": os.path.join(ccm_core.CCM_ROOT, "hooks", script),
                "timeout": timeout}

    def _hooks(self, *hook_dicts):
        return {"hooks": {"Stop": [{"hooks": list(hook_dicts)}]}}

    def test_the_millisecond_value_is_named_with_a_remedy_that_works(self, tmp_path, monkeypatch):
        """The remedy is `ccm setup-hooks`, which on an existing install
        sets ccm's own timeouts and nothing else. A remove-then-setup
        would also work, but is more than the fix needs."""
        msg = self._settings(tmp_path, monkeypatch, self._hooks(self._ccm_hook(5000)))
        assert "5000s" in msg
        assert "`ccm setup-hooks`" in msg
        assert "remove-hooks" not in msg

    def test_the_second_value_is_quiet(self, tmp_path, monkeypatch):
        assert self._settings(tmp_path, monkeypatch, self._hooks(self._ccm_hook(5))) == ""

    @pytest.mark.parametrize("timeout,warns", [(120, False), (121, True)])
    def test_the_threshold_boundary(self, tmp_path, monkeypatch, timeout, warns):
        msg = self._settings(tmp_path, monkeypatch, self._hooks(self._ccm_hook(timeout)))
        assert bool(msg) is warns
        assert ccm_core.HOOK_TIMEOUT_WARN_ABOVE == 120

    def test_the_largest_timeout_decides_regardless_of_order(self, tmp_path, monkeypatch):
        """A large value followed by a small one must still warn: the scan
        keeps the maximum, not the last value seen."""
        msg = self._settings(tmp_path, monkeypatch,
                             self._hooks(self._ccm_hook(5000), self._ccm_hook(5)))
        assert "5000s" in msg

    def test_another_tool_s_hook_is_not_ccm_s_business(self, tmp_path, monkeypatch):
        """Only ccm's own entries are judged — a peer tool may have its
        own reason for a long timeout, and `ccm setup-hooks` would not
        rewrite it."""
        peer = {"type": "command", "command": "/x/bin/peer hook", "timeout": 570000}
        assert self._settings(tmp_path, monkeypatch, self._hooks(peer)) == ""

    def test_a_peer_script_sharing_ccm_s_basename_is_not_ccm(self, tmp_path, monkeypatch):
        """The script names are generic; the directory decides."""
        script = ccm_core.HOOK_SCRIPTS[0]
        peer = {"type": "command", "command": f"/peer/hooks/{script}", "timeout": 600}
        assert self._settings(tmp_path, monkeypatch, self._hooks(peer)) == ""

    @pytest.mark.parametrize("settings", [
        [],                                              # root is a list
        {"hooks": []},                                   # hooks is a list
        {"hooks": {"Stop": 5}},                          # entries not iterable
        {"hooks": {"Stop": None}},                       # entries not iterable
        {"hooks": {"Stop": [None]}},                     # an entry that is not a dict
        {"hooks": {"Stop": [{"hooks": {"a": 1}}]}},      # inner hooks a dict
        {"hooks": {"Stop": [{"hooks": 5}]}},             # inner hooks not iterable
        {"hooks": {"Stop": [{"hooks": True}]}},          # inner hooks a boolean
        {"hooks": {"Stop": [{"hooks": [5]}]}},           # a hook that is not a dict
    ], ids=["root-list", "hooks-list", "entries-int", "entries-none", "entry-none",
            "inner-dict", "inner-int", "inner-bool", "hook-not-dict"])
    def test_malformed_settings_stay_quiet(self, tmp_path, monkeypatch, settings):
        """Each shape reaches a different guard, and each is its own case,
        so the first shape to trip a missing guard cannot hide the rest."""
        assert self._settings(tmp_path, monkeypatch, settings) == ""

    def test_a_non_numeric_timeout_is_quiet(self, tmp_path, monkeypatch):
        assert self._settings(tmp_path, monkeypatch, self._hooks(self._ccm_hook("5000"))) == ""

    def test_missing_settings_file_stays_quiet(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-home"))
        assert ccm_core.hook_timeout_warning() == ""


class TestHookLookalikeWarning:
    """Hooks named like ccm's outside this ccm's hooks directory are
    never edited; doctor names where they are so the user can decide."""

    def _warn(self, tmp_path, monkeypatch, settings):
        import json
        path = tmp_path / "settings.json"
        path.write_text(json.dumps(settings))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        return ccm_core.hook_lookalike_warning()

    @staticmethod
    def _stop(*commands):
        return {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": c} for c in commands]}]}}

    @staticmethod
    def _entry(*commands, matcher=None):
        entry = {"hooks": [{"type": "command", "command": c} for c in commands]}
        if matcher is not None:
            entry["matcher"] = matcher
        return entry

    def test_each_registration_is_counted_per_directory(self, tmp_path, monkeypatch):
        """What the count means is the work of removing them by hand: a
        command registered under two events, or twice in one matcher
        entry, is two entries to delete."""
        import os
        s0, s1 = ccm_core.HOOK_SCRIPTS[0], ccm_core.HOOK_SCRIPTS[1]
        old0, old1, peer = f"/old/ccm/hooks/{s0}", f"/old/ccm/hooks/{s1}", f"/peer/hooks/{s0}"
        own = os.path.join(ccm_core.CCM_ROOT, "hooks", s0)
        settings = {"hooks": {
            "Stop": [self._entry(old0, old0, matcher="m"), self._entry(own, "/peer/independent.sh")],
            "SubagentStop": [self._entry(old0), self._entry(old1, peer)],
            "SessionEnd": [{"hooks": [{"command": ["not", "a", "string"]}, {"type": "command"}]}],
        }}
        msg = self._warn(tmp_path, monkeypatch, settings)
        assert "/old/ccm/hooks (4 entries)" in msg
        assert "/peer/hooks (1 entry)" in msg
        assert "independent" not in msg and os.path.join(ccm_core.CCM_ROOT, "hooks") not in msg
        assert msg.index("/old/ccm/hooks") < msg.index("/peer/hooks")
        assert "by hand" not in msg and "only those you know" in msg

    def test_this_ccm_s_hooks_and_unrelated_hooks_are_quiet(self, tmp_path, monkeypatch):
        import os
        own = os.path.join(ccm_core.CCM_ROOT, "hooks", ccm_core.HOOK_SCRIPTS[0])
        assert self._warn(tmp_path, monkeypatch, self._stop(own, "/peer/independent.sh")) == ""

    def test_missing_settings_file_stays_quiet(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-home"))
        assert ccm_core.hook_lookalike_warning() == ""


class TestOwnHookEntryCount:

    def _count(self, tmp_path, monkeypatch, settings):
        path = tmp_path / "settings.json"
        path.write_text(json.dumps(settings))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        return ccm_core.own_hook_entry_count()

    def test_counts_registrations_of_this_ccm_s_hooks_only(self, tmp_path, monkeypatch):
        own = os.path.join(ccm_core.CCM_ROOT, "hooks", ccm_core.HOOK_SCRIPTS[0])
        other = f"/old/ccm/hooks/{ccm_core.HOOK_SCRIPTS[0]}"
        hook = lambda c: {"hooks": [{"type": "command", "command": c}]}
        settings = {"hooks": {"Stop": [hook(own), hook(other)], "SubagentStop": [hook(own)]}}
        assert self._count(tmp_path, monkeypatch, settings) == 2

    def test_only_another_ccm_s_hooks_count_zero(self, tmp_path, monkeypatch):
        other = f"/old/ccm/hooks/{ccm_core.HOOK_SCRIPTS[0]}"
        settings = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": other}]}]}}
        assert self._count(tmp_path, monkeypatch, settings) == 0

    def test_unreadable_settings_are_unknown_not_zero(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "no-home"))
        assert ccm_core.own_hook_entry_count() is None


# ─── Global options read once per pass ───

class TestPrefetchGlobalOptions:
    SEP = ccm_core._OPTION_SEP

    def _answer(self, monkeypatch, stdout, returncode=0):
        calls = []

        def run(args, **kwargs):
            calls.append(args)
            batched = args[1] == "show-option" and ";" in args
            out = stdout if batched else "LIVE"
            code = returncode if batched else 0
            return subprocess.CompletedProcess(args, code, out.encode(), b"")
        monkeypatch.setattr(ccm_core.subprocess, "run", run)
        monkeypatch.setattr(ccm_core, "_GLOBAL_OPTIONS", None)
        return calls

    def test_one_process_reads_them_all_and_unset_ones_are_empty(self, monkeypatch):
        calls = self._answer(monkeypatch, f"red\n{self.SEP}\n{self.SEP}\nline1\nline2\n")
        ccm_core.prefetch_global_options(["@a", "@unset", "@multi"])
        assert len(calls) == 1
        assert ccm_core._GLOBAL_OPTIONS == {"@a": "red", "@unset": "", "@multi": "line1\nline2"}
        assert ccm_core.tmux_cmd("show-option", "-gqv", "@a") == "red"
        assert ccm_core.tmux_cmd("show-option", "-gqv", "@unset") == ""
        assert len(calls) == 1                                  # served from memory
        assert ccm_core.tmux_cmd("show-option", "-gqv", "@other") == "LIVE"

    @pytest.mark.parametrize("stdout,code", [("a\n", 1), (f"a\n{SEP}\nb\n{SEP}\nc\n", 0)])
    def test_a_failure_or_a_count_mismatch_keeps_nothing(self, monkeypatch, stdout, code):
        self._answer(monkeypatch, stdout, returncode=code)
        ccm_core.prefetch_global_options(["@a", "@b"])
        assert ccm_core._GLOBAL_OPTIONS is None
        assert ccm_core.tmux_cmd("show-option", "-gqv", "@a") == "LIVE"

    def test_a_write_drops_the_option_so_it_is_read_live(self, monkeypatch):
        self._answer(monkeypatch, f"x\n{self.SEP}\ny\n{self.SEP}\nz\n")
        ccm_core.prefetch_global_options(["@a", "@b", "@c"])
        ccm_core.tmux_cmd("set-option", "-g", "@a", "new")
        ccm_core.tmux_batch(("set", "-g", "@b", "new"), ("set", "-wt", "s:1", "@c", "v"))
        assert ccm_core.tmux_cmd("show-option", "-gqv", "@a") == "LIVE"
        assert ccm_core.tmux_cmd("show-option", "-gqv", "@b") == "LIVE"
        # A window write (`-wt s:1`, whose target is not the option)
        # leaves the global value, so the prefetched one still answers.
        assert ccm_core.tmux_cmd("show-option", "-gqv", "@c") == "z"
        # A global write whose target comes first still names `@c`.
        ccm_core.tmux_cmd("set", "-t", "main", "-g", "@c", "new")
        assert ccm_core.tmux_cmd("show-option", "-gqv", "@c") == "LIVE"

    def test_window_and_pane_reads_are_never_served_from_the_global_cache(self, monkeypatch):
        self._answer(monkeypatch, "x\n")
        ccm_core.prefetch_global_options(["@a"])
        assert ccm_core.tmux_cmd("show-option", "-wqv", "@a") == "LIVE"
        assert ccm_core.tmux_cmd("show-option", "-gqv", "-t", "s:1", "@a") == "LIVE"


class TestSessionIdIsAPlainToken:
    @pytest.mark.parametrize("sid", ["../x", "a/b", "", None, ".", "..", "a b", "x\n",
                                     123, True, ["x"], {"id": "x"}])
    def test_anything_but_a_plain_token_names_no_file(self, sid, tmp_path, monkeypatch):
        import ccm_signals, ccm_jsonl
        monkeypatch.setattr(ccm_core, "CCM_HOOK_DIR", str(tmp_path))
        assert not ccm_core.is_safe_session_id(sid)
        if sid is not None:
            assert ccm_signals._hook_signal_path("/p", session_id=sid) is None
            assert ccm_signals._events_log_path("/p", session_id=sid) is None
            assert ccm_jsonl.jsonl_path_for_session("/p", sid) is None

    def test_a_uuid_is_used(self, tmp_path, monkeypatch):
        import ccm_signals
        monkeypatch.setattr(ccm_core, "CCM_HOOK_DIR", str(tmp_path))
        sid = "0123abcd-0000-0000-0000-000000000000"
        assert ccm_signals._hook_signal_path("/p", session_id=sid) == str(tmp_path / sid)


@pytest.mark.parametrize("bad", [123, True, ["x"], {"id": "x"}])
def test_a_malformed_registry_session_id_resolves_to_no_session(bad, monkeypatch):
    import ccm_commands, ccm_jsonl, ccm_pane_state
    monkeypatch.setattr(ccm_core, "tmux_cmd", lambda *a, **k: "4242")
    monkeypatch.setattr(ccm_pane_state, "find_claude_pid", lambda pid, ps: "4243")
    monkeypatch.setattr(ccm_jsonl, "read_session_info",
                        lambda pid, ps=None: {"sessionId": bad, "cwd": "/missing"})
    assert ccm_commands._pane_session_id("%1", []) is None
    assert ccm_jsonl.jsonl_path_for_session("/missing", bad) is None


@pytest.mark.parametrize("value,flag", [("1", True), ("yes", True), ("0", False), ("", False)])
def test_stored_bg_flag_reads_alike_everywhere(value, flag):
    assert ccm_core.bg_flag_set(value) is flag


class TestCanonicalDir:
    """`canonical_dir` gives one form for every spelling of a directory."""

    @staticmethod
    def _other_case(tmp_path):
        stored = tmp_path / "Fall"
        stored.mkdir()
        typed = tmp_path / "fall"
        if ccm_core._F_GETPATH is None or not typed.is_dir():
            pytest.skip("needs a case-insensitive volume and F_GETPATH")
        return stored, typed

    def test_other_letter_case_takes_the_stored_spelling(self, tmp_path):
        stored, typed = self._other_case(tmp_path)
        assert ccm_core.canonical_dir(str(typed)) == ccm_core.canonical_dir(str(stored))
        assert os.path.basename(ccm_core.canonical_dir(str(typed))) == "Fall"

    def test_missing_directory_is_resolved_as_before(self, tmp_path):
        missing = str(tmp_path / "gone" / "here")
        assert ccm_core.canonical_dir(missing) == os.path.realpath(missing)

    def test_a_file_is_resolved_as_before(self, tmp_path):
        f = tmp_path / "notes.txt"
        f.write_text("x")
        assert ccm_core.canonical_dir(str(f)) == os.path.realpath(str(f))

    def test_without_the_stored_spelling_realpath_stands(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ccm_core, "_F_GETPATH", None)
        typed = str(tmp_path / "fall")
        assert ccm_core.canonical_dir(typed) == os.path.realpath(typed)

    def test_a_failed_lookup_keeps_realpath_and_closes(self, tmp_path, monkeypatch):
        closed = []
        real_close = os.close
        monkeypatch.setattr(ccm_core, "_F_GETPATH", ccm_core._F_GETPATH or 50)
        def fail(*a):
            raise OSError("no path")
        monkeypatch.setattr(ccm_core.fcntl, "fcntl", fail)
        monkeypatch.setattr(ccm_core.os, "close", lambda fd: closed.append(fd) or real_close(fd))
        d = tmp_path / "Dir"
        d.mkdir()
        assert ccm_core.canonical_dir(str(d)) == os.path.realpath(str(d))
        assert len(closed) == 1
