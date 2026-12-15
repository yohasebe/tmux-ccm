"""Tests for dashboard.py — static/pure helpers that don't require curses."""

import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import dashboard  # noqa: E402 — verify module imports cleanly
import dashboard_actions  # noqa: E402
import dashboard_refresh  # noqa: E402
from dashboard import Dashboard


# ─── Module imports ───

class TestDashboardImports:
    """Smoke test: the dashboard must import all the canary helpers
    it surfaces in the footer. Catches typos in the import blocks."""

    def test_canary_helpers_imported(self):
        import dashboard_render
        assert hasattr(dashboard_render, "hooks_log_warning")
        assert hasattr(dashboard_render, "disable_all_hooks_warning")
        assert hasattr(dashboard_render, "managed_hooks_only_warning")
        assert hasattr(dashboard_render, "shell_cluster_warnings")
        assert hasattr(dashboard, "hooks_configured")


# ─── render() smoke tests ───
#
# These tests instantiate a Dashboard with all external side-effect
# helpers stubbed out, then call render() against a MagicMock stdscr.
# They are not pixel-level rendering tests — they just verify that
# render() executes to completion without raising on a few realistic
# project-list shapes. Catches the class of bug where a code edit
# references a local variable before it is bound (UnboundLocalError),
# which only running the function bodies can catch.

def _dashboard_modules():
    """dashboard and the modules its Dashboard is assembled from."""
    import glob, importlib, os
    lib = os.path.dirname(dashboard.__file__)
    names = ["dashboard"] + sorted(
        os.path.basename(p)[:-3]
        for p in glob.glob(os.path.join(lib, "dashboard_*.py")))
    return [importlib.import_module(n) for n in names]


def _patch_dashboard(monkeypatch, name, value):
    """Patch `name` in every dashboard module that binds it: a method
    moved to a mixin looks its names up in its own module."""
    modules = [m for m in _dashboard_modules() if hasattr(m, name)]
    assert modules, f"no dashboard module binds {name}"
    for module in modules:
        monkeypatch.setattr(module, name, value)


def _stub_dashboard_environment(monkeypatch):
    """Mute every external call dashboard.render() reaches into so
    Dashboard() can be constructed and render() can run in a pytest
    process without curses, without tmux, and without filesystem
    side effects."""
    monkeypatch.setattr(Dashboard, '_lifecycle_banner', lambda *a: '')
    import curses as _curses

    _patch_dashboard(monkeypatch, "tmux_cmd", lambda *a, **k: "")
    _patch_dashboard(monkeypatch, "hooks_configured", lambda: True)
    _patch_dashboard(monkeypatch, "hooks_log_warning", lambda: "")
    _patch_dashboard(monkeypatch, "disable_all_hooks_warning", lambda *a, **kw: "")
    _patch_dashboard(monkeypatch, "managed_hooks_only_warning", lambda *a, **kw: "")
    _patch_dashboard(monkeypatch, "shell_cluster_warnings", lambda p: [])
    _patch_dashboard(monkeypatch, "hook_silence_warnings", lambda p: [])
    monkeypatch.setattr("ccm_agentview.continue_blocker_warnings",
                        lambda p, bg_sessions=None: [])
    _patch_dashboard(monkeypatch, "errors_log_burst_warning", lambda: "")
    _patch_dashboard(monkeypatch, "get_session", lambda: "0")
    _patch_dashboard(monkeypatch, "touch_popup_session", lambda: None)
    _patch_dashboard(monkeypatch, "format_elapsed", lambda ts: "")
    _patch_dashboard(monkeypatch, "format_dir", lambda d, col, w: d)
    # signal_age_suffix (via ccm_render) reads the per-project hook
    # signal, which resolves @ccm_session_id through live tmux.
    import ccm_signals
    monkeypatch.setattr(ccm_signals, "read_hook_signal", lambda d, session_id=None: None)
    monkeypatch.setattr(_curses, "color_pair", lambda n: 0)


def _screen_text(stdscr):
    """The drawn text, one line per screen row. Pieces drawn separately
    on a row (a label and its colored value) join at their columns, so
    assertions read rows as a person sees them. It accumulates every
    call: erase() and overdrawn cells are not modelled, so text drawn in
    an earlier frame still appears. Use it for one frame's content."""
    from ccm_render import display_width
    rows = {}
    for call in stdscr.addstr.call_args_list:
        y, x, text = call.args[:3]
        rows.setdefault(y, []).append((x, str(text)))
    lines = []
    for y in sorted(rows):
        line, col = "", 0
        for x, text in sorted(rows[y], key=lambda item: item[0]):
            if x > col:
                line += " " * (x - col)
                col = x
            line += text
            col += display_width(text)
        lines.append(line)
    return "\n".join(lines)


def _make_mock_stdscr(width=200, height=40):
    from unittest.mock import MagicMock
    stdscr = MagicMock()
    stdscr.getmaxyx.return_value = (height, width)
    return stdscr


class TestRenderSmoke:
    def test_render_empty_project_list(self, monkeypatch):
        """The most basic render path: no projects at all."""
        _stub_dashboard_environment(monkeypatch)
        d = Dashboard(initial_mode="dashboard")
        d.projects = []
        d.render(_make_mock_stdscr())  # must not raise

    def test_render_current_forces_full_repaint(self, monkeypatch):
        """A render calls stdscr.redrawwin() before drawing, unless it
        follows a move in the dashboard list.

        tmux's popup overlay clipping (as of 3.7b) lets a pane
        streaming double-width CJK output behind the popup clobber
        cells INSIDE the popup. curses diffs against its own model
        of the physical screen, so without redrawwin() it believes
        the clobbered cells are still correct and never repaints
        them — the garbage sticks. redrawwin() marks the window
        corrupted so the following refresh re-emits every cell."""
        _stub_dashboard_environment(monkeypatch)
        for mode in ("dashboard", "tree", "menu"):
            for moved in (False, True):
                d = Dashboard(initial_mode=mode)
                d.projects = []
                d._last_full_paint = time.monotonic()  # just repaired
                stdscr = _make_mock_stdscr()
                d._render_current(stdscr, moved=moved)
                expected = not (moved and mode == "dashboard")
                assert stdscr.redrawwin.called is expected, (
                    f"mode={mode} moved={moved}")

    def test_moves_still_get_a_full_repaint_every_repair_interval(
            self, monkeypatch):
        _stub_dashboard_environment(monkeypatch)
        clock = {"t": 1000.0}
        monkeypatch.setattr(dashboard.time, "monotonic", lambda: clock["t"])
        d = Dashboard(initial_mode="dashboard")
        d.projects = []
        full = []
        for step in range(12):  # a held key: a move every 0.25 s
            stdscr = _make_mock_stdscr()
            d._render_current(stdscr, moved=step > 0)
            full.append(stdscr.redrawwin.called)
            clock["t"] += 0.25
        assert full == [True] + [False] * 7 + [True] + [False] * 3

    def test_render_with_projects(self, monkeypatch):
        """Renders a list with several state variations to walk
        more of the row-rendering code path."""
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        d = Dashboard(initial_mode="dashboard")
        d.projects = [
            ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "IDLE"),
            ccm_core.Project("0:2", "2", "beta",  "/tmp/b", "BUSY"),
            ccm_core.Project("0:3", "3", "gamma", "/tmp/c", "IDLE"),
            ccm_core.Project("0:4", "4", "delta", "/tmp/d", "PERMIT"),
            ccm_core.Project("0:5", "5", "epsilon", "/tmp/e", "SHELL"),
        ]
        d.render(_make_mock_stdscr())

    def test_render_suppresses_completed_marker_for_non_idle(self, monkeypatch):
        """`* elapsed` is the "recently completed" marker — it must
        render only for IDLE projects. A project whose
        `@ccm_completed_at` was set on a BUSY/PERMIT → IDLE
        transition and then bounced back to BUSY (new prompt within
        COMPLETED_AT_TIMEOUT) would otherwise render a misleading
        `◉ BUSY * 5s`. We inject a counting stub for `format_elapsed`
        so the call count proves whether the renderer attempted to
        format the marker for non-IDLE projects.
        """
        _stub_dashboard_environment(monkeypatch)

        calls = {"format_elapsed": []}
        monkeypatch.setattr(
            "dashboard_render.format_elapsed",
            lambda ts: (calls["format_elapsed"].append(ts), "5s")[1],
        )

        import ccm_core
        recent = int(__import__("time").time()) - 5  # 5 seconds ago

        d = Dashboard(initial_mode="dashboard")
        # IDLE with completed_at — should call format_elapsed
        # BUSY with completed_at — must NOT call format_elapsed
        # PERMIT with completed_at — must NOT call format_elapsed
        d.projects = [
            ccm_core.Project("0:1", "1", "idle-recent", "/tmp/a",
                             "IDLE", completed_at=recent, completed_raw=recent),
            ccm_core.Project("0:2", "2", "busy-stale-marker", "/tmp/b",
                             "BUSY", completed_at=recent, completed_raw=recent),
            ccm_core.Project("0:3", "3", "permit-stale-marker", "/tmp/c",
                             "PERMIT", completed_at=recent, completed_raw=recent),
        ]
        d.render(_make_mock_stdscr())

        # Only the IDLE project should have triggered format_elapsed
        assert len(calls["format_elapsed"]) == 1, (
            f"format_elapsed should be called exactly once (for the "
            f"IDLE project); got {len(calls['format_elapsed'])} calls"
        )

    def test_completed_marker_counts_from_the_completion(self, monkeypatch):
        """The marker says a turn finished: it counts from the recorded
        completion, not from the later of completion and window
        activity that orders the list. An idle window with recent
        output but no recent completion shows no marker; one whose
        completion is recent shows it, timed from that completion."""
        _stub_dashboard_environment(monkeypatch)
        calls = []
        monkeypatch.setattr(
            "dashboard_render.format_elapsed",
            lambda ts: (calls.append(ts), "5s")[1],
        )
        import ccm_core
        now = int(__import__("time").time())
        d = Dashboard(initial_mode="dashboard")
        d.projects = [
            # activity 5 s ago, completion long ago
            ccm_core.Project("0:1", "1", "active-not-done", "a", "IDLE",
                             completed_at=now - 5, completed_raw=now - 3600),
            # activity 5 s ago, no completion recorded (opened, not finished)
            ccm_core.Project("0:2", "2", "opened", "b", "IDLE",
                             completed_at=now - 5, completed_raw=None),
            # completion 8 s ago, activity since
            ccm_core.Project("0:3", "3", "done", "c", "IDLE",
                             completed_at=now - 2, completed_raw=now - 8),
        ]
        d.render(_make_mock_stdscr())
        assert calls == [now - 8]

    def test_elapsed_marker_does_not_perturb_path_column(self, monkeypatch):
        """Whether or not a project has the `* elapsed` marker, every
        path must render at the same X column. With elapsed in a
        right-anchored slot, the path column
        stays put across refresh ticks.

        We render the SAME project list twice — once with no recent
        completion (no elapsed) and once with `completed_at = now -
        10s` (elapsed shown) — and assert that the X position of
        `format_dir` calls is identical in both renders."""
        _stub_dashboard_environment(monkeypatch)

        # Track every (x, dir_str) pair format_dir produces. Using
        # the call's `prefix_len` argument (= the x ccm renders the
        # path at) is the cleanest signal — that's exactly the
        # "where does the path start" question this test is about.
        calls_no_elapsed = []
        calls_with_elapsed = []
        active_log = calls_no_elapsed

        def recording_format_dir(directory, prefix_len, cols):
            active_log.append((prefix_len, directory))
            return directory  # identity is fine for the assertion
        monkeypatch.setattr("dashboard_render.format_dir", recording_format_dir)

        # format_elapsed must return a non-empty 3-char string for
        # the "with elapsed" render so the right-anchored slot is
        # actually exercised.
        monkeypatch.setattr("dashboard_render.format_elapsed", lambda ts: "10s" if ts else "")

        import ccm_core
        now = __import__("time").time()
        projects_no_elapsed = [
            ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "IDLE"),
            ccm_core.Project("0:2", "2", "beta",  "/tmp/b", "IDLE"),
        ]
        projects_with_elapsed = [
            ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "IDLE",
                             completed_at=int(now) - 10,
                             completed_raw=int(now) - 10),
            ccm_core.Project("0:2", "2", "beta",  "/tmp/b", "IDLE"),
        ]

        d = Dashboard(initial_mode="dashboard")

        d.projects = projects_no_elapsed
        d.render(_make_mock_stdscr())

        active_log = calls_with_elapsed
        d.projects = projects_with_elapsed
        d.render(_make_mock_stdscr())

        # Compare the X positions of the path column across renders
        x_no_elapsed = [x for x, _ in calls_no_elapsed]
        x_with_elapsed = [x for x, _ in calls_with_elapsed]
        assert x_no_elapsed == x_with_elapsed, (
            f"path column X drifted when elapsed appeared: "
            f"no_elapsed={x_no_elapsed}, with_elapsed={x_with_elapsed}"
        )

    def _drawn_strings(self, stdscr):
        return [str(c.args[2]) for c in stdscr.addstr.call_args_list if len(c.args) >= 3]

    def test_header_notices_come_from_the_refresh_pass(self, monkeypatch):
        """With the refresh thread's header gathered, a frame asks
        neither tmux nor the canaries: moving the selection only
        redraws."""
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        calls = []
        _patch_dashboard(monkeypatch, "get_session", lambda: calls.append("session") or "live")
        _patch_dashboard(monkeypatch, "shell_cluster_warnings",
                         lambda p: calls.append("cluster") or [])
        _patch_dashboard(monkeypatch, "hooks_log_warning", lambda: calls.append("log") or "")
        d = Dashboard(initial_mode="dashboard")
        d.preview_enabled = False
        d.initial_load = False
        d.projects = [ccm_core.Project("0:1", "1", "p1", "/w/p1", "IDLE")]
        d._header_cache = ("work", ["cached notice"])
        stdscr = _make_mock_stdscr()
        d.render(stdscr)
        drawn = self._drawn_strings(stdscr)
        assert calls == []
        assert "work — 1 project(s)" in drawn
        assert "⚠ cached notice" in drawn

    def test_header_notices_are_gathered_before_the_first_pass(self, monkeypatch):
        _stub_dashboard_environment(monkeypatch)
        _patch_dashboard(monkeypatch, "shell_cluster_warnings", lambda p: ["cluster"])
        d = Dashboard(initial_mode="dashboard")
        d.preview_enabled = False
        stdscr = _make_mock_stdscr()
        d.render(stdscr)
        assert "⚠ cluster" in self._drawn_strings(stdscr)

    def test_bg_section_is_drawn_when_projects_outnumber_the_rows(self, monkeypatch):
        """More projects than the popup has rows: the project list
        must give up rows to the background block instead of taking
        them all and leaving `b` with nothing to show."""
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        import ccm_agentview

        d = Dashboard(initial_mode="dashboard")
        d.preview_enabled = False
        d.projects = [ccm_core.Project(f"0:{i}", str(i), f"p{i:02d}", f"/w/p{i}", "IDLE")
                      for i in range(40)]
        d.bg_visible = True
        d.bg_sessions = [
            ccm_agentview.BgSession(
                short="abcd1234", pid=100, cwd="/w/proj",
                name="agent demo", state="NEEDS", raw_state="needs_input",
                tempo="active", cli_version="2.1.139",
                session_id="00000000-0000-0000-0000-000000000000",
                created_at=1.0, updated_at=2.0, source="slash",
            )
        ]
        stdscr = _make_mock_stdscr(height=20)
        d.render(stdscr)
        drawn = self._drawn_strings(stdscr)
        assert any(t.startswith("Background sessions (1)") for t in drawn)
        assert any(t == "abcd1234" for t in drawn)
        assert any(t == "p00" for t in drawn), "project rows still render above the block"

    def test_selected_project_stays_visible_below_warning_banners(self, monkeypatch):
        """Warning banners above the list take rows the scroll window
        must account for; with banners, a background block, and a
        short popup, the selected project must still be drawn."""
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        import ccm_agentview
        monkeypatch.setattr("dashboard_render.hooks_log_warning", lambda: "hooks.log is large")
        monkeypatch.setattr("dashboard_render.disable_all_hooks_warning", lambda: "hooks disabled")
        monkeypatch.setattr("dashboard_render.managed_hooks_only_warning", lambda: "managed only")

        d = Dashboard(initial_mode="dashboard")
        d.preview_enabled = False
        d.projects = [ccm_core.Project(f"0:{i}", str(i), f"p{i:02d}", f"/w/p{i}", "IDLE")
                      for i in range(40)]
        d.bg_visible = True
        d.bg_sessions = [
            ccm_agentview.BgSession(
                short="abcd1234", pid=100, cwd="/w/proj",
                name="agent demo", state="NEEDS", raw_state="needs_input",
                tempo="active", cli_version="2.1.139",
                session_id="00000000-0000-0000-0000-000000000000",
                created_at=1.0, updated_at=2.0, source="slash",
            )
        ]
        for selected in (0, 12, 39):
            d.selected = selected
            stdscr = _make_mock_stdscr(height=20)
            d.render(stdscr)
            drawn = self._drawn_strings(stdscr)
            assert any(t == f"p{selected:02d}" for t in drawn), selected
            assert any(t.startswith("Background sessions (1)") for t in drawn), selected

    def test_bg_row_shows_a_long_ask_cut_by_width(self, monkeypatch):
        """A blocked row shows its ask in the directory slot; a wide
        (CJK) ask is cut by display width, so the ellipsis survives
        the drawing and nothing overruns the row."""
        _stub_dashboard_environment(monkeypatch)
        import ccm_agentview
        d = Dashboard(initial_mode="dashboard")
        d.preview_enabled = False
        d.projects = []
        d.bg_visible = True
        d.bg_sessions = [ccm_agentview.BgSession(
            short="abcd1234", pid=100, cwd="/w/proj", name="job", state="NEEDS",
            raw_state="blocked", tempo="blocked", cli_version="2.1.270",
            session_id="00000000-0000-0000-0000-000000000000",
            created_at=1.0, updated_at=2.0, source="slash",
            needs="確認してください " * 20)]
        stdscr = _make_mock_stdscr(width=80, height=20)
        d.render(stdscr)
        drawn = self._drawn_strings(stdscr)
        ask = next(t for t in drawn if t.startswith("確認"))
        assert ask.endswith("…")
        from ccm_render import display_width
        assert display_width(ask) < 80
        assert not any(t.startswith("/w/proj") or t.startswith("~/") for t in drawn)

    def test_bg_section_reservation_leaves_project_rows(self):
        """The block asks for spacer + header + one row per session
        out of the rows available, but never more than leaves the
        minimum project rows."""
        d = Dashboard.__new__(Dashboard)
        assert d._bg_section_rows([], 15) == 3
        assert d._bg_section_rows([object()] * 4, 15) == 6
        assert d._bg_section_rows([object()] * 40, 15) == 15 - Dashboard._BG_MIN_PROJECT_ROWS
        # Room for one or two rows shows nothing, so nothing is taken.
        assert d._bg_section_rows([], 6) == 3
        assert d._bg_section_rows([], 5) == 0
        assert d._bg_section_rows([object()] * 40, 4) == 0
        assert d._bg_section_rows([object()] * 40, 3) == 0
        assert d._bg_section_rows([object()] * 40, 0) == 0

    NOW = 1_000_000

    def _bg_board(self, monkeypatch, tasks_by_dir, position="right",
                  width=120, height=30):
        """Render four IDLE rows: `/w/a` and `/w/b` with `(bg)` and the
        tasks `tasks_by_dir` gives them, `/w/c` with `(bg)` and no task
        list, `/w/d` without background work. Returns the drawn calls
        as (y, x, text)."""
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        import ccm_signals
        import dashboard_render
        monkeypatch.setattr(dashboard_render.time, "time", lambda: self.NOW)
        monkeypatch.setattr(
            ccm_signals, "read_stop_background_tasks",
            lambda d, session_id=None: list(tasks_by_dir.get(d, [])))
        monkeypatch.setattr(Dashboard, "_resolve_preview_pane", lambda self, w: w)
        d = Dashboard(initial_mode="dashboard")
        d.preview_enabled = True
        d.preview_position = position
        d.projects = [
            ccm_core.Project(f"0:{n}", str(i), n, f"/w/{n}", "IDLE",
                             bg_active=n != "d")
            for i, n in enumerate("abcd")]
        stdscr = _make_mock_stdscr(width=width, height=height)
        d.render(stdscr)
        return [tuple(c.args[:3]) for c in stdscr.addstr.call_args_list]

    def _task(self, kind, label, age):
        return {"kind": kind, "label": label, "since": self.NOW - age}

    def test_a_bg_row_shows_how_long_its_oldest_task_has_run(self, monkeypatch):
        drawn = self._bg_board(monkeypatch, {
            "/w/a": [self._task("shell", "x", 600), self._task("cron", "y", 9 * 3600 + 5)],
            "/w/b": [self._task("subagent", "z", 30)]})
        row_of = {}
        for y, _, t in drawn:
            if t in ("a", "b", "c", "d"):
                row_of.setdefault(t, y)
        assert sorted(row_of.values()) == list(range(row_of["a"], row_of["a"] + 4))
        notes = {}
        for y, _, t in drawn:
            if str(t).startswith("(bg"):
                notes.setdefault(y, []).append(t)
        assert notes == {row_of["a"]: ["(bg 9h)"], row_of["b"]: ["(bg)"],
                         row_of["c"]: ["(bg)"]}

    @pytest.mark.parametrize("position", ["right", "bottom"])
    def test_the_preview_names_the_selected_rows_tasks(self, monkeypatch, position):
        drawn = self._bg_board(monkeypatch, {"/w/a": [
            self._task("shell", "until done; do sleep 120; done", 9 * 3600),
            self._task("subagent", "Review the diff", 20)]}, position=position)
        heads = [(y, x, t) for y, x, t in drawn if str(t).startswith("bg: ")]
        assert [t for _, _, t in heads] == ["bg: shell 9h", "bg: subagent <1m"]
        (y0, x0, _), (y1, x1, _) = heads
        assert (y1, x1) == (y0 + 1, x0)
        assert (y0, x0 + len("bg: shell 9h") + 2,
                "until done; do sleep 120; done") in drawn
        assert (y1, x0 + len("bg: subagent <1m") + 2, "Review the diff") in drawn
        if position == "right":
            assert (y0, x0) == (0, 120 - 60 - 1 + 2)
        else:
            assert drawn.index((y0 - 1, 0, "─" * 119)) < drawn.index(heads[0])

    def test_more_tasks_than_lines_end_in_a_count(self, monkeypatch):
        drawn = self._bg_board(monkeypatch, {"/w/a": [
            self._task("shell", f"job {i}", 600) for i in range(5)]})
        heads = [t for _, _, t in drawn if str(t).startswith("bg: ")]
        assert heads == ["bg: shell 10m", "bg: shell 10m", "bg: +3 more"]

    def test_a_row_without_a_task_list_adds_no_preview_lines(self, monkeypatch):
        drawn = self._bg_board(monkeypatch, {"/w/b": [self._task("shell", "x", 600)]})
        assert not [t for _, _, t in drawn if str(t).startswith("bg: ")]

    def _full_list(self, monkeypatch, width, height, bg=False):
        _stub_dashboard_environment(monkeypatch)
        import ccm_agentview
        import ccm_core
        d = Dashboard(initial_mode="dashboard")
        d.preview_enabled = False
        d.projects = [ccm_core.Project(f"0:{i}", str(i), f"p{i:02d}", f"/w/p{i}", "IDLE")
                      for i in range(50)]
        d.bg_visible = bg
        d.bg_sessions = [ccm_agentview.BgSession(
            short="abcd1234", pid=100, cwd="/w/proj", name="job", state="IDLE",
            raw_state="idle", tempo="idle", cli_version="2.1.270",
            session_id="00000000-0000-0000-0000-000000000000",
            created_at=1.0, updated_at=2.0, source="slash")] if bg else []
        stdscr = _make_mock_stdscr(width=width, height=height)
        d.render(stdscr)
        rows = {}
        for call in stdscr.addstr.call_args_list:
            y, x, text = call.args[:3]
            rows.setdefault(y, []).append((x, str(text)))
        return {y: "".join(t for _, t in sorted(parts)) for y, parts in rows.items()}

    @pytest.mark.parametrize("bg", [False, True])
    def test_a_full_list_leaves_the_help_lines_their_rows(self, monkeypatch, bg):
        """More projects than rows: the list stops above a blank row,
        the help lines and the footer."""
        rows = self._full_list(monkeypatch, 120, 30, bg=bg)
        help_rows = [y for y, line in rows.items() if "[Enter] attach" in line]
        tail_rows = [y for y, line in rows.items() if "[?/m] actions & settings" in line]
        assert help_rows
        assert tail_rows == [28]
        assert min(help_rows) - 1 not in rows
        assert "Hooks:" in rows[29]
        assert "p00" in "".join(rows.values())

    def test_a_short_popup_keeps_the_line_naming_the_menu(
            self, monkeypatch):
        """The help gives way from the top so the list keeps its
        minimum rows; the line naming `?` is the one that stays."""
        rows = self._full_list(monkeypatch, 60, 10)
        assert rows[8] == "[?/m] actions & settings  [q] quit"
        assert not any("[w]atch sidekicks" in line for line in rows.values())
        shown = [line for line in rows.values() if "/w/p" in line]
        assert len(shown) == Dashboard._HELP_MIN_BODY_ROWS

    def test_help_lines_give_way_from_the_top(self):
        items = ["[a] aaaa", "[b] bbbb", "[c] cccc", "[d] dddd"]
        tail = "[?/m] actions & settings"
        assert Dashboard._help_lines(items, 200, 5) == [
            f"[a] aaaa  [b] bbbb  [c] cccc  [d] dddd  {tail}  [q] quit"]
        assert Dashboard._help_lines(items, 40, 1) == [f"{tail}  [q] quit"]
        assert Dashboard._help_lines(items, 30, 4) == [
            "[a] aaaa  [b] bbbb  [c] cccc", "[d] dddd", tail, "[q] quit"]
        assert Dashboard._help_lines(items, 30, 3) == [
            "[a] aaaa  [b] bbbb  [c] cccc", tail, "[q] quit"]
        for room in (1, 0, -4):
            assert Dashboard._help_lines(items, 30, room) == [tail]

    def test_many_banners_keep_the_selected_project_and_the_block(self, monkeypatch):
        """Banners take rows out of the same budget as the list and
        the block. With enough of them that a height-only reservation
        would overrun, the selected project is still drawn and the
        block still appears while the minimum project rows fit."""
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        import ccm_agentview
        monkeypatch.setattr("dashboard_render.hooks_log_warning", lambda: "hooks.log is large")
        monkeypatch.setattr("dashboard_render.disable_all_hooks_warning", lambda: "hooks disabled")
        monkeypatch.setattr("dashboard_render.managed_hooks_only_warning", lambda: "managed only")
        monkeypatch.setattr("dashboard_render.shell_cluster_warnings",
                            lambda p: [f"cluster {i}" for i in range(4)])

        d = Dashboard(initial_mode="dashboard")
        d.preview_enabled = False
        d.projects = [ccm_core.Project(f"0:{i}", str(i), f"p{i:02d}", f"/w/p{i}", "IDLE")
                      for i in range(40)]
        d.bg_visible = True
        d.bg_sessions = [
            ccm_agentview.BgSession(
                short="abcd1234", pid=100, cwd="/w/proj",
                name="agent demo", state="NEEDS", raw_state="needs_input",
                tempo="active", cli_version="2.1.139",
                session_id="00000000-0000-0000-0000-000000000000",
                created_at=1.0, updated_at=2.0, source="slash",
            )
        ]
        # 7 banners + header on a 20-row popup leave 8 rows for list
        # and block: 3 project rows minimum, then the block's 3.
        for selected in (0, 12, 39):
            d.selected = selected
            stdscr = _make_mock_stdscr(height=20)
            d.render(stdscr)
            drawn = self._drawn_strings(stdscr)
            assert any(t == f"p{selected:02d}" for t in drawn), selected
            assert any(t.startswith("Background sessions (1)") for t in drawn), selected

    def test_a_popup_too_short_for_the_block_keeps_the_project_rows(self, monkeypatch):
        """When banners leave fewer rows than the minimum project rows
        plus the block, the block yields entirely and the selected
        project is still drawn; nothing is scrolled off into a
        non-existent row."""
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        import ccm_agentview
        monkeypatch.setattr("dashboard_render.shell_cluster_warnings",
                            lambda p: [f"cluster {i}" for i in range(13)])

        d = Dashboard(initial_mode="dashboard")
        d.preview_enabled = False
        d.projects = [ccm_core.Project(f"0:{i}", str(i), f"p{i:02d}", f"/w/p{i}", "IDLE")
                      for i in range(40)]
        d.bg_visible = True
        d.bg_sessions = [
            ccm_agentview.BgSession(
                short="abcd1234", pid=100, cwd="/w/proj",
                name="agent demo", state="NEEDS", raw_state="needs_input",
                tempo="active", cli_version="2.1.139",
                session_id="00000000-0000-0000-0000-000000000000",
                created_at=1.0, updated_at=2.0, source="slash",
            )
        ]
        # 13 banners + header on a 20-row popup leave 2 rows: fewer
        # than the minimum project rows, so the block gets none.
        d.selected = 25
        stdscr = _make_mock_stdscr(height=20)
        d.render(stdscr)  # must not raise
        drawn = self._drawn_strings(stdscr)
        assert any(t == "p25" for t in drawn)
        assert not any(t.startswith("Background sessions") for t in drawn)

    def test_render_with_bg_section_visible(self, monkeypatch):
        """`b` key reveals the background-sessions block below the
        project list. The renderer must tolerate both populated and
        empty bg_sessions without raising — empty is the more common
        case once a user disables their last `--bg` job but leaves
        the section toggled on."""
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        import ccm_agentview

        d = Dashboard(initial_mode="dashboard")
        d.projects = [ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "IDLE")]
        d.bg_visible = True

        # Populated case
        d.bg_sessions = [
            ccm_agentview.BgSession(
                short="abcd1234", pid=100, cwd="/tmp/proj",
                name="agent demo", state="WORKING", raw_state="working",
                tempo="active", cli_version="2.1.139",
                session_id="00000000-0000-0000-0000-000000000000",
                created_at=__import__("time").time() - 120,
                updated_at=__import__("time").time(),
                source="slash",
            )
        ]
        d.render(_make_mock_stdscr())  # must not raise

        # Empty case (daemon running but no active sessions)
        d.bg_sessions = []
        monkeypatch.setattr("ccm_agentview.daemon_running", lambda: True)
        d.render(_make_mock_stdscr())  # must not raise

        # Daemon-down case
        monkeypatch.setattr("ccm_agentview.daemon_running", lambda: False)
        d.render(_make_mock_stdscr())  # must not raise

    def _bg_dashboard(self, monkeypatch, captured, listing, panes_by_target=None,
                      ps="100 1 100 zsh 00:05\n", queries=None):
        """A dashboard with one bg row selected, tmux stubbed. `listing`
        is what `list-windows` answers (None = failure) — but only to a
        query whose format reads the real user option, so a format that
        drops the `@` gets an empty listing, as tmux would give.
        `panes_by_target` maps a window target to the PaneInfo list the
        liveness check sees there (missing = listing failure)."""
        _stub_dashboard_environment(monkeypatch)
        from ccm_pane_state import PaneInfo

        def fake_tmux(*args, **kwargs):
            captured.append(args)
            if args and args[0] == "new-window":
                return "0:@9"
            return ""

        def fake_query(*args):
            if queries is not None:
                queries.append(args)
            if args[0] in ("select-window", "switch-client"):
                captured.append(args)
                return ""
            if args[0] == "list-windows" and "#{@ccm_bg_short}" not in args[-1]:
                return ""
            return listing
        _patch_dashboard(monkeypatch, "tmux_cmd", fake_tmux)
        _patch_dashboard(monkeypatch, "tmux_query", fake_query)
        _patch_dashboard(monkeypatch, "get_session", lambda: "0")
        _patch_dashboard(monkeypatch, "ps_snapshot", lambda: ps)
        _patch_dashboard(
            monkeypatch, "enumerate_window_panes",
            lambda target, ps_lines: (panes_by_target or {}).get(target, []))
        monkeypatch.setattr("os.path.isdir", lambda p: True)

        import ccm_agentview
        d = Dashboard(initial_mode="dashboard")
        d.projects = []
        d.bg_visible = True
        d.bg_sessions = [
            ccm_agentview.BgSession(
                short="abcd1234", pid=100, cwd="/w/proj",
                name="my agent", state="WORKING", raw_state="working",
                tempo="active", cli_version="2.1.139",
                session_id="x", created_at=1.0, updated_at=2.0,
                source="slash",
            ),
        ]
        d.selected = 0
        return d, PaneInfo

    @staticmethod
    def _live(PaneInfo):
        return [PaneInfo("%7", "300", True, "claude", False, 301)]

    @staticmethod
    def _shell(PaneInfo):
        return [PaneInfo("%7", "300", True, "zsh", False, None)]

    def test_bg_attach_tags_the_window_it_opens(self, monkeypatch):
        """The new window carries the session's short as a window
        option, so a later Enter on the same row can find it by tag
        rather than by its (renameable) name."""
        captured = []
        d, _ = self._bg_dashboard(monkeypatch, captured, listing="")
        assert d._handle_key(13, _make_mock_stdscr()) == "attached"
        assert ("set-option", "-wt", "0:@9", dashboard_actions.BG_ATTACH_TAG, "abcd1234") in captured

    def test_bg_attach_switches_to_the_existing_window(self, monkeypatch):
        """Enter on a row whose attach window is open and still hosts
        claude switches to that window; no second `claude attach` is
        typed, since every extra client draws the same conversation.
        The listing is asked for the user option by its full name."""
        from ccm_pane_state import PaneInfo
        captured, queries = [], []
        d, _ = self._bg_dashboard(
            monkeypatch, captured, queries=queries,
            listing="0:@3\tabcd1234\t0:3\n0:@4\t\t0:4",
            panes_by_target={"0:@3": self._live(PaneInfo)})
        assert d._handle_key(13, _make_mock_stdscr()) == "attached"
        names = [c[0] for c in captured if c]
        assert "new-window" not in names and "send-keys" not in names
        assert ("select-window", "-t", "0:@3") in captured
        assert any(q[0] == "list-windows" and "#{@ccm_bg_short}" in q[-1] for q in queries)

    def test_bg_attach_opens_anew_when_the_tagged_window_lost_claude(self, monkeypatch):
        """A tagged window whose attach has ended is a plain shell; a
        fresh attach goes into a new window rather than into it."""
        from ccm_pane_state import PaneInfo
        captured = []
        d, _ = self._bg_dashboard(
            monkeypatch, captured, listing="0:@3\tabcd1234\t0:3",
            panes_by_target={"0:@3": self._shell(PaneInfo)})
        assert d._handle_key(13, _make_mock_stdscr()) == "attached"
        assert "new-window" in [c[0] for c in captured if c]

    def test_bg_attach_reuses_the_live_window_beside_a_finished_one(self, monkeypatch):
        """A finished attach leaves its tagged shell window behind; it
        must not make the one live attach window ambiguous — liveness
        is settled before counting, so the live one is switched to."""
        from ccm_pane_state import PaneInfo
        captured = []
        d, _ = self._bg_dashboard(
            monkeypatch, captured, listing="0:@3\tabcd1234\t0:3\n0:@5\tabcd1234\t0:5",
            panes_by_target={"0:@3": self._shell(PaneInfo), "0:@5": self._live(PaneInfo)})
        assert d._handle_key(13, _make_mock_stdscr()) == "attached"
        names = [c[0] for c in captured if c]
        assert "new-window" not in names
        assert ("select-window", "-t", "0:@5") in captured

    def test_bg_attach_names_the_windows_when_two_are_live(self, monkeypatch):
        """Two live attach windows already draw the conversation; a
        third is not opened, and the message names the two."""
        from ccm_pane_state import PaneInfo
        captured = []
        d, _ = self._bg_dashboard(
            monkeypatch, captured, listing="0:@3\tabcd1234\t0:3\n0:@5\tabcd1234\t0:5",
            panes_by_target={"0:@3": self._live(PaneInfo), "0:@5": self._live(PaneInfo)})
        shown = []
        monkeypatch.setattr(d, "_show_message", lambda st, msg, *a: shown.append(msg))
        assert d._handle_key(13, _make_mock_stdscr()) == ""
        names = [c[0] for c in captured if c]
        assert "new-window" not in names and "send-keys" not in names
        # Named by number, as the person sees them.
        assert shown and "0:3" in shown[-1] and "0:5" in shown[-1]
        assert "@" not in shown[-1]

    @pytest.mark.parametrize("case", ["listing", "ps", "panes"])
    def test_bg_attach_opens_nothing_when_it_cannot_tell(self, monkeypatch, case):
        """When the listing, the process snapshot, or a tagged window's
        panes cannot be read, whether an attach window is open is
        unknown; no window is opened and the person is told."""
        from ccm_pane_state import PaneInfo
        captured = []
        kw = dict(listing="0:@3\tabcd1234\t0:3", panes_by_target={"0:@3": self._live(PaneInfo)})
        if case == "listing":
            kw["listing"] = None
        elif case == "ps":
            kw["ps"] = ""
        else:
            kw["panes_by_target"] = {}
        d, _ = self._bg_dashboard(monkeypatch, captured, **kw)
        shown = []
        monkeypatch.setattr(d, "_show_message", lambda st, msg, *a: shown.append(msg))
        assert d._handle_key(13, _make_mock_stdscr()) == ""
        names = [c[0] for c in captured if c]
        assert "new-window" not in names and "send-keys" not in names
        assert shown and "not opening another" in shown[-1]

    def test_bg_attach_types_and_switches_by_the_new_window_s_id(self, monkeypatch):
        captured = []
        d, _ = self._bg_dashboard(monkeypatch, captured, listing="")
        assert d._handle_key(13, _make_mock_stdscr()) == "attached"
        new = next(c for c in captured if c[0] == "new-window")
        assert new[new.index("-F") + 1] == "#{session_name}:#{window_id}"
        assert ("send-keys", "-t", "0:@9", "claude attach abcd1234", "Enter") in captured
        assert ("select-window", "-t", "0:@9") in captured

    def test_bg_attach_with_a_tagged_window_without_an_id_opens_nothing(self, monkeypatch):
        captured = []
        d, _ = self._bg_dashboard(monkeypatch, captured, listing="0:\tabcd1234\t0:3")
        assert d._handle_key(13, _make_mock_stdscr()) == ""
        assert "new-window" not in [c[0] for c in captured if c]

    def test_bg_attach_window_opened_without_an_id_is_not_typed_into(self, monkeypatch):
        captured = []
        d, _ = self._bg_dashboard(monkeypatch, captured, listing="")
        _patch_dashboard(monkeypatch, "tmux_cmd",
                         lambda *a, **k: captured.append(a) or ("0:" if a[0] == "new-window" else ""))
        assert d._handle_key(13, _make_mock_stdscr()) == ""
        assert "send-keys" not in [c[0] for c in captured if c]

    def test_bg_attach_whose_switch_fails_stays(self, monkeypatch):
        captured = []
        d, _ = self._bg_dashboard(monkeypatch, captured, listing="")
        monkeypatch.setattr(dashboard_actions, "switch_to", lambda t: False)
        assert d._handle_key(13, _make_mock_stdscr()) != "attached"

    def test_bg_row_enter_opens_new_window_and_attaches(self, monkeypatch):
        """Enter on a bg row must create a non-ccm tmux window and
        dispatch `claude attach <short>` to it. We capture every
        tmux_cmd call and assert the sequence: new-window → send-keys
        with the right command → select-window.

        The new-window invocation must keep `-t <session>:` adjacent
        (any flag inserted between them makes tmux read the flag name
        as the target)."""
        _stub_dashboard_environment(monkeypatch)

        captured = []
        def fake_tmux(*args, **kwargs):
            captured.append(args)
            if args and args[0] == "new-window":
                return "0:@5"
            return ""

        def fake_query(*args):
            captured.append(args)
            return ""

        _patch_dashboard(monkeypatch, "tmux_cmd", fake_tmux)
        _patch_dashboard(monkeypatch, "tmux_query", fake_query)
        _patch_dashboard(monkeypatch, "get_session", lambda: "0")
        monkeypatch.setattr("os.path.isdir", lambda p: True)

        import ccm_agentview
        d = Dashboard(initial_mode="dashboard")
        d.projects = []
        d.bg_visible = True
        d.bg_sessions = [
            ccm_agentview.BgSession(
                short="abcd1234", pid=100, cwd="/tmp/proj",
                name="my agent", state="WORKING", raw_state="working",
                tempo="active", cli_version="2.1.139",
                session_id="x", created_at=1.0, updated_at=2.0,
                source="slash",
            ),
        ]
        d.selected = 0  # First bg row

        action = d._handle_key(13, _make_mock_stdscr())  # Enter
        assert action == "attached"

        call_names = [c[0] if c else "" for c in captured]
        assert "new-window" in call_names
        assert "send-keys" in call_names
        assert "select-window" in call_names

        send_keys_call = next(c for c in captured if c and c[0] == "send-keys")
        assert "claude attach abcd1234" in send_keys_call

        # -t must be immediately followed by the session target;
        # anything between them is parsed by tmux as the target value.
        new_window_call = next(c for c in captured if c and c[0] == "new-window")
        t_idx = new_window_call.index("-t")
        assert new_window_call[t_idx + 1] == "0:", (
            f"-t must point directly at the session target, got "
            f"{new_window_call[t_idx + 1]!r} (full call: {new_window_call})"
        )

    def test_bg_attach_skips_cwd_starting_with_dash(self, monkeypatch):
        """tmux `new-window -c <path>` parses any `-`-prefixed arg as
        a flag, so a malformed cwd like '-foo' must NOT be passed —
        we silently drop the -c pair instead (the new window then
        inherits the caller's pwd, which is the safest fallback)."""
        _stub_dashboard_environment(monkeypatch)

        captured = []
        def fake_tmux(*args, **kwargs):
            captured.append(args)
            if args and args[0] == "new-window":
                return "0:5"
            return ""
        _patch_dashboard(monkeypatch, "tmux_cmd", fake_tmux)
        _patch_dashboard(monkeypatch, "tmux_query", lambda *a: "")
        _patch_dashboard(monkeypatch, "get_session", lambda: "0")
        monkeypatch.setattr("os.path.isdir", lambda p: True)

        import ccm_agentview
        d = Dashboard(initial_mode="dashboard")
        d.projects = []
        d.bg_visible = True
        d.bg_sessions = [
            ccm_agentview.BgSession(
                short="abcd1234", pid=1, cwd="-evil",
                name="x", state="WORKING", raw_state="working",
                tempo="active", cli_version="", session_id="",
                created_at=None, updated_at=None, source="",
            ),
        ]
        d.selected = 0
        d._handle_key(13, _make_mock_stdscr())

        new_window_call = next(c for c in captured if c and c[0] == "new-window")
        assert "-c" not in new_window_call, (
            f"new-window must not receive -c with a -prefixed path: "
            f"{new_window_call}"
        )

    def test_bg_attach_refuses_invalid_short(self, monkeypatch):
        """Defence-in-depth: even if a malformed short somehow reached
        bg_sessions (e.g. someone bypassed the agentview filter), the
        attach handler must refuse before tmux send-keys.

        Hits the receiving shell's metachar-interpretation surface."""
        _stub_dashboard_environment(monkeypatch)

        captured = []
        _patch_dashboard(monkeypatch, "tmux_cmd",
                         lambda *a, **k: captured.append(a) or "")
        _patch_dashboard(monkeypatch, "get_session", lambda: "0")

        import ccm_agentview
        d = Dashboard(initial_mode="dashboard")
        # Past the check nothing else would stop the attach.
        monkeypatch.setattr(d, "_find_bg_attach_windows", lambda *a: ("none", []))
        d.projects = []
        d.bg_visible = True
        d.bg_sessions = [
            ccm_agentview.BgSession(
                short="abc;rm", pid=1, cwd="/tmp",
                name="x", state="WORKING", raw_state="working",
                tempo="active", cli_version="", session_id="",
                created_at=None, updated_at=None, source="",
            ),
        ]
        d.selected = 0
        action = d._handle_key(13, _make_mock_stdscr())

        assert action != "attached"
        # No tmux operations should have been dispatched
        assert not any(c and c[0] in ("new-window", "send-keys") for c in captured)

    def test_b_key_toggle_on_fetches_immediately(self, monkeypatch):
        """Pressing `b` to show the section must do a synchronous
        fetch so the first paint after toggle is already populated.
        Without this the user sees "Background sessions (0)" for one
        refresh cycle before the real list appears."""
        _stub_dashboard_environment(monkeypatch)

        fetch_calls = []
        monkeypatch.setattr(
            "dashboard.Dashboard._fetch_bg_sessions",
            lambda self: fetch_calls.append("called") or [],
        )

        d = Dashboard(initial_mode="dashboard")
        d.projects = []
        d.bg_visible = False
        d.bg_sessions = []

        fetch_calls.clear()
        d._handle_key(ord("b"), _make_mock_stdscr())
        assert d.bg_visible is True
        assert len(fetch_calls) == 1, "toggle-on must fetch once"

        # Toggle off should NOT fetch (saves I/O)
        fetch_calls.clear()
        d._handle_key(ord("b"), _make_mock_stdscr())
        assert d.bg_visible is False
        assert fetch_calls == [], "toggle-off must not fetch"

    def test_enter_with_stale_bg_selection_does_not_crash(self, monkeypatch):
        """Race: user selected a bg row, refresh tick wiped the bg
        list, render() hasn't fired yet to clamp self.selected, user
        presses Enter. The Enter dispatch must NOT IndexError into
        the project list — it should silently do nothing until the
        next render normalises the selection."""
        _stub_dashboard_environment(monkeypatch)
        import ccm_core

        d = Dashboard(initial_mode="dashboard")
        d.projects = [
            ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "IDLE"),
            ccm_core.Project("0:2", "2", "beta",  "/tmp/b", "IDLE"),
        ]
        d.bg_visible = True
        d.bg_sessions = []          # the refresh tick just cleared it
        d.selected = 2              # stale — pointed at the (now gone) bg row

        # Must not raise. Returns "" (no action).
        action = d._handle_key(13, _make_mock_stdscr())
        assert action != "attached"

    def test_b_key_clamps_selection_when_hiding_bg(self, monkeypatch):
        """Toggling bg off while a bg row is selected must move the
        ▶ marker back into the project list so subsequent navigation
        starts from a sane position."""
        _stub_dashboard_environment(monkeypatch)

        import ccm_core
        import ccm_agentview
        d = Dashboard(initial_mode="dashboard")
        d.projects = [
            ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "IDLE"),
            ccm_core.Project("0:2", "2", "beta",  "/tmp/b", "IDLE"),
        ]
        d.bg_visible = True
        d.bg_sessions = [
            ccm_agentview.BgSession(
                short="abcd1234", pid=100, cwd="/tmp",
                name="x", state="WORKING", raw_state="working",
                tempo="active", cli_version="", session_id="x",
                created_at=None, updated_at=None, source="",
            ),
        ]
        d.selected = 2  # bg row (index 2 = projects(0,1) then bg(2))

        d._handle_key(ord("b"), _make_mock_stdscr())

        assert d.bg_visible is False
        # Selection must have moved back into the project list
        assert 0 <= d.selected < len(d.projects)

    def test_render_with_canary_warnings_active(self, monkeypatch):
        """Exercises every canary banner row at once. Catches
        off-by-one layout bugs and reference-before-assignment errors
        in the canary block — a stray edit that touches a variable
        before it is bound would raise UnboundLocalError on every
        dashboard open, and this test makes that immediate.
        """
        _stub_dashboard_environment(monkeypatch)
        # Re-stub three of the canaries to return non-empty messages
        monkeypatch.setattr("dashboard_render.hooks_log_warning",
                            lambda: "hooks.log too big — clear it")
        monkeypatch.setattr("dashboard_render.disable_all_hooks_warning",
                            lambda *a, **kw: "disableAllHooks set")
        monkeypatch.setattr("dashboard_render.managed_hooks_only_warning",
                            lambda *a, **kw: "managed hooks only")
        monkeypatch.setattr("dashboard_render.shell_cluster_warnings",
                            lambda p: ["alpha: silent exit cluster"])

        import ccm_core
        d = Dashboard(initial_mode="dashboard")
        d.projects = [
            ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "SHELL"),
        ]
        d.hooks_on = False  # also exercises the "Hooks: OFF" banner
        d.render(_make_mock_stdscr())


# ─── _strip_osc8_hyperlinks ───

class TestStripOsc8Hyperlinks:
    """Curses cannot render OSC 8 hyperlinks; the wrapper bytes leak
    into the preview as `^]8;id=...;URL` literal text. Stripping the
    wrappers and keeping the visible label preserves the user's
    intent without breaking the layout.
    """

    def test_strips_complete_sequence_keeps_label(self):
        text = "\x1b]8;id=abc;https://example.com/x\x1b\\#42\x1b]8;;\x1b\\"
        assert Dashboard._strip_osc8_hyperlinks(text) == "#42"

    def test_strips_with_bel_terminator(self):
        # Some terminals emit BEL (\x07) as the OSC 8 terminator.
        text = "\x1b]8;;https://example.com\x07link text\x1b]8;;\x07"
        assert Dashboard._strip_osc8_hyperlinks(text) == "link text"

    def test_keeps_surrounding_text(self):
        text = "PR \x1b]8;;https://x.com\x1b\\#11\x1b]8;;\x1b\\ done"
        assert Dashboard._strip_osc8_hyperlinks(text) == "PR #11 done"

    def test_drops_orphan_open_sequence(self):
        # Capture cut off mid-sequence — must not leave dangling chars.
        text = "leftover \x1b]8;id=foo;https://x.com\x1b\\rest"
        result = Dashboard._strip_osc8_hyperlinks(text)
        assert "\x1b]8" not in result

    def test_preserves_non_osc8_escapes(self):
        # SGR colour codes (\x1b[...m) must survive untouched.
        text = "\x1b[31mred\x1b[0m"
        assert Dashboard._strip_osc8_hyperlinks(text) == text

    def test_empty_input(self):
        assert Dashboard._strip_osc8_hyperlinks("") == ""


# ─── _strip_last_grapheme ───

class TestStripLastGrapheme:
    """Backspace should delete one user-perceived character (grapheme cluster)."""

    def test_ascii(self):
        assert Dashboard._strip_last_grapheme("abc") == "ab"

    def test_cjk(self):
        assert Dashboard._strip_last_grapheme("日本語") == "日本"

    def test_combining_mark(self):
        # é as e + combining acute accent (U+0301)
        assert Dashboard._strip_last_grapheme("cafe\u0301") == "caf"

    def test_multiple_combining_marks(self):
        # a + combining tilde + combining acute
        assert Dashboard._strip_last_grapheme("xa\u0303\u0301") == "x"

    def test_single_char(self):
        assert Dashboard._strip_last_grapheme("a") == ""

    def test_empty(self):
        assert Dashboard._strip_last_grapheme("") == ""

    def test_zwj_sequence(self):
        # 👨‍💻 = 👨 + ZWJ + 💻
        assert Dashboard._strip_last_grapheme("\U0001f468\u200d\U0001f4bb") == ""

    def test_zwj_after_text(self):
        assert Dashboard._strip_last_grapheme("x\U0001f468\u200d\U0001f4bb") == "x"




class TestFastTick:
    """Hybrid refresh: `_fast_tick` overlays pushed-state TRANSITIONS
    (`@ccm_prev_state` changes between ticks) onto the displayed list
    so hook-driven changes appear in ~FAST_TICK_INTERVAL instead of
    waiting out the 2 s slow poll. Transition-gating is the contract
    under test: reacting to the absolute pushed value would re-fight
    the slow path wherever they legitimately diverge (HOLD_NO_WRITE
    displays), producing a 2 s flicker cycle."""

    def _dash(self, monkeypatch, listing):
        """Dashboard with one IDLE project and a mutable pushed-state
        listing. `listing` is a single-element list holding the
        list-windows output so tests can swap it between ticks."""
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        d = Dashboard(initial_mode="dashboard")
        d.projects = [
            ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "IDLE", window_id="@1"),
            ccm_core.Project("0:2", "2", "beta", "/tmp/b", "BUSY", window_id="@2"),
        ]
        monkeypatch.setattr("dashboard_refresh.tmux_cmd",
                            lambda *a, **k: listing[0])
        return d

    def test_first_sample_is_baseline_only(self, monkeypatch):
        listing = ["@1\talpha\tBUSY\n@2\tbeta\tBUSY"]
        d = self._dash(monkeypatch, listing)
        d._fast_tick()
        assert d.projects[0].state == "IDLE"
        assert d.data_dirty is False

    def test_transition_overlays_state_and_marks_dirty(self, monkeypatch):
        listing = ["@1\talpha\tIDLE\n@2\tbeta\tBUSY"]
        d = self._dash(monkeypatch, listing)
        d._fast_tick()  # baseline
        listing[0] = "@1\talpha\tPERMIT\n@2\tbeta\tBUSY"
        d._fast_tick()
        assert d.projects[0].state == "PERMIT"
        assert d.projects[1].state == "BUSY"  # untouched
        assert d.data_dirty is True

    def test_steady_divergence_never_overlaid(self, monkeypatch):
        """Pushed value differs from the displayed state but does not
        CHANGE between ticks (a HOLD_NO_WRITE display) — the fast
        tick must not touch it, however many ticks pass."""
        listing = ["@1\talpha\tBUSY\n@2\tbeta\tBUSY"]
        d = self._dash(monkeypatch, listing)
        for _ in range(5):
            d._fast_tick()
        assert d.projects[0].state == "IDLE"
        assert d.data_dirty is False

    def test_empty_pushed_value_ignored(self, monkeypatch):
        """A window whose @ccm_prev_state is unset (fresh window, no
        commit yet) transitions "" → nothing; an empty NEW value must
        also never blank a displayed state."""
        listing = ["@1\talpha\tIDLE\n@2\tbeta\tBUSY"]
        d = self._dash(monkeypatch, listing)
        d._fast_tick()
        listing[0] = "@1\talpha\t\n@2\tbeta\tBUSY"
        d._fast_tick()
        assert d.projects[0].state == "IDLE"
        assert d.data_dirty is False

    def test_a_renumbered_window_takes_its_own_transition(self, monkeypatch):
        # alpha (@1) and beta (@2) swapped numbers since the list was
        # built; the channel names windows by id.
        listing = ["@2\tbeta\tBUSY\n@1\talpha\tIDLE"]
        d = self._dash(monkeypatch, listing)
        d._fast_tick()
        listing[0] = "@2\tbeta\tIDLE\n@1\talpha\tPERMIT"
        d._fast_tick()
        assert [p.state for p in d.projects] == ["PERMIT", "IDLE"]

    def test_a_hook_write_does_not_hide_an_external_permit(self, monkeypatch):
        # A tool outside the terminal holds the request (`queue` is the
        # name it gave); the main conversation's hook then wrote BUSY.
        listing = ["@1\talpha\tPERMIT\tqueue\n@2\tbeta\tBUSY\t"]
        d = self._dash(monkeypatch, listing)
        d.projects[0].state = "PERMIT"
        d._fast_tick()
        listing[0] = "@1\talpha\tBUSY\tqueue\n@2\tbeta\tBUSY\t"
        d._fast_tick()
        assert d.projects[0].state == "PERMIT"
        assert d.data_dirty is False

    def test_an_external_permit_ends_with_its_report(self, monkeypatch):
        listing = ["@1\talpha\tBUSY\tqueue\n@2\tbeta\tBUSY\t"]
        d = self._dash(monkeypatch, listing)
        d.projects[0].state = "PERMIT"
        d._fast_tick()
        listing[0] = "@1\talpha\tBUSY\t\n@2\tbeta\tBUSY\t"
        d._fast_tick()
        assert d.projects[0].state == "BUSY"
        assert d.data_dirty is True

    def test_an_external_permit_does_not_stand_over_a_stopped_claude(self, monkeypatch):
        listing = ["@1\talpha\tPERMIT\tqueue\n@2\tbeta\tBUSY\t"]
        d = self._dash(monkeypatch, listing)
        d.projects[0].state = "PERMIT"
        d._fast_tick()
        listing[0] = "@1\talpha\tSHELL\tqueue\n@2\tbeta\tBUSY\t"
        d._fast_tick()
        assert d.projects[0].state == "SHELL"

    def test_scan_failure_degrades_to_polling(self, monkeypatch):
        """A broken fast tick must not kill the refresh thread — it
        logs and returns, leaving plain 2 s polling in charge."""
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        d = Dashboard(initial_mode="dashboard")
        d.projects = [ccm_core.Project("0:1", "1", "a", "/tmp/a", "IDLE")]

        def _boom(*a, **k):
            raise RuntimeError("tmux gone")
        logged = []
        monkeypatch.setattr("dashboard_refresh.tmux_cmd", _boom)
        monkeypatch.setattr("dashboard_refresh.log_caught_exception", logged.append)
        d._fast_tick()  # must not raise
        assert logged == ["dashboard._fast_tick"]
        assert d.projects[0].state == "IDLE"


class TestStableDisplayOrder:
    """`_set_projects_stable` freezes the row order for the dashboard's
    lifetime and pins the selection to the same project by identity, so
    live state changes (which re-sort build_project_list's output)
    don't reshuffle rows under the cursor mid-interaction."""

    def _dash(self, monkeypatch):
        _stub_dashboard_environment(monkeypatch)
        return Dashboard(initial_mode="dashboard")

    def _mk(self, *specs):
        import ccm_core
        return [ccm_core.Project(t, t.split(":")[1], n, f"/tmp/{n}", s)
                for (t, n, s) in specs]

    def test_first_build_sets_frozen_order(self, monkeypatch):
        d = self._dash(monkeypatch)
        d._display_order = []
        d.selected = 0
        d.projects = []
        p = self._mk(("0:1", "a", "IDLE"), ("0:2", "b", "BUSY"))
        d._set_projects_stable(p)
        assert d._display_order == ["0:1", "0:2"]
        assert [x.name for x in d.projects] == ["a", "b"]

    def test_state_change_does_not_reorder(self, monkeypatch):
        d = self._dash(monkeypatch)
        d._display_order = []
        d.selected = 0
        d.projects = []
        d._set_projects_stable(self._mk(("0:1", "a", "IDLE"),
                                        ("0:2", "b", "BUSY")))
        # Next refresh: build_project_list would sort PERMIT first, so
        # it hands us b(PERMIT) before a(IDLE). Frozen order must win.
        d._set_projects_stable(self._mk(("0:2", "b", "PERMIT"),
                                        ("0:1", "a", "IDLE")))
        assert [x.name for x in d.projects] == ["a", "b"]
        assert d.projects[1].state == "PERMIT"  # state updated in place

    def test_selection_follows_project_by_identity(self, monkeypatch):
        d = self._dash(monkeypatch)
        d._display_order = []
        d.projects = []
        d._set_projects_stable(self._mk(("0:1", "a", "IDLE"),
                                        ("0:2", "b", "IDLE"),
                                        ("0:3", "c", "IDLE")))
        d.selected = 2  # cursor on "c"
        # "a" (above the cursor) vanishes → c's index would shift 2→1.
        d._set_projects_stable(self._mk(("0:2", "b", "IDLE"),
                                        ("0:3", "c", "IDLE")))
        assert d.projects[d.selected].name == "c", (
            "selection must stay on the same project, not the same index")

    def test_new_project_appends_and_keeps_frozen(self, monkeypatch):
        d = self._dash(monkeypatch)
        d._display_order = []
        d.projects = []
        d._set_projects_stable(self._mk(("0:1", "a", "IDLE"),
                                        ("0:2", "b", "IDLE")))
        # A newly-opened PERMIT project must NOT jump above the frozen
        # rows — it appends at the end.
        d._set_projects_stable(self._mk(("0:3", "c", "PERMIT"),
                                        ("0:1", "a", "IDLE"),
                                        ("0:2", "b", "IDLE")))
        assert [x.name for x in d.projects] == ["a", "b", "c"]
        assert d._display_order == ["0:1", "0:2", "0:3"]

    def test_vanished_project_returns_to_slot(self, monkeypatch):
        d = self._dash(monkeypatch)
        d._display_order = []
        d.projects = []
        d._set_projects_stable(self._mk(("0:1", "a", "IDLE"),
                                        ("0:2", "b", "IDLE"),
                                        ("0:3", "c", "IDLE")))
        d._set_projects_stable(self._mk(("0:1", "a", "IDLE"),
                                        ("0:3", "c", "IDLE")))  # b gone
        d._set_projects_stable(self._mk(("0:1", "a", "IDLE"),
                                        ("0:2", "b", "IDLE"),
                                        ("0:3", "c", "IDLE")))  # b back
        assert [x.name for x in d.projects] == ["a", "b", "c"]


class TestResolvePreviewPane:
    """`_resolve_preview_pane` picks the TRACKED claude pane to
    preview, not just the focused pane — so a split window with claude
    in a non-active pane (or a CCM_IGNORE'd sidekick focused) previews
    the right session. `capture-pane -t <window>` would otherwise grab
    the active pane."""

    def _pane(self, pane_id, pid, active=False, ignored=False, claude=False):
        from ccm_pane_state import PaneInfo
        return PaneInfo(pane_id, pid, active, "cmd", ignored,
                        int(pid) + 1 if claude else None)

    def _dash(self, monkeypatch, panes):
        _stub_dashboard_environment(monkeypatch)
        d = Dashboard(initial_mode="dashboard")
        monkeypatch.setattr("dashboard_render.ps_snapshot", lambda: "")
        monkeypatch.setattr("dashboard_render.enumerate_window_panes",
                            lambda win, ps: panes)
        return d

    def test_active_claude_pane_used(self, monkeypatch):
        # active pane hosts claude → use it (unchanged common case)
        d = self._dash(monkeypatch, [
            self._pane("%0", "100", active=True, claude=True),
            self._pane("%1", "200")])
        assert d._resolve_preview_pane("0:5") == "%0"

    def test_claude_in_non_active_pane_preferred_over_focus(self, monkeypatch):
        # active pane is a shell; claude is in the OTHER pane → preview
        # the claude pane, not the focused shell.
        d = self._dash(monkeypatch, [
            self._pane("%0", "100", active=True),          # active shell
            self._pane("%1", "200", claude=True)])         # claude
        assert d._resolve_preview_pane("0:5") == "%1"

    def test_ignored_sidekick_excluded(self, monkeypatch):
        # active pane is a CCM_IGNORE'd claude sidekick; the tracked
        # main claude is in a non-active pane → preview the main, never
        # the ignored sidekick.
        d = self._dash(monkeypatch, [
            self._pane("%0", "100", active=True, ignored=True, claude=True),
            self._pane("%1", "200", claude=True)])
        assert d._resolve_preview_pane("0:5") == "%1"

    def test_no_claude_falls_back_to_window(self, monkeypatch):
        d = self._dash(monkeypatch, [
            self._pane("%0", "100", active=True),
            self._pane("%1", "200")])
        assert d._resolve_preview_pane("0:5") == "0:5"

    def test_no_panes_falls_back_to_window(self, monkeypatch):
        d = self._dash(monkeypatch, [])
        assert d._resolve_preview_pane("0:5") == "0:5"

    def test_pane_from_the_refresh_pass_is_used(self, monkeypatch):
        d = self._dash(monkeypatch, [])
        looked = []
        monkeypatch.setattr("dashboard_render.enumerate_window_panes",
                            lambda win, ps: looked.append(win) or [])
        d._preview_pane_cache = {"0:5": "%9"}
        assert d._resolve_preview_pane("0:5") == "%9"
        assert looked == []

    def test_the_selected_project_is_previewed_by_window_id(self, monkeypatch):
        import ccm_core
        d = self._dash(monkeypatch, [])
        d.projects = [ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "IDLE",
                                       window_id="@4")]
        d.selected = 0
        d._last_preview_target, d._preview_lines = None, []
        d._preview_pane_cache = {"@4": "%9", "0:1": "%1"}
        captured = []
        monkeypatch.setattr("dashboard_render.tmux_cmd",
                            lambda *a, **k: captured.append(a) or "text")
        d._update_preview(d.projects[0])
        assert captured[0][3] == "%9"

    def test_window_the_pass_missed_is_looked_up_once(self, monkeypatch):
        d = self._dash(monkeypatch, [])
        looked = []
        monkeypatch.setattr(
            "dashboard_render.enumerate_window_panes",
            lambda win, ps: looked.append(win) or [self._pane("%3", "300", claude=True)])
        d._preview_pane_cache = {}
        assert d._resolve_preview_pane("0:7") == "%3"
        assert d._resolve_preview_pane("0:7") == "%3"
        assert looked == ["0:7"]

    def test_refresh_pass_resolves_every_window(self, monkeypatch):
        d = self._dash(monkeypatch, [])
        monkeypatch.setattr("dashboard_render.enumerate_all_window_panes", lambda ps, panes=None: {
            "@1": [self._pane("%0", "100", active=True), self._pane("%1", "200", claude=True)],
            "@2": [self._pane("%2", "300", active=True, ignored=True, claude=True)],
        })
        assert d._collect_preview_panes() == {"@1": "%1", "@2": "@2"}


# ─── Project-key selection guard (bg rows) ───

class TestProjectKeySelectionGuard:
    """While the bg section is visible, rows below the project list
    are bg sessions, so `self.selected` can be >= len(projects). The
    project-scoped action keys (p/n/r/i) must no-op there — like
    Enter already does — instead of IndexError-ing into projects[]
    via `_do_preview` / `_do_rename` / `_do_remove` /
    `_do_ignore_toggle`."""

    PROJECT_KEYS = [
        (ord("p"), "_do_preview"),
        (ord("n"), "_do_rename"),
        (ord("r"), "_do_remove"),
        (ord("i"), "_do_ignore_toggle"),
    ]

    def _dash(self, monkeypatch, selected=1, bg_count=1):
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        import ccm_agentview
        d = Dashboard(initial_mode="dashboard")
        d.projects = [
            ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "IDLE"),
        ]
        d.bg_visible = True
        d.bg_sessions = [
            ccm_agentview.BgSession(
                short="abcd1234", pid=100, cwd="/tmp",
                name="x", state="WORKING", raw_state="working",
                tempo="active", cli_version="", session_id="x",
                created_at=None, updated_at=None, source="",
            ),
        ][:bg_count]
        d.selected = selected
        return d

    @pytest.mark.parametrize("key,method", PROJECT_KEYS)
    def test_project_key_on_bg_row_is_noop(self, monkeypatch, key, method):
        # selected=1 with one project → the bg row.
        d = self._dash(monkeypatch, selected=1)
        calls = []
        monkeypatch.setattr(Dashboard, method,
                            lambda self, stdscr, project=None: calls.append(method))
        action = d._handle_key(key, _make_mock_stdscr())  # must not raise
        assert action == ""
        assert calls == [], f"{method} must not run on a bg row"

    @pytest.mark.parametrize("key,method", PROJECT_KEYS)
    def test_project_key_on_stale_row_is_noop(self, monkeypatch, key,
                                              method):
        # Stale selection: bg list was wiped by a refresh tick but
        # render() hasn't clamped self.selected yet.
        d = self._dash(monkeypatch, selected=1, bg_count=0)
        calls = []
        monkeypatch.setattr(Dashboard, method,
                            lambda self, stdscr, project=None: calls.append(method))
        d._handle_key(key, _make_mock_stdscr())  # must not raise
        assert calls == []

    @pytest.mark.parametrize("key,method", PROJECT_KEYS)
    def test_project_key_on_project_row_still_works(self, monkeypatch,
                                                    key, method):
        d = self._dash(monkeypatch, selected=0)
        calls = []
        monkeypatch.setattr(Dashboard, method,
                            lambda self, stdscr, project=None: calls.append(method))
        d._handle_key(key, _make_mock_stdscr())
        assert calls == [method]


class TestRowKeysActOnTheMarkedRow:
    """A row key acts on the row the last paint marked, taken once."""

    def _dash(self, monkeypatch, selected=1):
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        import ccm_agentview
        d = Dashboard(initial_mode="dashboard")
        d.projects = [ccm_core.Project(f"s:{i}", str(i), f"p{i}", f"projects/p{i}",
                                       "IDLE", window_id=f"@{i}")
                      for i in range(3)]
        d._display_order = [p.window_ref for p in d.projects]
        d.bg_visible = True
        d.bg_sessions = [ccm_agentview.BgSession(
            short="abcd1234", pid=100, cwd="projects/bg", name="x",
            state="WORKING", raw_state="working", tempo="active",
            cli_version="", session_id="session-a", created_at=None,
            updated_at=None, source="")]
        d.selected = selected
        return d

    @staticmethod
    def _close(d, window):
        with d.lock:
            d._set_projects_stable([p for p in d.projects if p.window_ref != window])

    def _attached(self, monkeypatch):
        attached = []
        monkeypatch.setattr(Dashboard, "_do_attach", lambda self, s, project=None: (
            attached.append(project.window_ref), "")[1])
        return attached

    def test_a_refresh_during_the_paint_marks_and_targets_one_row(
            self, monkeypatch):
        d = self._dash(monkeypatch)
        real = d._header_notices

        def notices():  # @0 closes while the header is drawn
            self._close(d, "@0")
            return real()
        monkeypatch.setattr(d, "_header_notices", notices)
        stdscr = _make_mock_stdscr()
        d.render(stdscr)
        drawn = [c.args[2] for c in stdscr.addstr.call_args_list]
        assert drawn[drawn.index("  ▶ ") + 1] == "#1"
        attached = self._attached(monkeypatch)
        d._handle_key(10, _make_mock_stdscr())
        assert attached == ["@1"]

    @pytest.mark.parametrize("selected", [1, 3])  # a project, a background row
    def test_a_marker_that_could_not_be_written_takes_no_row_key(
            self, monkeypatch, selected):
        import curses as _curses
        d = self._dash(monkeypatch, selected=selected)
        stdscr = _make_mock_stdscr()

        def addstr(y, x, text, attr=0):
            if text == "  ▶ ":
                raise _curses.error("cannot write")
        stdscr.addstr.side_effect = addstr
        d.render(stdscr)
        acted = []
        monkeypatch.setattr(Dashboard, "_do_attach", lambda self, s, row: (
            acted.append(row), "")[1])
        monkeypatch.setattr(Dashboard, "_do_attach_bg", lambda self, s, row: (
            acted.append(row), "")[1])
        d._handle_key(10, _make_mock_stdscr())
        assert acted == []

    def test_the_preview_shows_the_marked_row(self, monkeypatch):
        d = self._dash(monkeypatch)
        d.preview_enabled, d.preview_position = True, "right"
        monkeypatch.setattr(d, "_resolve_preview_pane", lambda ref: ref)
        captured = []
        monkeypatch.setattr("dashboard_render.tmux_cmd", lambda *a, **k: (
            captured.append(a[a.index("-t") + 1]) if a[0] == "capture-pane"
            else None) or "text")
        real = d._header_notices

        def notices():  # @1 closes while the header is drawn
            self._close(d, "@1")
            return real()
        monkeypatch.setattr(d, "_header_notices", notices)
        stdscr = _make_mock_stdscr()
        d.render(stdscr)
        drawn = [c.args[2] for c in stdscr.addstr.call_args_list]
        assert drawn[drawn.index("  ▶ ") + 1] == "#1"
        assert captured == ["@1"]

    @pytest.mark.parametrize("height, marked", [(14, False), (24, True)])
    def test_a_background_row_below_the_screen_takes_no_row_key(
            self, monkeypatch, height, marked):
        import dataclasses
        d = self._dash(monkeypatch)
        d.bg_sessions = [dataclasses.replace(
            d.bg_sessions[0], short=f"abcd123{i}", session_id=f"session-{i}")
            for i in range(9)]
        d.selected = len(d.projects) + 8  # the last background row
        d.render(_make_mock_stdscr(height=height))
        asked = []
        monkeypatch.setattr(Dashboard, "_do_attach_bg", lambda self, s, row: (
            asked.append(row.short), "")[1])
        d._handle_key(10, _make_mock_stdscr())
        assert asked == (["abcd1238"] if marked else [])

    def test_a_screen_too_small_for_the_list_takes_no_row_key(
            self, monkeypatch):
        d = self._dash(monkeypatch)
        d.render(_make_mock_stdscr(width=30))
        attached = self._attached(monkeypatch)
        d._handle_key(10, _make_mock_stdscr())
        assert attached == []

    def test_a_list_change_after_the_check_keeps_the_target(self, monkeypatch):
        d = self._dash(monkeypatch)
        d.render(_make_mock_stdscr())
        real = d._row_target

        def target():
            row = real()
            self._close(d, "@1")  # published right after the check
            return row
        monkeypatch.setattr(d, "_row_target", target)
        toggled = []
        monkeypatch.setattr(d, "_toggle_project_ignore", lambda s, p: (
            toggled.append(p.window_ref), False)[1])
        d._handle_key(ord("i"), _make_mock_stdscr())
        assert toggled == ["@1"]

    def test_a_background_row_replaced_after_the_check_keeps_the_target(
            self, monkeypatch):
        import dataclasses
        d = self._dash(monkeypatch, selected=3)
        d.render(_make_mock_stdscr())
        real = d._row_target

        def target():
            row = real()
            with d.lock:
                d.bg_sessions = [dataclasses.replace(
                    d.bg_sessions[0], short="bbbbbbbb", session_id="session-b")]
            return row
        monkeypatch.setattr(d, "_row_target", target)
        asked = []
        monkeypatch.setattr(dashboard_actions, "get_session", lambda: "s")
        monkeypatch.setattr(d, "_find_bg_attach_windows", lambda session, short: (
            asked.append(short), ("unknown", []))[1])
        d._handle_key(10, _make_mock_stdscr())
        assert asked == ["abcd1234"]

    def test_a_background_row_replaced_before_the_key_takes_no_key(
            self, monkeypatch):
        import dataclasses
        d = self._dash(monkeypatch, selected=3)
        d.render(_make_mock_stdscr())
        d.bg_sessions = [dataclasses.replace(
            d.bg_sessions[0], short="bbbbbbbb", session_id="session-b")]
        attached = []
        monkeypatch.setattr(Dashboard, "_do_attach_bg", lambda self, s, row: (
            attached.append(row.short), "")[1])
        d._handle_key(10, _make_mock_stdscr())
        assert attached == []

    def test_any_key_after_the_list_emptied_is_safe(self, monkeypatch):
        d = self._dash(monkeypatch)
        d.render(_make_mock_stdscr())
        d.projects, d.bg_sessions = [], []
        for key in (10, ord("i"), ord("j"), ord("q")):
            d._handle_key(key, _make_mock_stdscr())  # must not raise


# ─── _do_exit_all pane targeting ───

class TestDoExitAllTargetsClaudePane:
    """`_do_exit_all` must resolve the claude-hosting pane and send
    Escape + `/exit` to IT — never to the window target, which tmux
    routes to the window's ACTIVE pane. In a split window with a
    shell focused, sending to the window would inject `exit` into the
    user's shell and kill the pane (the shape `auto_exit_idle`'s
    find_claude_pid resolution already guards against)."""

    def _pane(self, pane_id, pid, active=False, ignored=False,
              claude=False):
        from ccm_pane_state import PaneInfo
        return PaneInfo(pane_id, pid, active, "cmd", ignored,
                        int(pid) + 1 if claude else None)

    def _dash(self, monkeypatch, panes, answer="y"):
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        d = Dashboard(initial_mode="dashboard")
        d.projects = [
            ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "IDLE", window_id="@1"),
        ]
        import ccm_exit
        import ccm_roles
        import ccm_pane_state
        monkeypatch.setattr(ccm_core, "build_project_list", lambda **kw: d.projects)
        monkeypatch.setattr(ccm_core, "window_named", lambda name: ("@1", None))
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")
        monkeypatch.setattr(ccm_pane_state, "enumerate_window_panes", lambda *a: panes)
        monkeypatch.setattr(ccm_roles, "pending", lambda *a: False)
        monkeypatch.setattr(ccm_core, "tmux_query", lambda *a, **kw: "")
        monkeypatch.setattr(ccm_exit.time, "sleep", lambda n: None)
        monkeypatch.setattr(d, "_prompt", lambda *a: answer)
        monkeypatch.setattr(d, "_spool_text", lambda *a: None)
        monkeypatch.setattr(d, "_show_message", lambda *a: None)
        monkeypatch.setattr(d, "_trigger_rebuild", lambda: None)
        def run(screen, title, function, *args):
            with ccm_core.raise_on_die():
                try:
                    function(*args)
                except ccm_core.CCMError:
                    return False
        monkeypatch.setattr(d, "_run_terminal_command", run)
        captured = []
        def tmux(*args):
            captured.append(args)
            return 'zsh' if args[0] == 'display-message' else 'conversation prompt'
        monkeypatch.setattr(ccm_core, "tmux_cmd", tmux)
        return d, captured

    def test_exit_goes_to_claude_pane_not_active_shell(self,
                                                       monkeypatch):
        # Split window: active pane is a shell, claude lives in the
        # OTHER pane. Every keystroke must target the claude pane.
        panes = [
            self._pane("%0", "100", active=True),            # active shell
            self._pane("%1", "200", claude=True),            # claude
        ]
        d, captured = self._dash(monkeypatch, panes)
        d._do_exit_all(_make_mock_stdscr())

        sends = [c for c in captured if c and c[0] == "send-keys"]
        assert sends, "expected send-keys calls for the exit sequence"
        for c in sends:
            assert c[2] == "%1", (
                f"send-keys must target the claude pane %1, got {c}"
            )
        assert any("/exit" in c for c in sends)

    def test_exit_skipped_when_no_claude_pane(self, monkeypatch):
        # No pane hosts claude (window transitioning) — there is no
        # safe target, so nothing may be sent.
        panes = [
            self._pane("%0", "100", active=True),
            self._pane("%1", "200"),
        ]
        d, captured = self._dash(monkeypatch, panes)
        d._do_exit_all(_make_mock_stdscr())

        assert not [c for c in captured if c and c[0] == "send-keys"], (
            f"no send-keys expected without a claude pane: {captured}"
        )

    def test_ignored_claude_pane_is_never_targeted(self, monkeypatch):
        # The only claude pane is CCM_IGNORE'd — ccm keeps its hands
        # off ignored panes, so the exit is skipped rather than sent
        # to the window's active shell.
        panes = [
            self._pane("%0", "100", active=True),
            self._pane("%1", "200", ignored=True, claude=True),
        ]
        d, captured = self._dash(monkeypatch, panes)
        d._do_exit_all(_make_mock_stdscr())

        assert not [c for c in captured if c and c[0] == "send-keys"], (
            f"ignored claude pane must not receive /exit: {captured}"
        )


# ─── _do_attach auto-start routing ───

class TestDoAttachAutoStart:
    """Attaching to a SHELL project must launch Claude via
    `ccm_window.auto_start_claude` (which resolves a shell-foreground
    pane), not via a raw `send-keys -t <window>` that would type the
    command into whatever pane is active."""

    def test_shell_project_uses_safe_auto_start(self, monkeypatch):
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        d = Dashboard(initial_mode="dashboard")
        d.projects = [
            ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "SHELL", window_id="@1"),
        ]
        d.selected = 0
        started = []
        monkeypatch.setattr("dashboard_actions.auto_start_claude",
                            lambda wt: started.append(wt))
        monkeypatch.setattr("dashboard_actions.reset_window_after_attach",
                            lambda wt: None)
        monkeypatch.setattr("os.path.isdir", lambda p: True)
        monkeypatch.setattr("dashboard_actions.window_still_there", lambda t: True)
        monkeypatch.setattr("dashboard_actions.switch_to", lambda t: True)
        captured = []
        monkeypatch.setattr("dashboard_actions.tmux_cmd",
                            lambda *a, **k: captured.append(a) or "")

        action = d._do_attach(_make_mock_stdscr())

        assert action == "attached"
        assert started == ["0:@1"]
        # The launch command itself must not be sent straight to the
        # window target from the dashboard.
        assert not any(
            c and c[0] == "send-keys" and any("claude" in str(a) for a in c)
            for c in captured
        ), f"launch command bypassed auto_start_claude: {captured}"


    def test_attach_goes_to_the_window_id(self, monkeypatch):
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        import ccm_roles
        d = Dashboard(initial_mode="dashboard")
        d.projects = [ccm_core.Project("other:1", "1", "alpha", "/w/a", "SHELL",
                                       window_id="@4")]
        d.selected = 0
        started, reset, pending = [], [], []
        monkeypatch.setattr(ccm_roles, "pending",
                            lambda t, query=None: pending.append(t) and False)
        monkeypatch.setattr("dashboard_actions.auto_start_claude", started.append)
        monkeypatch.setattr("dashboard_actions._announce_unlaunched", lambda r: None)
        monkeypatch.setattr("dashboard_actions.reset_window_after_attach", reset.append)
        monkeypatch.setattr("dashboard_shared.get_session", lambda: "main")
        monkeypatch.setattr("os.path.isdir", lambda p: True)
        monkeypatch.setattr("dashboard_actions.window_still_there", lambda t: True)
        captured = []
        for where in ("dashboard_actions.tmux_cmd", "dashboard_shared.tmux_cmd",
                      "dashboard_shared.tmux_query"):
            monkeypatch.setattr(where, lambda *a, **k: captured.append(a) or "")
        assert d._do_attach(_make_mock_stdscr()) == "attached"
        # The read is by id; everything that acts names the session too,
        # so a window that left it is not acted on.
        assert pending == ["@4"]
        assert started == reset == ["other:@4"]
        assert captured == [("send-keys", "-t", "other:@4", "-X", "cancel"),
                            ("select-window", "-t", "other:@4"),
                            ("switch-client", "-t", "other")]

    def test_a_row_without_a_window_id_is_not_attached(self, monkeypatch):
        # Its number may be another window's by now.
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        d = Dashboard(initial_mode="dashboard")
        d.projects = [ccm_core.Project("0:1", "1", "alpha", "/w/a", "SHELL")]
        d.selected = 0
        acted, shown = [], []
        monkeypatch.setattr("dashboard_actions.auto_start_claude", acted.append)
        monkeypatch.setattr("dashboard_actions.reset_window_after_attach", acted.append)
        monkeypatch.setattr("dashboard_actions.window_still_there", lambda t: True)
        monkeypatch.setattr(Dashboard, "_show_message",
                            lambda self, s, msg, duration=1: shown.append(msg))
        for where in ("dashboard_actions.tmux_cmd", "dashboard_shared.tmux_cmd",
                      "dashboard_shared.tmux_query"):
            monkeypatch.setattr(where, lambda *a, **k: acted.append(a) or "")
        assert d._do_attach(_make_mock_stdscr()) == ""
        assert acted == []
        assert shown == ["The window could not be identified; refresh and try again"]

    def test_a_switch_that_fails_keeps_the_dashboard_open(self, monkeypatch):
        # Checked, then moved before the select: not "attached".
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        d = Dashboard(initial_mode="dashboard")
        d.projects = [ccm_core.Project("other:1", "1", "alpha", "/w/a", "IDLE",
                                       window_id="@4")]
        d.selected = 0
        shown, captured = [], []
        monkeypatch.setattr("dashboard_actions.reset_window_after_attach", lambda t: None)
        monkeypatch.setattr("dashboard_shared.get_session", lambda: "main")
        monkeypatch.setattr("os.path.isdir", lambda p: True)
        monkeypatch.setattr("dashboard_actions.window_still_there", lambda t: True)
        monkeypatch.setattr(Dashboard, "_show_message",
                            lambda self, s, msg, duration=1: shown.append(msg))
        monkeypatch.setattr("dashboard_actions.tmux_cmd", lambda *a, **k: "")
        monkeypatch.setattr("dashboard_shared.tmux_query",
                            lambda *a, **k: captured.append(a) and None)
        assert d._do_attach(_make_mock_stdscr()) == ""
        assert captured == [("select-window", "-t", "other:@4")]
        assert shown == ["The window has moved; select it again"]

    def test_a_window_that_left_its_session_is_not_attached(self, monkeypatch):
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        d = Dashboard(initial_mode="dashboard")
        d.projects = [ccm_core.Project("other:1", "1", "alpha", "/w/a", "SHELL",
                                       window_id="@4")]
        d.selected = 0
        checked, started, shown = [], [], []
        monkeypatch.setattr("dashboard_actions.window_still_there",
                            lambda t: checked.append(t) and False)
        monkeypatch.setattr("dashboard_actions.auto_start_claude", started.append)
        monkeypatch.setattr(Dashboard, "_show_message",
                            lambda self, s, msg, duration=1: shown.append(msg))
        captured = []
        for where in ("dashboard_actions.tmux_cmd", "dashboard_shared.tmux_cmd",
                      "dashboard_shared.tmux_query"):
            monkeypatch.setattr(where, lambda *a, **k: captured.append(a) or "")
        assert d._do_attach(_make_mock_stdscr()) == ""
        assert checked == ["other:@4"]
        assert captured == [] and started == []
        assert shown == ["The window has moved; select it again"]

    def test_unlaunched_attach_is_announced_on_the_message_line(self, monkeypatch):
        """The popup is gone by the time the user would notice an
        empty shell, so the outcome that needs their hand — nothing
        could be launched — is put on the tmux message line."""
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        import ccm_window
        d = Dashboard(initial_mode="dashboard")
        d.projects = [ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "SHELL", window_id="@1")]
        d.selected = 0
        monkeypatch.setattr("dashboard_actions.auto_start_claude",
                            lambda wt: ccm_window.LaunchResult(ccm_window.UNAVAILABLE))
        monkeypatch.setattr("dashboard_actions.reset_window_after_attach", lambda wt: None)
        monkeypatch.setattr("os.path.isdir", lambda p: True)
        monkeypatch.setattr("dashboard_actions.window_still_there", lambda t: True)
        captured = []
        for where in ("dashboard_actions.tmux_cmd", "dashboard_shared.tmux_cmd",
                      "dashboard_shared.tmux_query"):
            monkeypatch.setattr(where, lambda *a, **k: captured.append(a) or "")
        d._do_attach(_make_mock_stdscr())
        msgs = [c for c in captured if c and c[0] == "display-message"]
        assert len(msgs) == 1 and "not auto-started" in msgs[0][-1]

    @pytest.mark.parametrize("outcome", ["launched", "already-running", "disabled"])
    def test_other_launch_outcomes_are_silent(self, monkeypatch, outcome):
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        import ccm_window
        d = Dashboard(initial_mode="dashboard")
        d.projects = [ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "SHELL", window_id="@1")]
        d.selected = 0
        monkeypatch.setattr("dashboard_actions.auto_start_claude",
                            lambda wt: ccm_window.LaunchResult(outcome))
        monkeypatch.setattr("dashboard_actions.reset_window_after_attach", lambda wt: None)
        monkeypatch.setattr("os.path.isdir", lambda p: True)
        monkeypatch.setattr("dashboard_actions.window_still_there", lambda t: True)
        captured = []
        for where in ("dashboard_actions.tmux_cmd", "dashboard_shared.tmux_cmd",
                      "dashboard_shared.tmux_query"):
            monkeypatch.setattr(where, lambda *a, **k: captured.append(a) or "")
        d._do_attach(_make_mock_stdscr())
        assert not any(c and c[0] == "display-message" for c in captured)


# ─── Interactive handlers: rename / remove / ignore / add / register / search ───
#
# These exercise the representative dialog flows behind the
# dashboard's action keys (n/r/i/a/g//). Every prompt is stubbed via
# Dashboard._prompt, every external effect via dashboard.tmux_cmd or
# the imported cmd_* functions — the assertions pin WHICH command ran
# with WHICH arguments and whether a rebuild was triggered, so a
# regression in the dispatch logic (wrong branch, missing confirm
# gate, lost rebuild) fails loudly.


def _interaction_dash(monkeypatch, projects, prompt_answers=()):
    """Dashboard wired for interaction tests.

    Returns (dashboard, messages, rebuilds, tmux_calls). `_prompt`
    yields `prompt_answers` in order (then None, which every handler
    treats as cancel); `_show_message` and `_trigger_rebuild` record;
    `tmux_cmd` records and returns ""."""
    _stub_dashboard_environment(monkeypatch)
    d = Dashboard(initial_mode="dashboard")
    d.projects = projects
    d.selected = 0
    answers = iter(prompt_answers)
    monkeypatch.setattr(
        Dashboard, "_prompt",
        lambda self, s, text, path_completion=False: next(answers, None))
    messages = []
    monkeypatch.setattr(
        Dashboard, "_show_message",
        lambda self, s, msg, duration=1: messages.append(msg))
    rebuilds = []
    monkeypatch.setattr(
        Dashboard, "_trigger_rebuild",
        lambda self: rebuilds.append("rebuild"))
    tmux_calls = []
    _patch_dashboard(monkeypatch, "tmux_cmd",
                     lambda *a, **k: tmux_calls.append(a) or "")
    return d, messages, rebuilds, tmux_calls


def _one_project(name="alpha", target="0:1", state="IDLE", **kw):
    import ccm_core
    kw.setdefault("window_id", "@" + target.split(":")[1])
    return ccm_core.Project(target, target.split(":")[1], name,
                            f"/tmp/{name}", state, **kw)


class TestDoRename:
    def test_rename_happy_path(self, monkeypatch):
        d, messages, rebuilds, tmux_calls = _interaction_dash(
            monkeypatch, [_one_project()], prompt_answers=["beta-new"])
        d._do_rename(_make_mock_stdscr())

        assert ("set-option", "-wt", "0:@1", "@ccm_project", "beta-new") in tmux_calls
        assert ("rename-window", "-t", "0:@1", "beta-new") in tmux_calls
        assert rebuilds == ["rebuild"]
        assert any("beta-new" in m for m in messages)

    def test_rename_goes_to_the_window_id(self, monkeypatch):
        # Another window may have taken 0:1 since the list was built.
        d, messages, rebuilds, tmux_calls = _interaction_dash(
            monkeypatch, [_one_project(window_id="@4")], prompt_answers=["beta-new"])
        d._do_rename(_make_mock_stdscr())
        assert tmux_calls == [
            ("set-option", "-wt", "0:@4", "@ccm_project", "beta-new"),
            ("rename-window", "-t", "0:@4", "beta-new")]

    def test_rename_of_a_window_without_an_id_touches_nothing(self, monkeypatch):
        d, messages, rebuilds, tmux_calls = _interaction_dash(
            monkeypatch, [_one_project(window_id="")], prompt_answers=["beta-new"])
        d._do_rename(_make_mock_stdscr())
        assert tmux_calls == []
        assert any("could not be identified" in m for m in messages)

    @pytest.mark.parametrize("answer", ["", None])
    def test_rename_cancelled_touches_nothing(self, monkeypatch, answer):
        d, messages, rebuilds, tmux_calls = _interaction_dash(
            monkeypatch, [_one_project()], prompt_answers=[answer])
        d._do_rename(_make_mock_stdscr())

        assert tmux_calls == []
        assert rebuilds == []


class TestDoRemove:
    def _cmds(self, monkeypatch):
        calls = {"unregister": [], "remove": []}
        monkeypatch.setattr(
            "dashboard_actions.cmd_unregister",
            lambda name, window=None: calls["unregister"].append(name))
        monkeypatch.setattr(
            "dashboard_actions.cmd_remove",
            lambda name, window=None: calls["remove"].append(name))
        return calls

    def test_the_picked_row_s_window_is_acted_on(self, monkeypatch):
        # Two sessions each have an "alpha"; the second row is picked.
        seen = []
        monkeypatch.setattr("dashboard_actions.cmd_remove",
                            lambda name, window=None: seen.append((name, window)))
        d, messages, rebuilds, _ = _interaction_dash(
            monkeypatch, [_one_project(target="0:1", window_id="@1"),
                          _one_project(target="1:1", window_id="@6")],
            prompt_answers=["d", "y"])
        d.selected = 1
        d._do_remove(_make_mock_stdscr())
        assert seen == [("alpha", "1:@6")]

    def test_a_window_without_an_id_is_not_acted_on(self, monkeypatch):
        calls = self._cmds(monkeypatch)
        d, messages, rebuilds, _ = _interaction_dash(
            monkeypatch, [_one_project(window_id="")], prompt_answers=["d", "y"])
        d._do_remove(_make_mock_stdscr())
        assert calls == {"unregister": [], "remove": []}
        assert any("could not be identified" in m for m in messages)

    def test_unregister_choice(self, monkeypatch):
        calls = self._cmds(monkeypatch)
        d, messages, rebuilds, _ = _interaction_dash(
            monkeypatch, [_one_project()], prompt_answers=["u"])
        d._do_remove(_make_mock_stdscr())

        assert calls == {"unregister": ["alpha"], "remove": []}
        assert rebuilds == ["rebuild"]

    def test_delete_choice_confirms_then_removes(self, monkeypatch):
        """Delete closes a window and ends its session, so it costs
        one more keypress than unregister, on the single-key route as
        on the menu route."""
        calls = self._cmds(monkeypatch)
        d, messages, rebuilds, _ = _interaction_dash(
            monkeypatch, [_one_project()], prompt_answers=["d", "y"])
        d._do_remove(_make_mock_stdscr())

        assert calls == {"unregister": [], "remove": ["alpha"]}
        assert rebuilds == ["rebuild"]

    @pytest.mark.parametrize("second", ["", "n", "x", None])
    def test_delete_declined_at_confirmation_is_noop(
            self, monkeypatch, second):
        calls = self._cmds(monkeypatch)
        d, messages, rebuilds, _ = _interaction_dash(
            monkeypatch, [_one_project()], prompt_answers=["d", second])
        d._do_remove(_make_mock_stdscr())

        assert calls == {"unregister": [], "remove": []}
        assert rebuilds == []

    def test_unregister_needs_no_second_confirmation(self, monkeypatch):
        """Unregister keeps the window and the session; symmetric
        friction with delete would teach users to confirm blindly."""
        calls = self._cmds(monkeypatch)
        d, messages, rebuilds, _ = _interaction_dash(
            monkeypatch, [_one_project()], prompt_answers=["u", None])
        d._do_remove(_make_mock_stdscr())

        assert calls == {"unregister": ["alpha"], "remove": []}

    @pytest.mark.parametrize("answer", ["", "x", None])
    def test_unconfirmed_choice_is_noop(self, monkeypatch, answer):
        """Anything but u/d — including Esc (None) — must not touch
        the project: remove is destructive and gated on an explicit
        confirmation letter."""
        calls = self._cmds(monkeypatch)
        d, messages, rebuilds, _ = _interaction_dash(
            monkeypatch, [_one_project()], prompt_answers=[answer])
        d._do_remove(_make_mock_stdscr())

        assert calls == {"unregister": [], "remove": []}
        assert rebuilds == []

    def test_command_failure_shows_error_and_skips_rebuild(self, monkeypatch):
        import ccm_core

        def _boom(name, window=None):
            raise ccm_core.CCMError("no such project")
        monkeypatch.setattr("dashboard_actions.cmd_unregister", _boom)
        monkeypatch.setattr("dashboard_actions.cmd_remove", lambda name, window=None: None)

        d, messages, rebuilds, _ = _interaction_dash(
            monkeypatch, [_one_project()], prompt_answers=["u"])
        d._do_remove(_make_mock_stdscr())

        assert any("no such project" in m for m in messages)
        assert rebuilds == []


@pytest.mark.parametrize("route", ["key", "menu"])
class TestDoIgnoreToggle:
    def _invoke(self, dashboard, route):
        if route == "key":
            dashboard._handle_key(ord("i"), _make_mock_stdscr())
        else:
            dashboard._do_menu_removal(_make_mock_stdscr(), "ignore")

    def _cmds(self, monkeypatch):
        calls = {"ignore": [], "unignore": []}
        monkeypatch.setattr("dashboard_actions.cmd_ignore",
                            lambda name, window=None: calls["ignore"].append(name))
        monkeypatch.setattr("dashboard_actions.cmd_unignore",
                            lambda name, window=None: calls["unignore"].append(name))
        return calls

    @pytest.mark.parametrize("answer", ["y", "Y"])
    def test_plain_project_gets_ignored(self, monkeypatch, answer, route):
        calls = self._cmds(monkeypatch)
        d, _, rebuilds, _ = _interaction_dash(
            monkeypatch, [_one_project(ignored_panes=0)],
            prompt_answers=[answer] if route == "key" else ["", answer])
        self._invoke(d, route)

        assert calls == {"ignore": ["alpha"], "unignore": []}
        assert rebuilds == ["rebuild"]

    @pytest.mark.parametrize("answer", ["", "n", None, "yes", "x"],
                             ids=["enter", "n", "escape", "yes", "other"])
    def test_ignore_cancelled(self, monkeypatch, answer, route):
        calls = self._cmds(monkeypatch)
        d, messages, rebuilds, _ = _interaction_dash(
            monkeypatch, [_one_project(ignored_panes=0)],
            prompt_answers=[answer] if route == "key" else ["", answer])
        self._invoke(d, route)
        assert calls == {"ignore": [], "unignore": []}
        assert rebuilds == []
        assert messages == ["Ignore cancelled."]

    def test_ignored_project_gets_unignored(self, monkeypatch, route):
        calls = self._cmds(monkeypatch)
        d, _, rebuilds, _ = _interaction_dash(
            monkeypatch, [_one_project(ignored_panes=1)])
        prompts = []

        def prompt(stdscr, text):
            prompts.append(text)
            assert route == "menu" and len(prompts) == 1
            assert text.startswith("Ignore or unignore which project")
            return ""

        monkeypatch.setattr(d, "_prompt", prompt)
        self._invoke(d, route)

        assert calls == {"ignore": [], "unignore": ["alpha"]}
        assert rebuilds == ["rebuild"]


class TestDoAdd:
    def _cmd_add(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            "dashboard_actions.cmd_add",
            lambda directory, name, create_dir=False:
                calls.append((directory, name, create_dir)))
        return calls

    def test_add_existing_dir_default_name(self, monkeypatch):
        calls = self._cmd_add(monkeypatch)
        monkeypatch.setattr("os.path.isdir", lambda p: True)
        d, _, rebuilds, _ = _interaction_dash(
            monkeypatch, [],
            prompt_answers=["/tmp/existing", ""])  # empty name → basename
        d._do_add(_make_mock_stdscr())

        assert calls == [("/tmp/existing", "existing", False)]
        assert rebuilds == ["rebuild"]

    def test_add_cancelled_at_directory_prompt(self, monkeypatch):
        calls = self._cmd_add(monkeypatch)
        d, _, rebuilds, _ = _interaction_dash(
            monkeypatch, [], prompt_answers=[""])
        d._do_add(_make_mock_stdscr())

        assert calls == []
        assert rebuilds == []

    def test_add_missing_parent_shows_error(self, monkeypatch):
        calls = self._cmd_add(monkeypatch)
        monkeypatch.setattr("os.path.isdir", lambda p: False)
        d, messages, rebuilds, _ = _interaction_dash(
            monkeypatch, [], prompt_answers=["/no/such/parent/child"])
        d._do_add(_make_mock_stdscr())

        assert calls == []
        assert any("Parent does not exist" in m for m in messages)


class TestDoRegister:
    def test_register_untagged_window(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            "dashboard_actions.cmd_register",
            lambda win, name: calls.append((win, name)))
        d, _, rebuilds, _ = _interaction_dash(
            monkeypatch, [], prompt_answers=["free", ""])  # empty name → win
        monkeypatch.setattr(
            "dashboard_actions.tmux_cmd",
            lambda *a, **k: ("0:1\talpha\tproj\n0:2\tfree\t"
                             if a[0] == "list-windows" else ""))
        d._do_register(_make_mock_stdscr())

        assert calls == [("free", "free")]
        assert rebuilds == ["rebuild"]

    def test_no_untagged_windows(self, monkeypatch):
        calls = []
        monkeypatch.setattr("dashboard_actions.cmd_register",
                            lambda win, name: calls.append((win, name)))
        d, messages, rebuilds, _ = _interaction_dash(monkeypatch, [])
        monkeypatch.setattr(
            "dashboard_actions.tmux_cmd",
            lambda *a, **k: ("0:1\talpha\tproj"
                             if a[0] == "list-windows" else ""))
        d._do_register(_make_mock_stdscr())

        assert calls == []
        assert any("No untagged windows" in m for m in messages)


class TestDoSearch:
    def _dash(self, monkeypatch):
        _stub_dashboard_environment(monkeypatch)
        import ccm_core
        d = Dashboard(initial_mode="dashboard")
        d.projects = [
            ccm_core.Project("0:1", "1", "alpha", "/tmp/a", "IDLE"),
            ccm_core.Project("0:2", "2", "beta", "/tmp/b", "IDLE"),
            ccm_core.Project("0:3", "3", "gamma", "/tmp/c", "IDLE"),
        ]
        d.selected = 0
        attached = []
        self.chosen = []
        monkeypatch.setattr(
            Dashboard, "_do_attach",
            lambda self_, s, project=None: (
                self.chosen.append(project.name if project else None),
                attached.append(self_.selected))[1] or "attached")
        return d, attached

    def _keys_changing_rows(self, d, keys, drop):
        """get_wch that, on the first key, drops the named rows from the
        list, as a refresh published while the key was awaited."""
        keys = iter(keys)

        def get_wch():
            if drop:
                d.projects = [p for p in d.projects if p.name not in drop]
                drop.clear()
            return next(keys)
        stdscr = _make_mock_stdscr()
        stdscr.get_wch.side_effect = get_wch
        return stdscr

    def _stdscr(self, keys):
        stdscr = _make_mock_stdscr()
        stdscr.get_wch.side_effect = list(keys)
        return stdscr

    def test_filter_and_enter_attaches_match(self, monkeypatch):
        """Typing 'ga' narrows to gamma; Enter attaches the original
        project index (2), not the position in the filtered list."""
        d, attached = self._dash(monkeypatch)
        action = d._do_search(self._stdscr(["g", "a", "\n"]))

        assert action == "attached"
        assert attached == [2]
        assert d.selected == 2

    def test_typing_in_the_search_keeps_the_dashboard_out_of_idle(self, monkeypatch):
        """Keys read by the search's own loop count as use: typing for 40 s
        (past IDLE_AFTER_SEC) and leaving with Escape keeps the normal pace."""
        import dashboard
        d, attached = self._dash(monkeypatch)
        clock = {"t": 100.0}
        monkeypatch.setattr(dashboard.time, "monotonic", lambda: clock["t"])
        d._last_input = clock["t"]
        keys = iter(["b", "e", "t", "a", "\x1b"])

        def type_slowly(*args):
            clock["t"] += 10
            return next(keys)
        stdscr = _make_mock_stdscr()
        stdscr.get_wch.side_effect = type_slowly
        d._do_search(dashboard._InputClock(stdscr, d._note_input))
        assert clock["t"] - 100.0 > dashboard_refresh.IDLE_AFTER_SEC
        assert d._last_input == clock["t"]
        assert not d._idle()

    def test_the_input_clock_notes_keys_only(self):
        import dashboard
        noted = []
        screen = _make_mock_stdscr()
        screen.getch.side_effect = [-1, 65]
        screen.get_wch.side_effect = [dashboard.curses.error("no input"), "x"]
        clock = dashboard._InputClock(screen, lambda: noted.append(1))
        assert clock.getch() == -1 and noted == []
        assert clock.getch() == 65 and noted == [1]
        with pytest.raises(dashboard.curses.error):
            clock.get_wch()
        assert noted == [1]
        assert clock.get_wch() == "x" and noted == [1, 1]

    def test_enter_with_empty_query_attaches_first(self, monkeypatch):
        d, attached = self._dash(monkeypatch)
        action = d._do_search(self._stdscr(["\n"]))

        assert action == "attached"
        assert attached == [0]

    def test_esc_cancels_without_attaching(self, monkeypatch):
        d, attached = self._dash(monkeypatch)
        action = d._do_search(self._stdscr(["b", "\x1b"]))

        assert action == ""
        assert attached == []
        assert d.selected == 0

    def test_enter_attaches_the_shown_window_after_rows_move(self, monkeypatch):
        import ccm_core
        d, attached = self._dash(monkeypatch)
        d.projects = [ccm_core.Project("s:1", "1", "alpha", "a", "IDLE",
                                       window_id="@1"),
                      ccm_core.Project("s:2", "2", "beta", "b", "IDLE",
                                       window_id="@2")]
        moved = ccm_core.Project("s:3", "3", "alpha", "a", "BUSY",
                                 window_id="@1")
        stdscr = _make_mock_stdscr()
        keys = iter(["\n"])

        def get_wch():
            # While Enter was awaited, alpha's window moved to index 3 and
            # beta's took its old index.
            d.projects = [ccm_core.Project("s:1", "1", "beta", "b", "IDLE",
                                           window_id="@2"), moved]
            return next(keys)
        stdscr.get_wch.side_effect = get_wch
        attach = []
        monkeypatch.setattr(Dashboard, "_do_attach",
                            lambda self_, s, project=None: (
                                attach.append((project, self_.selected)),
                                "attached")[1])
        action = d._do_search(stdscr)

        assert action == "attached"
        assert attach == [(moved, 1)]

    def test_enter_on_a_row_that_went_away_draws_again(self, monkeypatch):
        d, attached = self._dash(monkeypatch)
        from unittest.mock import Mock
        monkeypatch.setattr(d, "_render_search", Mock(wraps=d._render_search))
        action = d._do_search(
            self._keys_changing_rows(d, ["\n", "\n"], {"alpha"}))

        # The first Enter found alpha gone; the second took the new top row.
        assert action == "attached"
        assert d._render_search.call_count == 2
        assert self.chosen == ["beta"]
        assert attached == [0]

    def test_enter_after_every_row_went_away_attaches_nothing(self, monkeypatch):
        d, attached = self._dash(monkeypatch)
        action = d._do_search(self._keys_changing_rows(
            d, ["\n", "\x1b"], {"alpha", "beta", "gamma"}))

        assert action == ""
        assert attached == []

    def test_backspace_narrows_then_widens_filter(self, monkeypatch):
        """'be' would match beta only; deleting back to 'b' keeps beta
        but Enter must still land on the beta row (index 1)."""
        d, attached = self._dash(monkeypatch)
        action = d._do_search(self._stdscr(["b", "e", "\x7f", "\n"]))

        assert action == "attached"
        assert attached == [1]


def _dashboard_source():
    """dashboard.py and the modules its Dashboard is assembled from."""
    import glob, inspect, os
    lib = os.path.dirname(inspect.getsourcefile(dashboard))
    paths = [os.path.join(lib, "dashboard.py")] + sorted(
        glob.glob(os.path.join(lib, "dashboard_*.py")))
    return "\n".join(open(p, encoding="utf-8").read() for p in paths)


def _method_source(name):
    """A Dashboard method's source, from whichever module defines it."""
    import inspect
    method = getattr(Dashboard, name, None)
    if method is None:
        raise AssertionError(f"{name} not found")
    return inspect.getsource(method)


def _list_literal(name, closing_indent):
    """Source text of a list literal, to its closing bracket.

    Matched to the bracket at a known indent rather than the first
    `]` — the first one belongs to `"[↑↓/jk] select"`, and stopping
    there would make this check report every key as missing.
    """
    import re
    m = re.search(rf"{name} = \[(.*?)\n{closing_indent}\]",
                  _dashboard_source(), re.S)
    assert m, f"{name} literal not found"
    return m.group(1)


class TestDoMenuRemoval:
    """The menu route asks for a name because the menu has no
    selection of its own — but the list's selection survives into
    menu mode, so a plain Enter targets it rather than making the
    user retype what the dashboard is already pointing at."""

    def _cmds(self, monkeypatch):
        calls = {"unregister": [], "remove": [], "ignore": []}
        monkeypatch.setattr(
            "dashboard_menu.cmd_unregister",
            lambda name, window=None: calls["unregister"].append(name))
        monkeypatch.setattr(
            "dashboard_menu.cmd_remove",
            lambda name, window=None: calls["remove"].append(name))
        monkeypatch.setattr(
            "dashboard_actions.cmd_ignore",
            lambda name, window=None: calls["ignore"].append(name))
        return calls

    def test_plain_enter_targets_the_selected_project(self, monkeypatch):
        calls = self._cmds(monkeypatch)
        d, _, rebuilds, _ = _interaction_dash(
            monkeypatch, [_one_project()], prompt_answers=[""])
        d._do_menu_removal(_make_mock_stdscr(), "unregister")
        assert calls["unregister"] == ["alpha"]
        assert rebuilds == ["rebuild"]

    def test_escape_cancels_despite_the_default(self, monkeypatch):
        calls = self._cmds(monkeypatch)
        d, _, rebuilds, _ = _interaction_dash(
            monkeypatch, [_one_project()], prompt_answers=[None])
        d._do_menu_removal(_make_mock_stdscr(), "unregister")
        assert calls == {"unregister": [], "remove": [], "ignore": []}
        assert rebuilds == []

    def test_a_typed_name_overrides_the_selection(self, monkeypatch):
        calls = self._cmds(monkeypatch)
        projects = [_one_project(), _one_project("beta", "0:2")]
        d, _, _, _ = _interaction_dash(
            monkeypatch, projects, prompt_answers=["beta"])
        d._do_menu_removal(_make_mock_stdscr(), "unregister")
        assert calls["unregister"] == ["beta"]

    def _windows(self, monkeypatch):
        seen = []
        monkeypatch.setattr("dashboard_menu.cmd_remove",
                            lambda name, window=None: seen.append(window))
        return seen

    def test_the_selected_row_of_a_shared_name_is_acted_on(self, monkeypatch):
        # Two sessions each have an "alpha"; the second row is selected.
        seen = self._windows(monkeypatch)
        projects = [_one_project(), _one_project(target="1:1", window_id="@6")]
        d, _, _, _ = _interaction_dash(monkeypatch, projects, prompt_answers=["", "y"])
        d.selected = 1
        d._do_menu_removal(_make_mock_stdscr(), "delete")
        assert seen == ["1:@6"]

    def _refresh_during_prompt(self, monkeypatch, d, fresh, answers):
        # The refresh thread swaps the list while the prompt is open.
        answers = iter(answers)
        def prompt(self, s, text, path_completion=False):
            self.projects = fresh
            return next(answers, None)
        monkeypatch.setattr(Dashboard, "_prompt", prompt)

    def test_a_row_replaced_while_the_prompt_is_open_is_not_acted_on(self, monkeypatch):
        seen = self._windows(monkeypatch)
        a = _one_project(target="0:1", window_id="@1")
        b = _one_project(target="1:1", window_id="@6")
        d, messages, _, _ = _interaction_dash(monkeypatch, [a, b])
        d.selected = 0
        self._refresh_during_prompt(monkeypatch, d, [b], ["", "y"])
        d._do_menu_removal(_make_mock_stdscr(), "delete")
        assert seen == []
        assert any("select it again" in m for m in messages)

    def test_the_selected_row_is_followed_through_a_refresh(self, monkeypatch):
        seen = self._windows(monkeypatch)
        a = _one_project(target="0:1", window_id="@1")
        b = _one_project(target="1:1", window_id="@6")
        d, _, _, _ = _interaction_dash(monkeypatch, [a, b])
        d.selected = 0
        # Re-sorted, and renumbered: the same window is still @1.
        self._refresh_during_prompt(
            monkeypatch, d, [b, _one_project(target="0:4", window_id="@1")], ["", "y"])
        d._do_menu_removal(_make_mock_stdscr(), "delete")
        assert seen == ["0:@1"]

    def test_a_shared_name_typed_away_from_its_rows_is_refused(self, monkeypatch):
        seen = self._windows(monkeypatch)
        projects = [_one_project("beta", "0:3"), _one_project(),
                    _one_project(target="1:1", window_id="@6")]
        d, messages, _, _ = _interaction_dash(
            monkeypatch, projects, prompt_answers=["alpha", "y"])
        d.selected = 0
        d._do_menu_removal(_make_mock_stdscr(), "delete")
        assert seen == []
        assert any("More than one project is named alpha" in m for m in messages)

    def test_menu_delete_still_confirms(self, monkeypatch):
        """The default fills in the name, not the consent."""
        calls = self._cmds(monkeypatch)
        d, _, _, _ = _interaction_dash(
            monkeypatch, [_one_project()], prompt_answers=["", "y"])
        d._do_menu_removal(_make_mock_stdscr(), "delete")
        assert calls["remove"] == ["alpha"]

    def test_menu_delete_declined_is_noop(self, monkeypatch):
        calls = self._cmds(monkeypatch)
        d, _, rebuilds, _ = _interaction_dash(
            monkeypatch, [_one_project()], prompt_answers=["", "n"])
        d._do_menu_removal(_make_mock_stdscr(), "delete")
        assert calls["remove"] == []
        assert rebuilds == []

    def test_unknown_name_points_at_the_faster_route(self, monkeypatch):
        self._cmds(monkeypatch)
        d, messages, _, _ = _interaction_dash(
            monkeypatch, [_one_project()], prompt_answers=["nosuch"])
        d._do_menu_removal(_make_mock_stdscr(), "unregister")
        assert messages and "press r" in messages[0]


class TestEveryKeyAndOperationIsFindable:
    """What the dashboard can do has to be visible before you press
    anything.

    An operation reachable only behind a key the menu does not mention
    reads as unsupported, so every handled key and operation must be
    offered.
    """

    def test_every_handled_letter_key_is_offered_in_the_help_line(self):
        """Scope: lowercase letter keys, which is what `ord("x")`
        extraction can see. `/`, `?`, arrows and Enter are outside it
        and are asserted onto the help line individually below.
        """
        import re
        handled = set(re.findall(r'ord\("([a-z])"\)',
                                 _method_source("_handle_key")))
        import ccm_menu_help
        handled.update(ccm_menu_help.MENU_KEYS.values())
        # The extraction itself has a failure mode: refactor the key
        # handling into a dispatch table and findall returns nothing,
        # leaving an empty `missing` and a test that checks nothing
        # while staying green. The floor turns that into a failure.
        assert len(handled) >= 10, (
            f"only {len(handled)} letter keys extracted from "
            f"_handle_key — the ord(...) pattern no longer matches how "
            f"keys are handled, so this test has stopped seeing them; "
            f"update the extraction to the new dispatch shape")
        block = (_list_literal("help_items", " " * 12)
                 + "  ".join(Dashboard._HELP_TAIL))
        # A key counts as offered only when a bracket names it: `[r]`
        # alone, a `/`-separated alternative (`[?/m]`), or a two-letter
        # vi pair (`jk` in `[↑↓/jk]`). Substring matching would let
        # `[Enter]` vouch for e, n, t and r; key names longer than a
        # pair stay excluded for the same reason.
        offered = set()
        for inner in re.findall(r"\[([^\]]+)\]", block):
            for alt in inner.split("/"):
                if len(alt) == 1:
                    offered.add(alt)
                elif len(alt) == 2 and alt.isalpha() and alt.islower():
                    offered.update(alt)
        # The undelivered list is discoverable in the on-demand menu;
        # keep the permanent help line at its existing size.
        assert '("Undelivered messages", "spool")' in _method_source("_build_menu")
        offered.add("u")
        missing = handled - offered
        assert not missing, (
            f"keys handled by the dashboard but absent from the help "
            f"line: {sorted(missing)} — a key nobody is told about is "
            f"a feature nobody finds")

    def test_the_non_letter_keys_are_offered_too(self):
        """The letter scan above cannot see these; name them one by
        one so the help line cannot quietly drop them."""
        block = (_list_literal("help_items", " " * 12)
                 + "  ".join(Dashboard._HELP_TAIL))
        for token in ("[↑↓/jk]", "[Enter]", "[/]", "[?/m]"):
            assert token in block, (
                f"help line no longer offers {token}")

    def test_the_menu_offers_the_known_ways_to_stop_managing_a_project(
            self):
        """Adding a project is in the menu; the ways back out have to
        be as well, or removal reads as unsupported.

        An enumeration, not a discovery: if a new way to stop managing
        a project is added, add it here — the test cannot find it on
        its own.
        """
        import re
        block = _list_literal(r"self\.menu_items", " " * 8)
        actions = set(re.findall(r'"([a-z_]+)"\s*\)', block))
        for action in ("add", "unregister", "delete", "ignore"):
            assert action in actions, (
                f"the menu does not offer '{action}' — the menu is where "
                f"a reader learns what ccm can do")


class TestInitialProjectSelection:
    def _open(self, monkeypatch, window="@6", projects=True, failure=None, bg=True):
        from types import SimpleNamespace
        import ccm_core

        _stub_dashboard_environment(monkeypatch)
        d = Dashboard()
        d.running = False
        d.bg_visible = bg
        rows = [ccm_core.Project("other:2", "2", "alpha", "/tmp/a", "PERMIT",
                                 window_id="@4"),
                ccm_core.Project("popup:2", "2", "beta", "/tmp/b", "IDLE",
                                 window_id="@6")]
        self.builds = []

        def build(**kw):
            self.builds.append(kw)
            return rows if projects else []

        _patch_dashboard(monkeypatch, "build_project_list", build)
        _patch_dashboard(monkeypatch, "get_session", lambda: "popup")

        def tmux(*args):
            assert args == ("display-message", "-p", "#{window_id}")
            if failure:
                raise RuntimeError("window query unavailable")
            return window

        _patch_dashboard(monkeypatch, "tmux_cmd", tmux)
        _patch_dashboard(monkeypatch, "log_caught_exception", lambda *a: None)
        for name in ("curs_set", "use_default_colors", "set_escdelay"):
            monkeypatch.setattr(dashboard.curses, name, lambda *a: None)
        monkeypatch.setattr(d, "_init_colors", lambda: None)
        monkeypatch.setattr(dashboard.threading, "Thread",
                            lambda **kw: SimpleNamespace(start=lambda: None))
        monkeypatch.setattr(d, "_fetch_bg_sessions", lambda: [SimpleNamespace()])
        painted = []
        monkeypatch.setattr(d, "_render_current",
                            lambda s, **kw: painted.append(d.selected))
        d.run(_make_mock_stdscr())
        return d, painted

    def test_first_paint_rows_come_from_stored_state_with_pane_details(
            self, monkeypatch):
        self._open(monkeypatch)
        assert self.builds == [{"fast": True, "panes": True}]

    def test_first_paint_selects_opening_project_in_popup(self, monkeypatch):
        d, painted = self._open(monkeypatch)
        assert painted == [1]
        assert d.projects[d.selected].win_target == "popup:2"
        assert d._display_order == ["@4", "@6"]
        assert d._selected_bg_index() is None

    @pytest.mark.parametrize("kwargs", [
        {"window": "@9"}, {"window": ""}, {"projects": False}, {"failure": True},
    ])
    def test_unlisted_or_unreadable_window_falls_back_to_zero(self, monkeypatch, kwargs):
        d, painted = self._open(monkeypatch, **kwargs)
        assert painted == [0]
        assert d.selected == 0

    def test_refresh_keeps_user_selection_and_background_indices(self, monkeypatch):
        d, _ = self._open(monkeypatch)
        d.selected = 0
        d._set_projects_stable(list(reversed(d.projects)))
        assert d.selected == 0
        assert d.projects[d.selected].win_target == "other:2"
        d.selected = len(d.projects)
        d._set_projects_stable(list(reversed(d.projects)))
        assert d._selected_bg_index() == 0


class TestNavigationPreviewHold:
    """A move holds the preview back until the moves settle; only a
    panel that was held back is painted again afterwards."""

    def _run(self, monkeypatch, keys, preview, width=200, rows=3,
             capture=None, synced=True, first_paint_sec=0.0, search=None):
        from types import SimpleNamespace
        import ccm_core

        _stub_dashboard_environment(monkeypatch)
        projects = [ccm_core.Project(f"0:{i}", str(i), f"p{i}", f"projects/p{i}",
                                     "IDLE", window_id=f"@{i}")
                    for i in range(rows)]
        _patch_dashboard(monkeypatch, "build_project_list",
                         lambda **kw: list(projects))
        for name in ("curs_set", "use_default_colors", "set_escdelay"):
            monkeypatch.setattr(dashboard.curses, name, lambda *a: None)
        threads = []
        monkeypatch.setattr(dashboard.threading, "Thread", lambda **kw: (
            threads.append(ccm_core._GLOBAL_OPTIONS),
            SimpleNamespace(start=lambda: None))[1])
        clock = {"t": 1000.0}
        for module in _dashboard_modules():
            if hasattr(module, "time"):
                monkeypatch.setattr(module.time, "monotonic", lambda: clock["t"])
        d = Dashboard(initial_mode="dashboard", start_in_search=search is not None)
        monkeypatch.setattr(d, "_init_colors", lambda: None)
        searched = []
        if search is not None:  # the search's result
            monkeypatch.setattr(d, "_do_search", lambda s: (
                searched.append((list(renders), list(captures))), search)[1])
        d.preview_enabled = preview
        d.preview_position = "right"
        d.initial_load = not synced  # the first full pass has run already
        renders, captures, waited, dirty = [], [], [], []
        real_render, real_current = d.render, d._render_current

        def render(s):
            if not renders:
                clock["t"] += first_paint_sec  # the first paint's own work
            renders.append(d.selected)
            real_render(s)
        monkeypatch.setattr(d, "render", render)
        monkeypatch.setattr(d, "_render_current",
                            lambda s, **kw: (dirty.append(d.data_dirty),
                                             real_current(s, **kw)))
        if capture is None:
            monkeypatch.setattr(d, "_update_preview",
                                lambda p: captures.append(d.selected))
        else:
            monkeypatch.setattr(d, "_resolve_preview_pane", lambda ref: ref)

            def tmux(*args, **kw):
                if args[0] == "capture-pane":
                    captures.append(args[args.index("-t") + 1])
                    return capture
                return ""
            _patch_dashboard(monkeypatch, "tmux_cmd", tmux)
        script = list(keys)
        stdscr = _make_mock_stdscr(width=width)
        wait = {"ms": 50, "nodelay": False}
        stdscr.timeout.side_effect = lambda ms: wait.update(ms=ms, nodelay=False)
        stdscr.nodelay.side_effect = lambda flag: wait.update(nodelay=flag)

        def getch():
            if not script:
                return ord("q")
            key = script.pop(0)
            if callable(key):  # the refresh thread changed rows unseen
                with d.lock:
                    key(d)
                key = -1
            if key == "publish":  # the refresh thread published new rows
                d.data_dirty = True
                key = -1
            elif key == "sync":  # the first full pass published
                d.initial_load = False
                d.data_dirty = True
                key = -1
            if key == -1 and not wait["nodelay"]:
                waited.append(wait["ms"])
                clock["t"] += wait["ms"] / 1000  # waited the whole timeout
            return key

        stdscr.getch.side_effect = getch
        d.run(stdscr)
        return SimpleNamespace(d=d, renders=renders, captures=captures,
                               waited=waited, dirty=dirty, stdscr=stdscr,
                               searched=searched, threads=threads)

    def test_without_a_panel_a_move_is_painted_once(self, monkeypatch):
        r = self._run(monkeypatch, [ord("j"), -1, -1, -1, -1], preview=False)
        assert r.renders == [0, 1]
        assert r.captures == []
        assert r.d._nav_deadline == 0.0

    def test_a_panel_too_narrow_to_show_is_not_painted_again(self, monkeypatch):
        r = self._run(monkeypatch, [ord("j"), -1, -1, -1, -1], preview=True,
                      width=60)
        assert r.renders == [0, 1]
        assert r.captures == []

    def test_a_held_back_panel_comes_back_once_at_the_deadline(self, monkeypatch):
        monkeypatch.setattr(dashboard, "NAV_SETTLE_SEC", 0.07)
        # The first -1 ends the read of queued moves without waiting.
        r = self._run(monkeypatch, [ord("j"), -1, -1, -1, -1], preview=True)
        assert r.renders == [0, 1, 1]
        assert r.captures == [0, 1]
        # The second wait is cut to the deadline instead of a full 50 ms.
        assert r.waited[0] == 50
        assert 20 <= r.waited[1] <= 21  # rounded up to whole milliseconds
        assert r.d._nav_deadline == 0.0

    def test_a_move_that_stays_on_the_same_row_keeps_the_capture(self, monkeypatch):
        r = self._run(monkeypatch, [ord("j"), -1, -1, -1, -1], preview=True,
                      rows=1, capture="hello\n")
        assert r.renders == [0, 0]
        assert r.captures == ["@0"]
        assert r.d._nav_deadline == 0.0

    def test_an_update_and_the_deadline_together_paint_once(self, monkeypatch):
        monkeypatch.setattr(dashboard, "NAV_SETTLE_SEC", 0.07)
        r = self._run(monkeypatch, [ord("j"), -1, -1, "publish", -1, -1],
                      preview=True)
        assert r.renders == [0, 1, 1]
        # The move painted before the update; the deadline's paint took it
        # and repainted the whole screen, as any update does.
        assert r.dirty == [False, False, True]
        assert r.d.data_dirty is False
        assert r.stdscr.redrawwin.call_count == 2

    def test_an_update_drawn_with_a_move_repaints_the_whole_screen(
            self, monkeypatch):
        r = self._run(monkeypatch, [ord("j"), "publish", -1, -1, -1],
                      preview=False)
        # "publish" lands while the queued moves are read, before the
        # move's paint.
        assert r.renders == [0, 1]
        assert r.dirty == [False, True]
        assert r.stdscr.redrawwin.call_count == 2

    def test_a_move_sends_only_what_changed(self, monkeypatch):
        r = self._run(monkeypatch, [ord("j"), -1, -1, -1, -1], preview=True)
        # The first paint, then neither the move nor the preview's return.
        assert r.renders == [0, 1, 1]
        assert r.stdscr.redrawwin.call_count == 1

    def test_any_other_key_repaints_the_whole_screen(self, monkeypatch):
        r = self._run(monkeypatch, [ord("j"), -1, -1, -1, ord("~"), -1],
                      preview=False)
        assert r.renders == [0, 1, 1]
        assert r.stdscr.redrawwin.call_count == 2

    def test_the_first_preview_waits_for_the_first_full_pass(self, monkeypatch):
        r = self._run(monkeypatch, [-1, -1, "sync", -1, -1], preview=True,
                      synced=False)
        # The first paint shows the list only; the pass's paint adds the
        # preview.
        assert r.renders == [0, 0]
        assert r.captures == [0]
        assert r.d._nav_deadline == 0.0

    @staticmethod
    def _close(window):
        return lambda d: d._set_projects_stable(
            [p for p in d.projects if p.window_ref != window])

    def test_enter_waits_for_a_repaint_when_the_selected_window_closed(
            self, monkeypatch):
        attached = []
        monkeypatch.setattr(Dashboard, "_do_attach", lambda self, s, project=None: (
            attached.append(project.window_ref), "")[1])
        r = self._run(monkeypatch, [ord("j"), -1, self._close("@1"), 10, -1, 10],
                      preview=False)
        # The first Enter found the cursor on @2 with @1 still marked; its
        # repaint marked @2, and the second Enter opened it.
        assert attached == ["@2"]
        assert r.renders == [0, 1, 1, 1]

    @pytest.mark.parametrize("key, action", [
        (ord("r"), "_do_remove"), (ord("n"), "_do_rename"),
        (ord("p"), "_do_preview"), (ord("i"), "_do_ignore_toggle")])
    def test_row_keys_wait_for_a_repaint_when_the_selected_window_closed(
            self, monkeypatch, key, action):
        acted = []
        monkeypatch.setattr(Dashboard, action, lambda self, s, project: acted.append(
            project.window_ref))
        self._run(monkeypatch, [ord("j"), -1, self._close("@1"), key, -1, key],
                  preview=False)
        assert acted == ["@2"]

    @pytest.mark.parametrize("search", [None, ""])
    def test_the_refresh_thread_reads_options_live(self, monkeypatch, search):
        import ccm_core
        monkeypatch.setattr(ccm_core, "_GLOBAL_OPTIONS", {"@ccm-preview": "on"})
        r = self._run(monkeypatch, [], preview=True, search=search)
        assert r.threads == [None]

    def test_opening_in_search_paints_nothing_behind_it(self, monkeypatch):
        r = self._run(monkeypatch, [], preview=True, synced=False,
                      search="attached")
        assert r.searched == [([], [])]
        assert r.renders == []
        assert r.captures == []

    def test_leaving_the_search_shows_the_list_before_the_preview(
            self, monkeypatch):
        r = self._run(monkeypatch, [-1, "sync", -1, -1], preview=True,
                      synced=False, search="")
        assert r.searched == [([], [])]
        assert r.renders == [0, 0]
        assert r.captures == [0]
        assert r.d._nav_deadline == 0.0

    def test_leaving_the_search_after_the_first_pass_shows_the_preview(
            self, monkeypatch):
        r = self._run(monkeypatch, [-1, -1], preview=True, search="")
        assert r.searched == [([], [])]
        assert r.renders == [0]
        assert r.captures == [0]
        assert r.d._nav_deadline == 0.0

    def test_a_slow_first_pass_still_brings_the_preview(self, monkeypatch):
        monkeypatch.setattr(dashboard, "FIRST_PREVIEW_WAIT_SEC", 0.12)
        r = self._run(monkeypatch, [-1, -1, -1, -1, -1], preview=True,
                      synced=False)
        assert r.renders == [0, 0]
        assert r.captures == [0]
        # The waits stop at the bound instead of overshooting it.
        assert r.waited[:2] == [50, 50]
        assert 20 <= r.waited[2] <= 21

    def test_a_move_before_the_first_pass_shows_its_preview(self, monkeypatch):
        r = self._run(monkeypatch, [-1, ord("j"), -1, -1, -1, -1], preview=True,
                      synced=False)
        assert r.renders == [0, 1, 1]
        assert r.captures == [1]

    def test_the_first_pass_does_not_cut_a_move_short(self, monkeypatch):
        r = self._run(monkeypatch, [ord("j"), -1, "sync", ord("j"), -1, -1, -1, -1],
                      preview=True, synced=False)
        # Only the row the moves settle on is captured.
        assert r.captures == [2]

    def test_a_slow_first_paint_still_shows_the_list_first(self, monkeypatch):
        r = self._run(monkeypatch, [-1, -1, -1], preview=True, synced=False,
                      first_paint_sec=1.5)
        assert r.renders[0] == 0
        assert r.captures == []  # the bound counts from the list on screen

    def test_an_update_published_during_a_render_is_kept(self, monkeypatch):
        _stub_dashboard_environment(monkeypatch)
        d = Dashboard(initial_mode="dashboard")
        d.projects = []
        d.data_dirty = True
        real_render = d.render

        def render(s):
            assert d.data_dirty is False
            d.data_dirty = True  # the refresh thread published again
            real_render(s)
        monkeypatch.setattr(d, "render", render)
        d._render_current(_make_mock_stdscr())
        assert d.data_dirty is True


class TestFirstPassNotices:
    def _board(self, monkeypatch):
        _stub_dashboard_environment(monkeypatch)
        d = Dashboard(initial_mode="dashboard")
        d.projects = []
        calls = []
        monkeypatch.setattr(d, "_collect_header_notices",
                            lambda projects, session=True: calls.append(session)
                            or ("0", ["note"]))
        return d, calls

    def test_notices_are_collected_once_before_the_first_pass(self, monkeypatch):
        d, calls = self._board(monkeypatch)
        for _ in range(3):
            assert d._header_notices() == ("0", ["note"])
        assert calls == [False]  # no session name shown before the pass

    def test_a_pass_published_meanwhile_wins(self, monkeypatch):
        d, calls = self._board(monkeypatch)
        published = ("0", [])

        def collect(projects, session=True):
            d._header_cache = published  # the pass published while collecting
            return ("0", ["old"])
        monkeypatch.setattr(d, "_collect_header_notices", collect)
        assert d._header_notices() is published

    def test_after_the_first_pass_the_session_is_asked_for(self, monkeypatch):
        d, calls = self._board(monkeypatch)
        d.initial_load = False  # the pass ran but published no notices
        d._header_notices()
        assert calls == [True]

    def test_a_first_pass_failing_meanwhile_keeps_nothing_without_the_name(
            self, monkeypatch):
        d, calls = self._board(monkeypatch)

        def collect(projects, session=True):
            calls.append(session)
            if not session:  # the first pass fails while these are read
                d._header_cache, d.initial_load = None, False
            return ("work" if session else "", ["note"])
        monkeypatch.setattr(d, "_collect_header_notices", collect)
        assert d._header_notices() == ("", ["note"])
        assert d._header_notices() == ("work", ["note"])
        assert calls == [False, True]

    def test_the_collector_asks_for_the_session_only_when_told(self, monkeypatch):
        _stub_dashboard_environment(monkeypatch)
        d = Dashboard(initial_mode="dashboard")
        asked = []
        _patch_dashboard(monkeypatch, "get_session",
                         lambda: asked.append(1) or "work")
        assert d._collect_header_notices([], session=False)[0] == ""
        assert d._collect_header_notices([])[0] == "work"
        assert asked == [1]

    def test_the_first_pass_marks_an_earlier_preview_stale(self, monkeypatch):
        _stub_dashboard_environment(monkeypatch)
        d = Dashboard(initial_mode="dashboard")
        d.preview_enabled = True

        def build(**kw):
            d.running = False
            return []
        _patch_dashboard(monkeypatch, "build_project_list", build)
        for name in ("_fetch_handoff_warnings", "_collect_header_notices"):
            monkeypatch.setattr(d, name, lambda *a, **k: [])
        monkeypatch.setattr(d, "_collect_preview_panes", lambda listing: {"@0": "%2"})
        d._last_preview_target = "@0"  # drawn from %1 before the pass
        d._refresh_loop()
        assert d._preview_pane_cache == {"@0": "%2"}
        assert d._last_preview_target == ""

    def test_a_failed_first_pass_releases_what_waited(self, monkeypatch):
        _stub_dashboard_environment(monkeypatch)
        d = Dashboard(initial_mode="dashboard")

        def build(**kw):
            d.running = False
            raise RuntimeError("tmux went away")
        _patch_dashboard(monkeypatch, "build_project_list", build)
        _patch_dashboard(monkeypatch, "log_caught_exception", lambda *a: None)
        d.data_dirty = False
        d._header_cache = ("", [])  # collected before the pass, no session
        d._refresh_loop()
        assert d.initial_load is False
        assert d.data_dirty is True
        assert d._header_cache is None


class TestPassListingShared:
    """The preview's panes come from the pass's own ps and pane listings."""

    def _dash(self, monkeypatch):
        _stub_dashboard_environment(monkeypatch)
        d = Dashboard(initial_mode="dashboard")
        d.preview_enabled = True
        for name in ("_fetch_handoff_warnings", "_collect_header_notices"):
            monkeypatch.setattr(d, name, lambda *a, **k: [])
        return d

    def test_both_passes_hand_their_listing_to_the_preview(self, monkeypatch):
        d = self._dash(monkeypatch)
        monkeypatch.setattr(dashboard_refresh, "REFRESH_INTERVAL", 0.0)
        monkeypatch.setattr(dashboard_refresh.time, "sleep", lambda *_: None)
        monkeypatch.setattr(d, "_fast_tick", lambda: None)
        monkeypatch.setattr(dashboard_refresh, "log_caught_exception", pytest.fail)
        built, handed = [], []

        def build(**kw):
            built.append(kw["listing"])
            kw["listing"].update(ps_lines=["ps"], panes=[("@1",)])
            if len(built) == 2:
                d.running = False
            return []
        _patch_dashboard(monkeypatch, "build_project_list", build)
        monkeypatch.setattr(d, "_collect_preview_panes",
                            lambda listing: handed.append(listing) or {})
        d.running = True
        d._refresh_loop()
        assert len(handed) == 2
        assert [h is b for h, b in zip(handed, built)] == [True, True]
        assert built[0] is not built[1]

    def test_the_preview_reads_nothing_when_the_pass_listed_panes(
            self, monkeypatch):
        import ccm_core
        d = self._dash(monkeypatch)
        read = []
        _patch_dashboard(monkeypatch, "ps_snapshot",
                         lambda: read.append("ps") or "")
        monkeypatch.setattr(ccm_core, "_build_panes_cache",
                            lambda: read.append("panes") or [])
        listing = {"ps_lines": ["10 1 10 zsh 0:00", "11 10 11 claude 0:00"],
                   "panes": [("@1", "10", "%1", "zsh", "1", "40", "", "")]}
        assert d._collect_preview_panes(listing) == {"@1": "%1"}
        assert read == []

    def test_the_slow_path_fills_the_listing_and_the_fast_path_does_not(
            self, monkeypatch):
        import ccm_core
        monkeypatch.setattr(ccm_core, "tmux_cmd", lambda *a, **k: "")
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "1 0 1 launchd 0:00\n")
        monkeypatch.setattr(ccm_core, "_build_panes_cache", lambda: [])
        windows = "s:1\tp\tprojects/p\tIDLE\t\t0\n"
        for fast, expected in ((False, {"ps_lines": ["1 0 1 launchd 0:00"],
                                        "panes": []}), (True, {})):
            listing = {}
            ccm_core.build_project_list(fast=fast, windows=windows,
                                        listing=listing)
            assert listing == expected


class TestPeriodicRefreshPublish:
    def test_preview_is_marked_stale_with_the_update(self, monkeypatch):
        """A render that takes the update flag must also find the
        preview stale, or it keeps the old capture until the next pass."""
        _stub_dashboard_environment(monkeypatch)
        d = Dashboard(initial_mode="dashboard")
        d.preview_enabled = True
        monkeypatch.setattr(dashboard_refresh, "REFRESH_INTERVAL", 0.0)
        monkeypatch.setattr(dashboard_refresh.time, "sleep", lambda *_: None)
        builds = []

        def build(**kw):
            builds.append(kw)
            if len(builds) == 2:
                d.running = False  # this pass publishes, then the loop ends
                d.data_dirty = False  # a render took the first pass's rows
            return []
        _patch_dashboard(monkeypatch, "build_project_list", build)
        for name in ("_fetch_handoff_warnings", "_collect_header_notices"):
            monkeypatch.setattr(d, name, lambda *a, **k: [])
        monkeypatch.setattr(d, "_collect_preview_panes", lambda listing: {})
        monkeypatch.setattr(d, "_fast_tick", lambda: None)
        seen = []

        class Lock:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                if len(builds) == 2:
                    seen.append((d.data_dirty, d._last_preview_target))
        d.lock = Lock()
        d._last_preview_target = "@1"
        d.running = True
        d._refresh_loop()
        published = [target for dirty, target in seen if dirty]
        assert published
        assert published == [""] * len(published)


class TestIdlePace:
    """A dashboard left open and unused refreshes at a slower pace; the
    first key restores the normal one."""

    def _board(self, monkeypatch, now):
        clock = {"t": now}
        monkeypatch.setattr(dashboard_refresh.time, "monotonic", lambda: clock["t"])
        board = object.__new__(Dashboard)
        board._last_input = now
        return dashboard_refresh, board, clock

    def test_normal_pace_while_in_use(self, monkeypatch):
        refresh, board, clock = self._board(monkeypatch, 1000.0)
        clock["t"] += refresh.IDLE_AFTER_SEC - 1
        assert board._refresh_pace() == (refresh.FAST_TICK_INTERVAL, refresh.REFRESH_INTERVAL)
        assert not board._idle()

    def test_slower_pace_once_unused(self, monkeypatch):
        refresh, board, clock = self._board(monkeypatch, 1000.0)
        clock["t"] += refresh.IDLE_AFTER_SEC + 1
        assert board._refresh_pace() == (refresh.IDLE_FAST_TICK_INTERVAL,
                                         refresh.IDLE_REFRESH_INTERVAL)
        board._last_input = clock["t"]                   # a key
        assert board._refresh_pace() == (refresh.FAST_TICK_INTERVAL, refresh.REFRESH_INTERVAL)

    def test_the_slow_pace_is_still_quick_to_show_a_pushed_state(self):
        import dashboard
        assert dashboard_refresh.IDLE_FAST_TICK_INTERVAL <= 1.0
        assert dashboard.IDLE_KEY_WAIT_MS <= 500


class TestOpenOptions:
    """The options read before the first paint come from one tmux call."""

    def _main(self, monkeypatch, tmp_path, fail=False):
        from types import SimpleNamespace
        import ccm_core
        monkeypatch.setattr(dashboard.sys, "argv", ["dashboard.py"])
        monkeypatch.setattr(dashboard, "acquire_pidfile",
                            lambda name: str(tmp_path / name))
        calls = []

        def query(*args):
            calls.append(args)
            return f"\n{ccm_core._OPTION_SEP}\n".join(
                "on" if n == "@ccm-preview" else ""
                for n in dashboard.OPEN_OPTIONS)
        monkeypatch.setattr(ccm_core, "tmux_query", query)
        seen = []

        def construct(**kw):
            seen.append(ccm_core._prefetched_option(
                ("show-option", "-gqv", "@ccm-preview")))
            return SimpleNamespace(run=None)
        monkeypatch.setattr(dashboard, "Dashboard", construct)

        def wrapper(run):
            if fail:
                raise RuntimeError("boom")
        monkeypatch.setattr(dashboard.curses, "wrapper", wrapper)
        monkeypatch.setattr(dashboard, "CCM_TMP_DIR", str(tmp_path))
        return calls, seen

    def test_main_reads_the_open_options_at_once(self, monkeypatch, tmp_path):
        import ccm_core
        calls, seen = self._main(monkeypatch, tmp_path)
        dashboard.main()
        assert len(calls) == 1
        assert seen == ["on"]
        assert ccm_core._GLOBAL_OPTIONS is None

    def test_a_failed_dashboard_leaves_nothing_prefetched(
            self, monkeypatch, tmp_path):
        import ccm_core
        self._main(monkeypatch, tmp_path, fail=True)
        with pytest.raises(RuntimeError):
            dashboard.main()
        assert ccm_core._GLOBAL_OPTIONS is None

    def test_the_reads_before_the_first_paint_come_from_that_call(
            self, monkeypatch):
        import subprocess
        import ccm_canaries
        import ccm_core
        import ccm_render

        def query(*args):  # answers the names actually asked for
            names = [args[i + 1] for i, a in enumerate(args) if a == "-gqv"]
            return f"\n{ccm_core._OPTION_SEP}\n".join("" for _ in names)
        monkeypatch.setattr(ccm_core, "tmux_query", query)
        live = []
        monkeypatch.setattr(ccm_core.subprocess, "run", lambda argv, **kw: (
            live.append(argv[1:]),
            subprocess.CompletedProcess(argv, 0, b"", b""))[1])
        monkeypatch.setattr(dashboard, "hooks_configured", lambda: True)
        monkeypatch.delenv("CCM_MOCK_STATE", raising=False)
        ccm_core.prefetch_global_options(dashboard.OPEN_OPTIONS)
        try:
            Dashboard(initial_mode="dashboard")
            ccm_core._force_mock_state()
            ccm_canaries.hook_silence_enabled()
            ccm_render._resolve_ambiguous_width()
        finally:
            ccm_core.clear_global_options()
        assert [a for a in live if a[0] == "show-option"] == []
