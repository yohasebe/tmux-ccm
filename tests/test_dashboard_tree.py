"""The dashboard's tree view, through the names its own module looks up."""

import curses
import threading
from types import SimpleNamespace

import pytest

import dashboard
import dashboard_shared
import dashboard_tree


def _tmux(responses, calls):
    def run(*args, **kwargs):
        calls.append(args)
        for prefix, out in responses:
            if args[:len(prefix)] == prefix:
                return out
        return ""
    return run


def _patch_tmux(monkeypatch, fn):
    # The tree's own calls and the shared switch both go to `fn`.
    monkeypatch.setattr(dashboard_tree, "tmux_cmd", fn)
    monkeypatch.setattr(dashboard_shared, "tmux_cmd", fn)
    monkeypatch.setattr(dashboard_shared, "tmux_query", fn)


@pytest.fixture
def board(monkeypatch):
    monkeypatch.setattr(curses, "color_pair", lambda n: n * 256)
    monkeypatch.setattr(dashboard_tree, "get_session", lambda: "main")
    monkeypatch.setattr(dashboard_shared, "get_session", lambda: "main")
    monkeypatch.setattr(dashboard_tree, "window_still_there", lambda t: True)
    d = object.__new__(dashboard.Dashboard)
    d.lock = threading.Lock()
    d.projects = [SimpleNamespace(win_target="main:1", window_id="@1",
                                  window_ref="@1", state="IDLE",
                                  name="alpha", branch="dev", ports="3000")]
    d.mode = "tree"
    d._before_switch = lambda: None
    return d


TMUX = [
    (("list-sessions",), "main\nother"),
    (("display-message", "-p", "#{window_id}"), "@1"),
    (("list-windows", "-t", "main"), "1\talpha\talpha\t/w/alpha\t@1\n2\tscratch\t\t\t@2"),
    (("list-windows", "-t", "other"), "0\tlogs\t\t\t@3"),
    (("display-message", "-t", "main:@2"), "/w/scratch"),
    (("display-message", "-t", "other:@3"), "/w/logs"),
    (("list-panes", "-t", "main:@1"), "%1\t/w/alpha\t80x24\n%2\t/w/alpha\t80x10"),
]


def test_the_tree_lists_sessions_windows_and_split_panes(board, monkeypatch):
    calls = []
    _patch_tmux(monkeypatch, _tmux(TMUX, calls))
    board._build_tree()
    texts = [text for _, text, _, _ in board.tree_lines]
    assert texts[0] == "├── main ◀"
    assert texts[1].startswith("│   ├── ")
    assert "alpha (dev) [:3000] /w/alpha ◀" in texts[1]
    assert texts[2].endswith("%1 (80x24) /w/alpha")
    assert texts[3].endswith("%2 (80x10) /w/alpha")
    assert texts[4] == "│   └── scratch /w/scratch"
    assert texts[5] == "└── other"
    assert texts[6] == "    └── logs /w/logs"
    targets = [board.tree_lines[i][3] for i in board.tree_selectable]
    assert targets == ["main:@1", "main:@2", "other:@3"]
    project_attr = board.tree_lines[1][2]
    assert project_attr == dashboard_tree.STATE_COLOR_PAIR["IDLE"] * 256


def test_enter_on_a_window_switches_to_it(board, monkeypatch):
    calls = []
    _patch_tmux(monkeypatch, _tmux(TMUX, calls))
    board._build_tree()
    calls.clear()
    reset = []
    monkeypatch.setattr(dashboard_tree, "reset_window_after_attach", reset.append)
    board.tree_selected = 2                       # other:0
    assert board._handle_tree_key(10, None) == "attached"
    assert reset == ["other:@3"]
    assert ("switch-client", "-t", "other") in calls
    assert ("select-window", "-t", "other:@3") in calls


def test_enter_on_a_shell_project_starts_claude_through_the_safe_path(
        board, monkeypatch):
    calls, started = [], []
    _patch_tmux(monkeypatch, _tmux(TMUX, calls))
    board._build_tree()
    board.projects[0].state = "SHELL"
    monkeypatch.setattr(dashboard_tree, "reset_window_after_attach", lambda wt: None)
    monkeypatch.setattr(dashboard_tree, "auto_start_claude",
                        lambda wt: started.append(wt))
    monkeypatch.setattr(dashboard_tree, "_announce_unlaunched", lambda r: None)
    board.tree_selected = 0
    assert board._handle_tree_key(10, None) == "attached"
    assert started == ["main:@1"]
    assert ("switch-client", "-t", "main") not in calls


def test_a_window_that_left_its_session_is_not_attached(board, monkeypatch):
    calls, shown, started = [], [], []
    _patch_tmux(monkeypatch, _tmux(TMUX, calls))
    board._build_tree()
    board.projects[0].state = "SHELL"
    calls.clear()
    monkeypatch.setattr(dashboard_tree, "window_still_there", lambda t: False)
    monkeypatch.setattr(dashboard_tree, "auto_start_claude", started.append)
    monkeypatch.setattr(dashboard_tree, "reset_window_after_attach", started.append)
    monkeypatch.setattr(dashboard.Dashboard, "_show_message",
                        lambda self, s, msg, duration=1: shown.append(msg))
    board.tree_selected = 0
    assert board._handle_tree_key(10, None) == ""
    assert calls == [] and started == []
    assert shown == [dashboard_shared.MOVED_MESSAGE]


def test_a_failed_switch_keeps_the_tree_open(board, monkeypatch):
    calls, shown = [], []
    _patch_tmux(monkeypatch, _tmux(TMUX, calls))
    board._build_tree()
    monkeypatch.setattr(dashboard_tree, "reset_window_after_attach", lambda wt: None)
    monkeypatch.setattr(dashboard_tree, "switch_to", lambda wt: False)
    monkeypatch.setattr(dashboard.Dashboard, "_show_message",
                        lambda self, s, msg, duration=1: shown.append(msg))
    board.tree_selected = 2
    assert board._handle_tree_key(10, None) != "attached"
    assert shown == [dashboard_shared.MOVED_MESSAGE]


def test_a_renumbered_window_keeps_its_project(board, monkeypatch):
    # The project list saw alpha (@1) at main:1; it is at main:4 now,
    # and another window took number 1.
    tmux = [(("list-windows", "-t", "main"),
             "1\tnew\t\t\t@7\n4\talpha\talpha\t/w/alpha\t@1")] + TMUX
    _patch_tmux(monkeypatch, _tmux(tmux, []))
    board._build_tree()
    texts = [text for _, text, _, _ in board.tree_lines]
    assert "alpha" not in texts[1]
    assert "alpha (dev)" in texts[2]


@pytest.mark.parametrize("key, expected_selected", [
    (curses.KEY_DOWN, 1), (ord("j"), 1), (curses.KEY_UP, 2), (ord("k"), 2),
])
def test_arrow_keys_wrap_around(board, monkeypatch, key, expected_selected):
    _patch_tmux(monkeypatch, _tmux(TMUX, []))
    board._build_tree()
    board._handle_tree_key(key, None)
    assert board.tree_selected == expected_selected


def test_d_returns_to_the_dashboard_and_q_quits(board):
    board.tree_lines, board.tree_selectable, board.tree_selected = [], [], 0
    assert board._handle_tree_key(ord("d"), None) == ""
    assert board.mode == "dashboard"
    assert board._handle_tree_key(ord("q"), None) == "quit"


def test_enter_leaves_copy_mode_and_resets_before_switching(board, monkeypatch):
    calls, order = [], []
    _patch_tmux(monkeypatch, _tmux(TMUX, calls))
    board._build_tree()
    calls.clear()

    def tmux(*args, **kwargs):
        order.append(("tmux",) + args)
        return ""
    _patch_tmux(monkeypatch, tmux)
    monkeypatch.setattr(dashboard_tree, "reset_window_after_attach",
                        lambda wt: order.append(("reset", wt)))
    board._before_switch = lambda: order.append(("before-switch",))
    board.tree_selected = 2                       # other:0
    board._handle_tree_key(10, None)
    assert order == [
        ("tmux", "send-keys", "-t", "other:@3", "-X", "cancel"),
        ("reset", "other:@3"),
        ("before-switch",),
        ("tmux", "select-window", "-t", "other:@3"),
        ("tmux", "switch-client", "-t", "other"),
    ]


def test_a_shell_project_that_could_not_start_says_so(board, monkeypatch):
    import ccm_window
    import dashboard_shared
    calls, said = [], []
    _patch_tmux(monkeypatch, _tmux(TMUX, calls))
    board._build_tree()
    board.projects[0].state = "SHELL"
    monkeypatch.setattr(dashboard_tree, "reset_window_after_attach", lambda wt: None)
    monkeypatch.setattr(dashboard_tree, "auto_start_claude",
                        lambda wt: ccm_window.LaunchResult(ccm_window.UNAVAILABLE))
    monkeypatch.setattr(dashboard_shared, "tmux_cmd",
                        lambda *a, **k: said.append(a) or "")
    board.tree_selected = 0
    board._handle_tree_key(10, None)
    msgs = [a for a in said if a[0] == "display-message"]
    assert len(msgs) == 1
    assert "not auto-started" in msgs[0][-1]


class _Screen:
    def __init__(self, height, width):
        self.size, self.writes = (height, width), []

    def erase(self):
        pass

    def refresh(self):
        pass

    def getmaxyx(self):
        return self.size

    def addstr(self, y, x, text, attr=0):
        self.writes.append((y, x, text, attr))


def _lines(n):
    return [(1, f"window {i}", 7, f"s:{i}") for i in range(n)]


def test_a_small_terminal_shows_only_its_size(board):
    screen = _Screen(5, 30)
    board.tree_lines, board.tree_selectable, board.tree_selected = _lines(3), [0], 0
    board._render_tree(screen)
    assert screen.writes == [(0, 0, "Terminal too small (30x5)", 0)]


def test_the_selected_line_is_marked_and_scrolled_into_view(board, monkeypatch):
    written = []
    monkeypatch.setattr(dashboard.Dashboard, "_addstr",
                        lambda self, scr, y, x, text, attr=0:
                        written.append((y, x, text, attr)))
    screen = _Screen(12, 80)                      # rows 1..10 hold lines
    board.tree_lines = _lines(30)
    board.tree_selectable = list(range(30))
    board.tree_selected = 25
    board._render_tree(screen)
    rows = {y: (text, attr) for y, x, text, attr in written if x == 2 and y > 0}
    assert rows[10] == ("window 25", 7 | curses.A_BOLD)
    assert rows[1] == ("window 16", 7)
    assert (10, 0, "▶ ", curses.A_BOLD) in written
    assert max(rows) == 10


class TestWindowStillThere:
    def _listed(self, monkeypatch, out):
        seen = []
        monkeypatch.setattr(dashboard_shared, "tmux_query",
                            lambda *a: seen.append(a) or out)
        return seen

    def test_a_window_of_the_session(self, monkeypatch):
        seen = self._listed(monkeypatch, "@1\t0\n@4\t2")
        assert dashboard_shared.window_still_there("main:@4")
        assert seen == [("list-windows", "-t", "main", "-F",
                         "#{window_id}\t#{window_index}")]

    def test_a_window_moved_elsewhere(self, monkeypatch):
        self._listed(monkeypatch, "@1\t0\n@5\t4")
        assert not dashboard_shared.window_still_there("main:@4")

    def test_an_unreadable_session(self, monkeypatch):
        self._listed(monkeypatch, None)
        assert not dashboard_shared.window_still_there("main:@4")

    def test_the_target_names_the_window_by_id(self):
        p = SimpleNamespace(win_target="main:2", window_id="@4")
        assert dashboard_shared.attach_target(p) == "main:@4"
        # Without an id there is nothing safe to name: the number may
        # be another window's by now.
        p.window_id = ""
        assert dashboard_shared.attach_target(p) is None


def test_the_cli_tree_keeps_a_renumbered_window_s_project(monkeypatch, capsys):
    import ccm_core
    import ccm_render
    # The project list saw alpha (@1) at main:1; by the window listing it
    # is at main:4 and another window took number 1.
    alpha = ccm_core.Project("main:1", "1", "alpha", "/w/alpha", "IDLE",
                             window_id="@1")
    monkeypatch.setattr(ccm_core, "build_project_list", lambda fast=False: [alpha])
    monkeypatch.setattr(ccm_core, "get_session", lambda: "main")
    replies = {"list-sessions": "main",
               "list-windows": "1\tnew\t\t/w/new\t@7\n4\talpha\talpha\t/w/alpha\t@1"}
    monkeypatch.setattr(ccm_core, "tmux_cmd", lambda *a, **k: replies.get(a[0], ""))
    ccm_render.print_tree()
    lines = capsys.readouterr().out.splitlines()
    assert "alpha" not in lines[1]
    assert "alpha" in lines[2] and "●" in lines[2]


class TestSwitchTo:
    def _run(self, monkeypatch, replies):
        seen = []
        monkeypatch.setattr(dashboard_shared, "get_session", lambda: "main")
        monkeypatch.setattr(dashboard_shared, "tmux_query",
                            lambda *a: seen.append(a) or replies.get(a[0]))
        return seen

    def test_a_window_gone_from_the_session_moves_nothing(self, monkeypatch):
        seen = self._run(monkeypatch, {})
        assert not dashboard_shared.switch_to("other:@4")
        assert seen == [("select-window", "-t", "other:@4")]

    def test_selected_then_switched(self, monkeypatch):
        seen = self._run(monkeypatch, {"select-window": "", "switch-client": ""})
        assert dashboard_shared.switch_to("other:@4")
        assert seen == [("select-window", "-t", "other:@4"),
                        ("switch-client", "-t", "other")]

    def test_a_refused_switch_is_a_failure(self, monkeypatch):
        self._run(monkeypatch, {"select-window": ""})
        assert not dashboard_shared.switch_to("other:@4")

    def test_the_current_session_needs_no_switch(self, monkeypatch):
        seen = self._run(monkeypatch, {"select-window": ""})
        assert dashboard_shared.switch_to("main:@4")
        assert seen == [("select-window", "-t", "main:@4")]


def test_a_window_without_an_id_is_not_selectable(board, monkeypatch):
    # Listed, but Enter on it does nothing: its number may be another
    # window's by the time Enter is pressed.
    listing = [(k, "1\talpha\talpha\t/w/alpha\t@1\n2\tscratch\t\t/w/s\t")
               if k == ("list-windows", "-t", "main") else (k, v) for k, v in TMUX]
    calls = []
    _patch_tmux(monkeypatch, _tmux(listing, calls))
    board._build_tree()
    scratch = next(line for line in board.tree_lines if "scratch" in line[1])
    assert scratch[3] is None
    alpha = next(line for line in board.tree_lines if "alpha" in line[1])
    assert alpha[3] == "main:@1"
