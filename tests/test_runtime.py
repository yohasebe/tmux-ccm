"""Tests for ccm_runtime — autosave + idle auto-exit + window-name
update helpers. The silent-NameError class of bug (caught by
`log_caught_exception` in production) makes these paths easy to
break without anyone noticing, so the regression coverage here
focuses on `actually called the underlying function` rather than
just `did not raise`."""

import json
import os
from unittest.mock import patch, MagicMock

import pytest

import ccm_runtime
import ccm_core
import ccm_snapshot


@pytest.fixture(autouse=True)
def ordinary_roles(monkeypatch):
    monkeypatch.setattr(ccm_core, "tmux_query", lambda *a, **kw: "")


# The check itself, for the tests about it: the fixture below replaces
# the module's name for every other test.
_idle_confirmed = ccm_runtime._idle_confirmed


@pytest.fixture(autouse=True)
def idle_confirmed(monkeypatch):
    """The window's own detection, made just before an exit, agrees
    that it is idle."""
    monkeypatch.setattr(ccm_runtime, "_idle_confirmed", lambda *a, **kw: True)


class TestUpdateWindowNames:
    """`update_window_names` rewrites tmux window names to carry the
    current state icon. Regression coverage for the same-directory
    dedup interaction: `build_project_list` drops every window after
    the first that shares a canonical directory (`seen_dirs`), so the
    second window is absent from `projects`. Its state is
    inherited from the same-dir sibling that IS tracked, and a window
    with no state source at all is skipped rather than stamped with a
    wrong icon."""

    def _project(self, win_target, name, directory, state):
        return ccm_core.Project(
            win_target=win_target,
            win_idx=win_target.split(":")[1],
            name=name,
            directory=directory,
            state=state,
            window_id="@" + win_target.split(":")[1],
        )

    def _run(self, projects, listing):
        """Run update_window_names with a stubbed list-windows;
        return the list of rename-window call tuples."""
        renames = []

        def fake_tmux(*args):
            if args[0] == "list-windows":
                return listing
            if args[0] == "rename-window":
                renames.append(args)
            return ""

        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux):
            ccm_runtime.update_window_names(projects)
        return renames

    def test_renames_stale_name_to_state_icon(self):
        projects = [self._project("main:1", "demo", "/tmp/demo", "BUSY")]
        listing = "@1\tdemo\told-name\t/tmp/demo"
        renames = self._run(projects, listing)
        assert renames == [("rename-window", "-t", "@1", "◉ demo")]

    def test_noop_when_name_already_matches(self):
        projects = [self._project("main:1", "demo", "/tmp/demo", "IDLE")]
        listing = "@1\tdemo\t● demo\t/tmp/demo"
        assert self._run(projects, listing) == []

    def test_same_dir_second_window_inherits_sibling_state(self):
        """The core regression: only the first same-dir window is in
        `projects` (seen_dirs dedup), but the second window must NOT
        be rewritten to the IDLE icon — it mirrors the sibling's
        state instead."""
        projects = [self._project("main:1", "demo", "/tmp/shared", "BUSY")]
        listing = (
            "@1\tdemo\t◉ demo\t/tmp/shared\n"
            "@2\tdemo2\t● demo2\t/tmp/shared"
        )
        renames = self._run(projects, listing)
        assert renames == [
            ("rename-window", "-t", "@2", "◉ demo2")
        ], (
            "second same-dir window must inherit the tracked sibling's "
            "state, not be overwritten with the IDLE icon"
        )

    def test_same_dir_symlinked_paths_match(self):
        """The @ccm_dir tag and the project dir may differ textually
        (symlinked path); canonical_dir must align them the same way
        build_project_list's dedup key does."""
        projects = [self._project("main:1", "demo", "/tmp/shared", "PERMIT")]
        # /tmp vs /private/tmp style divergence (macOS /tmp symlink)
        import os
        linked = os.path.realpath("/tmp/shared")
        listing = (
            f"@1\tdemo\t⚠ demo\t/tmp/shared\n"
            f"@2\tdemo2\t● demo2\t{linked}"
        )
        renames = self._run(projects, listing)
        assert renames == [("rename-window", "-t", "@2", "⚠ demo2")]

    def test_untracked_window_without_sibling_is_skipped(self):
        """A tagged window absent from `projects` with no same-dir
        sibling (e.g. tagged mid-cycle) keeps its current name rather
        than being stamped with a wrong IDLE icon; the next poll
        picks it up."""
        projects = [self._project("main:1", "demo", "/tmp/demo", "IDLE")]
        listing = (
            "@1\tdemo\t● demo\t/tmp/demo\n"
            "@2\tfresh\tfresh\t/tmp/elsewhere"
        )
        assert self._run(projects, listing) == []

    def test_untracked_window_with_empty_dir_is_skipped(self):
        """No @ccm_dir tag → no dir fallback possible → skip."""
        projects = [self._project("main:1", "demo", "/tmp/demo", "IDLE")]
        listing = "@2\tghost\t● ghost\t"
        assert self._run(projects, listing) == []


    def test_a_renumbered_window_gets_its_own_state(self):
        # Built when `one` was at main:1 and `two` at main:2; since then
        # they swapped numbers, which the ids do not show.
        # No directories, so no same-directory fallback can stand in.
        projects = [self._project("main:1", "one", "", "BUSY"),
                    self._project("main:2", "two", "", "IDLE")]
        listing = "@2\ttwo\ttwo\t\n@1\tone\tone\t"
        renames = self._run(projects, listing)
        assert sorted(renames) == [("rename-window", "-t", "@1", "◉ one"),
                                   ("rename-window", "-t", "@2", "● two")]


class TestForceAutosave:
    """`_force_autosave` is called from `auto_exit_idle` after
    closing an idle window, so it must persist the snapshot or the
    user loses the project on the next `ccm start _autosave`."""

    @patch("ccm_snapshot.cmd_snapshot_save")
    def test_calls_snapshot_save(self, mock_save):
        ccm_runtime._force_autosave()
        mock_save.assert_called_once_with("_autosave", quiet=True)

    @patch("ccm_core.log_caught_exception")
    @patch("ccm_snapshot.cmd_snapshot_save", side_effect=OSError("disk full"))
    def test_swallows_exception_and_logs(self, mock_save, mock_log):
        # Best-effort path: must not propagate, but must record.
        ccm_runtime._force_autosave()
        mock_log.assert_called_once_with("_force_autosave")


class TestPeriodicAutosave:
    """`periodic_autosave` runs every poll cycle (every ~2 s via
    `inject_status`). It must (a) be cheap to call repeatedly, (b)
    actually persist when 120 s have elapsed, (c) leave a stale
    snapshot alone when no projects exist."""

    @pytest.fixture(autouse=True)
    def no_socket(self, monkeypatch):
        monkeypatch.setattr(ccm_core, "tmux_socket", lambda: None)

    @patch("ccm_core.tmux_cmd", return_value="")
    @patch("ccm_snapshot.save_outcome")
    def test_no_projects_skips_save(self, mock_save, mock_tmux, tmp_path, monkeypatch):
        monkeypatch.setattr(ccm_core, "CCM_TMP_DIR", str(tmp_path))
        ccm_runtime.periodic_autosave()
        mock_save.assert_not_called()

    @patch("ccm_core.tmux_cmd", return_value="proj1\nproj2\n")
    @patch("ccm_snapshot.save_outcome")
    def test_with_projects_and_no_marker_saves(self, mock_save, mock_tmux, tmp_path, monkeypatch):
        # Fresh marker file (last_save=0) → 120 s threshold passed → save.
        monkeypatch.setattr(ccm_core, "CCM_TMP_DIR", str(tmp_path))
        ccm_runtime.periodic_autosave()
        mock_save.assert_called_once_with("_autosave")
        marker = os.path.join(tmp_path, "autosave-time")
        assert os.path.exists(marker)

    @patch("ccm_core.tmux_cmd", return_value="proj1\n")
    @patch("ccm_snapshot.save_outcome")
    def test_recent_marker_skips_save(self, mock_save, mock_tmux, tmp_path, monkeypatch):
        import time
        monkeypatch.setattr(ccm_core, "CCM_TMP_DIR", str(tmp_path))
        marker = os.path.join(tmp_path, "autosave-time")
        with open(marker, "w") as f:
            f.write(str(int(time.time())))  # just-saved marker
        ccm_runtime.periodic_autosave()
        mock_save.assert_not_called()

    @patch("ccm_core.tmux_cmd", return_value="proj1\n")
    @patch("ccm_snapshot.save_outcome", return_value="elsewhere")
    def test_each_server_keeps_its_own_time(
        self, mock_save, mock_tmux, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(ccm_core, "CCM_TMP_DIR", str(tmp_path))
        monkeypatch.setattr(ccm_core, "tmux_socket", lambda: "/sockets/b")
        ccm_runtime.periodic_autosave()
        ccm_runtime.periodic_autosave()
        assert mock_save.call_count == 1
        monkeypatch.setattr(ccm_core, "tmux_socket", lambda: "/sockets/a")
        ccm_runtime.periodic_autosave()
        assert mock_save.call_count == 2

    @patch("ccm_core.log_caught_exception")
    @patch("ccm_core.tmux_cmd", return_value="proj1\n")
    @patch("ccm_snapshot.save_outcome", side_effect=OSError("disk full"))
    def test_save_failure_logs_silently(
        self, mock_save, mock_tmux, mock_log, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(ccm_core, "CCM_TMP_DIR", str(tmp_path))
        ccm_runtime.periodic_autosave()
        mock_log.assert_called_once_with("periodic_autosave")


class TestAutoExitIdle:
    """`auto_exit_idle` walks ccm windows past the idle timeout, sends
    `/exit` to Claude, then `clear` to wipe the screen for the next
    attach.

    Two safety properties are pinned here:

      1. `clear` must only be sent after `/exit` has completed. On
         long sessions Claude's shutdown can exceed the 0.5 s wait
         window; sending `clear` while Claude is still foreground
         delivers literal text into its input box and submits it as
         an unintended user prompt.
      2. Every keystroke must be addressed to the Claude pane
         directly, not to the window's active pane. If the user
         split off a shell pane and left focus on it, `send-keys`
         to the window-level target lands the Escape + `/exit` +
         Enter sequence in the shell. In emacs mode that becomes
         `Meta-/` (no-op completion) followed by the literal
         characters `exit` plus Enter, silently killing the user's
         shell pane some hours after they last touched it.

    Coverage:
      - Happy path: shell foreground (`zsh`) → `clear` IS sent.
      - Race path:  Claude still alive (`claude`) → `clear` skipped.
      - Failure path: tmux query returns "" → `clear` skipped.
      - Pane targeting: keystrokes go to the Claude pane, even when
        a non-Claude pane is active in the window.
      - Defensive skip: no Claude pane in window → nothing fires.
    """

    # `list-panes -F "#{pane_index}\t#{pane_pid}"` output for a
    # single-pane window with the Claude pane at index 0 hosting
    # a shell whose child is `claude`. Format: `<idx>\t<pane_pid>`.
    DEFAULT_PANES_LISTING = "0\t1000"

    # Stands in for the session id ccm caches on the window.
    SESSION_ID = "0123abcd-0000-0000-0000-000000000000"
    # The example project name this fixture listing carries.
    PROJECT_NAME = "demo"

    # `ps_snapshot()` returns the raw stdout string from
    # `ps -eo pid,ppid,pgid,comm,etime`. ccm_runtime splits it into
    # lines via `.strip().split("\n")`; tests therefore mock the
    # snapshot as a multi-line string, NOT a Python list, so a
    # missing split fails here (`find_claude_pid` would iterate
    # character by character and return None for every pane).
    DEFAULT_PS_OUTPUT = (
        "1000 999 1000 zsh 00:01:00\n"
        "1001 1000 1001 claude 00:00:30\n"
    )

    # What `capture-pane` returns by default: an ordinary conversation
    # with the input prompt visible. Tests about the agent view pass
    # their own sequence (one entry per capture; the last repeats).
    DEFAULT_CAPTURES = ["\u276f \n"]

    @staticmethod
    def _build_tmux_side_effect(post_exit_cmd, panes_listing,
                               self_session_id=SESSION_ID, captures=None):
        """Wire `tmux_cmd` so it returns the right value for each
        query auto_exit_idle makes during a single past-timeout pass.

        - idle-timeout option lookup → ""  (use IDLE_EXIT_TIMEOUT)
        - display-message session / window → "main" / "0"
        - list-windows -a -F      → one expired window (non-focused)
        - list-panes -t <win>     → `panes_listing` (default: single
                                    pane at index 0 with pane_pid 1000)
        - display-message -t <pane> #{pane_current_command} →
                                    `post_exit_cmd` (parameterised:
                                    zsh / "claude" / empty / version)
        - send-keys / set-option  → ""  (side effects only)
        - capture-pane            → `captures` (default: an ordinary
                                    conversation prompt)
        """
        captures = list(captures if captures is not None
                        else TestAutoExitIdle.DEFAULT_CAPTURES)

        def side_effect(*args):
            if args[0] == "capture-pane":
                return captures.pop(0) if len(captures) > 1 else captures[0]
            if args[:2] == ("show-option", "-gqv"):
                return ""
            if args[:2] == ("display-message", "-p"):
                fmt = args[2]
                if fmt == "#{window_id}":
                    return "@0"
            if args[:2] == ("display-message", "-t"):
                fmt = args[-1]
                if fmt == "#{pane_current_command}":
                    return post_exit_cmd
            if args[0] == "list-panes":
                # One listing of every pane, each row led by its window.
                if "-a" in args:
                    return "\n".join(f"@1\t%{row}" for row in panes_listing.split("\n") if row)
                return panes_listing
            if args[0] == "list-windows":
                # Single ccm window at main:1 (NOT main:0 → not focused),
                # IDLE for 9999 s (well past the 600 s default timeout).
                old = "1"
                return (f"main:1\tdemo\tIDLE\t{old}\t{old}\t"
                        f"{self_session_id}\t\t\t@1")
            return ""
        return side_effect

    def _run(self, post_exit_cmd, panes_listing=None, ps_output=None,
             return_side_effects=False, captures=None):
        if panes_listing is None:
            panes_listing = self.DEFAULT_PANES_LISTING
        if ps_output is None:
            ps_output = self.DEFAULT_PS_OUTPUT
        send_calls = []
        tmux_se = self._build_tmux_side_effect(post_exit_cmd, panes_listing,
                                               captures=captures)

        def tmux_recorder(*args):
            if args and args[0] == "send-keys":
                send_calls.append(args)
            return tmux_se(*args)

        with patch("ccm_core.tmux_cmd", side_effect=tmux_recorder), \
             patch("ccm_core.ps_snapshot", return_value=ps_output), \
             patch("ccm_detection._set_win_state") as mock_set_state, \
             patch("ccm_runtime._force_autosave") as mock_autosave, \
             patch("ccm_runtime.ccm_notify") as mock_notify, \
             patch("ccm_runtime.time.sleep"):
            ccm_runtime.auto_exit_idle([])
        if return_side_effects:
            return send_calls, mock_set_state, mock_autosave, mock_notify
        return send_calls

    def _run_windows(self, windows, ps_output=None, pane_pid=None):
        """auto_exit_idle over several expired windows; returns
        (send-keys calls, ps_snapshot mock, tmux calls). `pane_pid`
        gives every window the same pane, as a linked window does."""
        calls, sends = [], []
        base = self._build_tmux_side_effect("zsh", self.DEFAULT_PANES_LISTING)

        def tmux(*args):
            calls.append(args)
            if args[0] == "send-keys":
                sends.append(args)
            if args[0] == "list-windows":
                return "\n".join(
                    f"main:{w[0]}\tdemo{w[0]}\tIDLE\t1\t1\t{self.SESSION_ID}\t{w[1]}"
                    f"\t{w[2] if len(w) > 2 else ''}\t@{w[0]}"
                    for w in windows)
            if args[0] == "list-panes" and "-a" in args:
                pid = pane_pid if isinstance(pane_pid, dict) else {}
                return "\n".join(f"@{w[0]}\t%{w[0]}\t{pid.get(w[0], pane_pid or 1000)}"
                                  for w in windows)
            return base(*args)

        with patch("ccm_core.tmux_cmd", side_effect=tmux), \
             patch("ccm_core.ps_snapshot",
                   return_value=ps_output or self.DEFAULT_PS_OUTPUT) as ps, \
             patch("ccm_detection._set_win_state"), \
             patch("ccm_runtime._force_autosave"), \
             patch("ccm_runtime.ccm_notify"), \
             patch("ccm_runtime.time.sleep"):
            ccm_runtime.auto_exit_idle([])
        return sends, ps, calls

    def _run_ids(self, windows, panes, focused="@0", ps_after=None):
        """auto_exit_idle with literal window and pane listings; returns
        (send-keys and set-option calls, the SHELL writes)."""
        sends = []
        base = self._build_tmux_side_effect("zsh", self.DEFAULT_PANES_LISTING)

        def tmux(*args):
            if args[0] in ("send-keys", "set-option", "if-shell"):
                sends.append(args)
            if args[:3] == ("display-message", "-p", "#{window_id}"):
                return focused
            if args[0] == "list-windows":
                return "\n".join(windows)
            if args[0] == "list-panes" and "-a" in args:
                return "\n".join(panes)
            return base(*args)

        ps = ("1000 999 1000 zsh 00:01:00\n1001 1000 1001 claude 00:00:30\n"
              "2000 999 2000 zsh 00:01:00\n2001 2000 2001 claude 00:00:30\n")
        # `ps_after`: what ps shows once a first exit has been made.
        snaps = [ps] + [ps_after or ps] * 10
        with patch("ccm_core.tmux_cmd", side_effect=tmux), \
             patch("ccm_core.ps_snapshot", side_effect=snaps), \
             patch("ccm_detection._set_win_state") as state, \
             patch("ccm_runtime._force_autosave"), \
             patch("ccm_runtime.ccm_notify"), \
             patch("ccm_runtime.time.sleep"):
            ccm_runtime.auto_exit_idle([])
        return sends, [c.args for c in state.call_args_list]

    def test_no_exit_while_a_message_may_wait_for_the_project(self):
        asked = []
        with patch("ccm_runtime._idle_confirmed",
                   side_effect=lambda *a: asked.append("idle") or True), \
             patch("ccm_runtime.ccm_spool.may_have_waiting",
                   side_effect=lambda name: asked.append("queue") or True):
            assert self._run("zsh") == []
        assert asked == ["idle", "queue"]
        with patch("ccm_runtime.ccm_spool.may_have_waiting", return_value=False):
            assert self._run("zsh") != []

    def test_no_exit_when_the_window_is_not_idle_on_its_own_detection(self):
        with patch("ccm_runtime._idle_confirmed", return_value=False) as check:
            sends = self._run("zsh")
        assert sends == []
        assert [c.args[:4] for c in check.call_args_list] == [("@1", "", "%0", "1000")]

    def test_the_check_gets_the_window_s_directory_and_the_chosen_pane(self):
        with patch("ccm_runtime._idle_confirmed", return_value=True) as check:
            self._run_ids(
                [f"s:1\tone\tIDLE\t1\t1\t{self.SESSION_ID}\t\t\t@1\t\twork/one"],
                ["@1\t%10\t1000\tzsh"])
        assert [c.args[:4] for c in check.call_args_list] == [
            ("@1", "work/one", "%10", "1000")]

    def test_a_renumbered_window_exits_its_own_claude(self):
        # The window listing saw the idle `one` at s:1 and the busy `two`
        # at s:2; by the pane listing they had swapped numbers.
        sends, states = self._run_ids(
            [f"s:1\tone\tIDLE\t1\t1\t{self.SESSION_ID}\t\t\t@1",
             f"s:2\ttwo\tBUSY\t1\t1\t{self.SESSION_ID}\t\t\t@2"],
            ["@2\t%20\t2000\tzsh", "@1\t%10\t1000\tzsh",
             "@1\t%10\t1000\tzsh"])        # @1 linked into a second session
        exits = [c for c in sends if "/exit" in c]
        assert [c[2] for c in exits] == ["%10"]
        assert states == [("@1", "SHELL")]

    def test_a_linked_window_loses_one_claude_per_pass(self):
        # @1 is listed under two sessions and has two Claudes; the first
        # one's exit does not open the way to the second.
        sends, states = self._run_ids(
            [f"s:1\tone\tIDLE\t1\t1\t{self.SESSION_ID}\t\t\t@1",
             f"t:4\tone\tIDLE\t1\t1\t{self.SESSION_ID}\t\t\t@1"],
            ["@1\t%10\t1000\tzsh", "@1\t%11\t2000\tzsh"],
            ps_after=("1000 999 1000 zsh 00:01:00\n"
                      "2000 999 2000 zsh 00:01:00\n2001 2000 2001 claude 00:00:30\n"))
        assert [c[2] for c in sends if "/exit" in c] == ["%10"]

    def test_the_focused_window_is_kept_under_any_of_its_names(self):
        # Focus is on @1 through another session; this name of it is not
        # the focused session's.
        sends, states = self._run_ids(
            [f"other:3\tone\tIDLE\t1\t1\t{self.SESSION_ID}\t\t\t@1"],
            ["@1\t%10\t1000\tzsh"], focused="@1")
        assert sends == []

    def test_a_window_without_an_id_is_left_alone(self):
        # No idle time recorded either: the first sight of an idle window
        # stamps it, which must not go to an empty target (tmux reads
        # that as the current window).
        sends, states = self._run_ids(
            [f"s:1\tone\tIDLE\t\t\t{self.SESSION_ID}\t\t\t"],
            ["@1\t%10\t1000\tzsh"])
        assert sends == []
        assert states == []

    def test_an_unknown_idle_time_starts_its_own_clock(self):
        # Neither a completion nor activity is known: the clock starts in
        # its own option, so the window does not read as a finished turn.
        sends, states = self._run_ids(
            [f"s:1\tone\tIDLE\t\t\t{self.SESSION_ID}\t\t\t@1"],
            ["@1\t%10\t1000\tzsh"])
        starts = [c for c in sends if c[0] == "if-shell"]
        assert starts == [("if-shell", "-F", "-t", "@1", ccm_runtime._START_IDLE_CLOCK,
                           starts[0][5])]
        assert starts[0][5].startswith("set-option -wt @1 @ccm_idle_since ")
        assert not any("@ccm_completed_at" in c for c in sends)

    def test_the_started_clock_counts_toward_the_timeout(self):
        # Started long ago, still nothing else known: the window exits.
        sends, states = self._run_ids(
            [f"s:1\tone\tIDLE\t\t\t{self.SESSION_ID}\t\t\t@1\t1"],
            ["@1\t%10\t1000\tzsh"])
        assert [c[2] for c in sends if "/exit" in c] == ["%10"]
        # The window goes to SHELL, which drops this expired clock.
        assert states == [("@1", "SHELL")]

    def test_the_started_clock_is_dropped_once_a_time_is_known(self):
        sends, states = self._run_ids(
            [f"s:1\tone\tIDLE\t1\t1\t{self.SESSION_ID}\t\t\t@1\t1"],
            ["@1\t%10\t1000\tzsh"])
        assert ("set-option", "-wut", "@1", "@ccm_idle_since") in sends

    def test_a_window_waiting_for_restore_is_left_alone(self):
        sends, ps, calls = self._run_windows([("1", "1")])
        assert sends == []
        assert not any(c[:2] == ("show-option", "-wqv") for c in calls)

    def test_a_window_with_background_work_is_left_alone(self):
        # IDLE (bg): a background agent still works for the conversation.
        sends, ps, calls = self._run_windows([("1", "", "1")], pane_pid="1000")
        assert sends == []

    def test_the_same_window_without_background_work_exits(self):
        # Control for the test above.
        sends, ps, calls = self._run_windows([("1", "", "")], pane_pid="1000")
        assert any("/exit" in c for c in sends)

    def test_windows_only_looked_at_share_one_ps_and_one_pane_listing(self):
        # No Claude in any of them: each is looked at and left.
        sends, ps, calls = self._run_windows(
            [("1", ""), ("2", ""), ("3", "")], ps_output="1000 999 1000 zsh 00:01:00\n")
        assert sends == []
        assert ps.call_count == 1
        assert sum(1 for c in calls if c[0] == "list-panes") == 1

    def test_acting_on_a_window_rereads_before_the_next_decision(self):
        # The exit waits, and another Claude may end meanwhile: no later
        # window may be judged from a list taken before an exit.
        sends, ps, calls = self._run_windows([("1", ""), ("2", "")], pane_pid="1000")
        exits = [c for c in sends if "/exit" in c]
        assert len(exits) == 1                           # both names, one pane
        two = ("2001 999 2001 zsh 00:01:00\n2002 2001 2002 claude 00:00:30\n"
               "3001 999 3001 zsh 00:01:00\n3002 3001 3002 claude 00:00:30\n")
        sends, ps, calls = self._run_windows(
            [("1", ""), ("2", "")], ps_output=two, pane_pid={"1": "2001", "2": "3001"})
        assert len([c for c in sends if "/exit" in c]) == 2
        assert ps.call_count == 2

    def test_clear_sent_when_shell_foreground(self):
        """Happy path: `/exit` completed, pane returned to zsh, so
        `clear` is safe to send. This is the original intent of the
        auto-exit cleanup."""
        send_calls = self._run("zsh")
        sent_strings = [c[3] for c in send_calls if len(c) >= 4]
        assert "clear" in sent_strings, (
            f"expected `clear` to be sent to a shell pane, "
            f"got send-keys calls: {send_calls}"
        )

    def test_clear_skipped_when_claude_still_running(self):
        """Race path: `/exit` did not complete within the 0.5 s wait
        (heavy session, confirmation modal, slow shutdown). pane
        foreground is still `claude`. ccm MUST NOT send `clear` —
        otherwise the literal text leaks into Claude's input box as
        an unintended user prompt."""
        send_calls = self._run("claude")
        sent_strings = [c[3] for c in send_calls if len(c) >= 4]
        assert "clear" not in sent_strings, (
            f"`clear` was sent while Claude was still the foreground "
            f"process — would land as user input. send-keys: {send_calls}"
        )

    def test_clear_skipped_when_pane_query_fails(self):
        """Failure path: `tmux_cmd` returns "" on subprocess timeout
        or non-zero exit. We treat that as "unknown foreground" and
        skip `clear` rather than risk a stray keystroke. Cosmetic
        cost (stale screen on next attach) is acceptable; safety
        gain (no clear leak) is the priority."""
        send_calls = self._run("")
        sent_strings = [c[3] for c in send_calls if len(c) >= 4]
        assert "clear" not in sent_strings, (
            f"`clear` was sent despite a failed pane_current_command "
            f"query — should fail-safe to skip. send-keys: {send_calls}"
        )

    def test_no_auto_exit_when_focused_window_unresolved(self):
        """Safety guard: if
        `display-message` returns empty for the focused session/window
        (query failed / no client context), current_target would be
        ":" and protect no window — letting the focused Claude be
        auto-exited. The function must bail the whole cycle instead."""
        send_calls = []

        def side_effect(*args):
            if args[:2] == ("show-option", "-gqv"):
                return ""
            if args[:2] == ("display-message", "-p"):
                return ""  # focused session/window unresolved
            if args[0] == "list-windows":
                return "main:1\tdemo\tIDLE\t1\t1\t\t\t\t@1"
            if args[0] == "list-panes":
                if "-a" in args:
                    return "\n".join(f"@1\t%{row}" for row in self.DEFAULT_PANES_LISTING.split("\n") if row)
                return self.DEFAULT_PANES_LISTING
            if args and args[0] == "send-keys":
                send_calls.append(args)
            return ""

        with patch("ccm_core.tmux_cmd", side_effect=side_effect), \
             patch("ccm_core.ps_snapshot", return_value=self.DEFAULT_PS_OUTPUT), \
             patch("ccm_detection._set_win_state") as mock_set_state, \
             patch("ccm_runtime._force_autosave") as mock_autosave, \
             patch("ccm_runtime.time.sleep"):
            ccm_runtime.auto_exit_idle([])

        assert send_calls == [], (
            f"auto-exit fired with the focused window unresolved — the "
            f"focused-window protection was bypassed. send-keys: {send_calls}"
        )
        mock_set_state.assert_not_called()
        mock_autosave.assert_not_called()

    def test_shell_transition_and_autosave_gated_on_exit_success(self):
        """Side-effect gating:
        the SHELL state write and the autosave must fire ONLY when
        `/exit` actually completed (pane foreground back to a shell).
        On the race path (Claude still foreground) declaring SHELL
        would be a one-cycle state lie that the next detection pass
        has to undo, plus a spurious autosave against it.

        Happy path (zsh): SHELL write + autosave fire."""
        _, mock_set_state, mock_autosave, _notify = self._run(
            "zsh", return_side_effects=True
        )
        mock_set_state.assert_called_once()
        assert mock_set_state.call_args.args[1] == "SHELL"
        mock_autosave.assert_called_once()

    def test_no_shell_transition_when_exit_did_not_complete(self):
        """Race path (claude still foreground): NO SHELL write, NO
        autosave — the window keeps its real state for the next poll
        to re-derive. This is the regression the gating prevents."""
        _, mock_set_state, mock_autosave, _notify = self._run(
            "claude", return_side_effects=True
        )
        mock_set_state.assert_not_called()
        mock_autosave.assert_not_called()

    def test_no_shell_transition_when_pane_query_fails(self):
        """Query-failure path ("" foreground): treat as exit-not-
        confirmed, skip the SHELL write and autosave. Detection
        re-derives the true state next cycle."""
        _, mock_set_state, mock_autosave, _notify = self._run(
            "", return_side_effects=True
        )
        mock_set_state.assert_not_called()
        mock_autosave.assert_not_called()

    def test_send_keys_targets_claude_pane_not_active_pane(self):
        """Pane targeting bug fix: when the window's
        active pane is NOT the Claude pane (e.g., user split off a
        shell pane for `ccm update` and left focus on it), every
        send-keys must address the Claude pane directly via
        `win:idx.pane_idx`. Without this, the Escape + `/exit` +
        Enter sequence lands in the user's shell: Meta-/ on an
        empty prompt is a no-op completion, the literal characters
        `exit` fill the buffer, and Enter submits `exit` to the
        shell — silently killing the user's pane."""
        # Window has shell at pane 0 (pid 2000, no claude child) and
        # the Claude pane at index 1 (pid 1000 → claude child 1001).
        ps_output = (
            "2000 999 2000 zsh 00:01:00\n"           # pane 0 shell, no claude
            "1000 999 1000 zsh 00:01:00\n"           # pane 1 shell
            "1001 1000 1001 claude 00:00:30\n"       # claude under pane 1's shell
        )
        send_calls = self._run(
            "zsh",
            panes_listing="0\t2000\n1\t1000",
            ps_output=ps_output,
        )
        targets = [c[2] for c in send_calls if len(c) >= 3]
        assert targets, "no send-keys fired; expected the auto-exit sequence"
        assert all(t == "%1" for t in targets), (
            f"send-keys leaked to a non-Claude pane: {send_calls}. "
            "Auto-exit must target `win:idx.pane_idx` for the Claude pane "
            "so a focused shell pane never receives the keystrokes."
        )

    def test_skipped_when_no_claude_pane_in_window(self):
        """Defensive skip: if no pane in the window currently has a
        `claude` descendant in its process tree (mid-transition,
        recently exited, detection race), auto-exit must not fire
        any keystrokes — there is no safe target. The next polling
        cycle will re-evaluate the window."""
        ps_output = (
            "1000 999 1000 zsh 00:01:00\n"           # plain shell
            "2000 999 2000 nvim 00:00:30\n"          # editor, not claude
        )
        send_calls = self._run(
            "zsh",
            panes_listing="0\t1000\n1\t2000",
            ps_output=ps_output,
        )
        assert send_calls == [], (
            f"auto-exit fired send-keys with no Claude pane present: "
            f"{send_calls}. Should defer to the next polling cycle."
        )

    def test_pane_that_is_claude_itself_is_never_exited(self):
        """`tmux new-window "claude …"` leaves no shell under the pane,
        so the pane pid IS claude. Exiting it ends the pane's only
        process and the pane closes, changing the window's layout —
        auto-exit reclaims an idle process, it does not close panes.

        The exclusion is explicit: the process walk finds claude as
        the pane process itself, so nothing else keeps auto-exit away
        from these panes."""
        # pane pid 1000 is itself `claude` — no shell in between.
        ps_output = "1000 999 1000 claude 00:05:00\n"
        send_calls = self._run(
            "claude",
            panes_listing="0\t1000",
            ps_output=ps_output,
        )
        assert send_calls == [], (
            f"auto-exit targeted a pane whose own process is claude: "
            f"{send_calls}. Exiting it would close the pane."
        )

    def test_claude_pane_found_when_pane_current_command_is_version(self):
        """Real-world regression: on standard claude.ai
        installs the binary lives at `.../versions/<X.Y.Z>/`, with
        `claude` as a symlink. macOS's `proc_pidinfo` reports the
        version basename as `#{pane_current_command}` (e.g.
        "2.1.167"), so a fix that string-matched the foreground
        command would never identify the Claude pane and auto-exit
        would silently no-op forever. `ps`'s `comm` field is still
        "claude" though, so the process-tree path (`find_claude_pid`
        against `ps_snapshot`) keeps working — pin that here."""
        # post_exit_cmd is the VERSION string (what tmux returns):
        # `pane_current_command` shows "2.1.167" instead of "claude",
        # but the ps-based pane lookup still finds the Claude child.
        send_calls = self._run("2.1.167")
        targets = [c[2] for c in send_calls if len(c) >= 3]
        assert targets, (
            "auto-exit failed to fire even though ps shows a claude "
            "child of the pane shell. The process-tree lookup must "
            "not depend on `#{pane_current_command}` matching `claude`."
        )
        # All keystrokes go to the Claude pane (`main:1.0`); the
        # default scaffold puts Claude at pane index 0.
        assert all(t == "%0" for t in targets), send_calls


class TestAutoExitBackgroundWorkGuard:
    """Auto-exit must leave a window alone while it hosts live
    background work, however long the Claude conversation has been
    idle. Cost asymmetry: wrongly exiting interrupts running work; wrongly keeping costs one idle Claude
    process. Two signals, either sufficient:

      - a non-Claude pane whose foreground is not a shell (batch,
        dev server, tail, editor);
      - the Claude process has a live shell child (a Bash tool job,
        foreground or run_in_background, still running).
    """

    # Window with Claude pane (idx 0) + sibling pane (idx 1).
    # 3-field listing: idx \t pane_pid \t pane_current_command.
    def _panes(self, sibling_cmd):
        return f"0\t1000\tzsh\n1\t2000\t{sibling_cmd}"

    PS_BASE = (
        "1000 999 1000 zsh 01:00:00\n"
        "1001 1000 1001 claude 00:30:00\n"
        "2000 999 2000 zsh 01:00:00\n"
    )

    def _run(self, panes_listing, ps_output):
        helper = TestAutoExitIdle()
        return helper._run("zsh", panes_listing=panes_listing,
                           ps_output=ps_output)

    def test_sibling_pane_running_job_skips_exit(self):
        """A batch job (ruby) in the split pane.
        No keystroke may reach the window."""
        send_calls = self._run(self._panes("ruby"), self.PS_BASE)
        assert send_calls == [], (
            f"auto-exit fired despite a live sibling-pane job: "
            f"{send_calls}"
        )

    def test_sibling_pane_idle_shell_still_exits(self):
        """A plain idle zsh in the split pane is NOT background work
        — the guard must not block the exit (otherwise any split
        disables auto-exit entirely)."""
        send_calls = self._run(self._panes("zsh"), self.PS_BASE)
        sent = [c[3] for c in send_calls if len(c) >= 4]
        assert "/exit" in sent

    def test_sibling_login_shell_dash_prefix_still_exits(self):
        """Login shells report as '-zsh'; the dash must be stripped
        before the shell-set membership test."""
        send_calls = self._run(self._panes("-zsh"), self.PS_BASE)
        sent = [c[3] for c in send_calls if len(c) >= 4]
        assert "/exit" in sent

    def test_claude_shell_child_skips_exit(self):
        """A live shell child under the claude process = a Bash tool
        job (foreground or background task) still running. Exiting
        would orphan it."""
        ps = self.PS_BASE + "1002 1001 1002 zsh 00:05:00\n"
        send_calls = self._run(self._panes("zsh"), ps)
        assert send_calls == [], (
            f"auto-exit fired despite a live Bash tool shell under "
            f"claude: {send_calls}"
        )

    @pytest.mark.parametrize("comm", ["/bin/zsh", "-/bin/zsh", "/bin/bash", "-zsh"])
    def test_a_shell_child_named_by_its_path_skips_exit(self, comm):
        """macOS `ps` names a process by its path; the snapshot reads it
        as the shell it is."""
        import subprocess
        raw = ("1000 999 1000 01:00:00 zsh\n"
               "1001 1000 1001 00:30:00 claude\n"
               "2000 999 2000 01:00:00 zsh\n"
               f"1002 1001 1002 00:05:00 {comm}\n")
        from unittest.mock import patch
        with patch.object(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
                a, 0, raw.encode(), b"")):
            ps = ccm_core.ps_snapshot()
        assert self._run(self._panes("zsh"), ps) == []

    def test_parked_editor_sibling_still_exits(self):
        """A parked nvim in the split pane is ambient tooling, not
        background work. Active editing refreshes window_activity
        (screen output) and resets the idle timer on its own, and
        exiting Claude leaves the editor pane untouched — so the
        guard must not treat it as live work. Without this exemption
        a split-editor workflow silently disables auto-exit for
        every window."""
        for editor in ("nvim", "vim", "emacs", "less"):
            send_calls = self._run(self._panes(editor), self.PS_BASE)
            sent = [c[3] for c in send_calls if len(c) >= 4]
            assert "/exit" in sent, (
                f"parked {editor} wrongly blocked auto-exit"
            )

    def test_mcp_children_do_not_block_exit(self):
        """MCP servers / LSP workers are direct children of claude
        but never bare shells — the standing worker set must not
        suppress auto-exit."""
        ps = self.PS_BASE + (
            "1003 1001 1003 node 02:00:00\n"
            "1004 1001 1004 python3 02:00:00\n"
        )
        send_calls = self._run(self._panes("zsh"), ps)
        sent = [c[3] for c in send_calls if len(c) >= 4]
        assert "/exit" in sent


class TestAutoExitNotification:
    """A completed auto-exit must announce itself: an unannounced
    exit reads as a crash or a mystery timeout and sends the user
    hunting for a cause. Fired only
    after the shell-foreground gate confirmed the exit landed."""

    def test_notify_fired_on_confirmed_exit(self):
        helper = TestAutoExitIdle()
        _, _, _, mock_notify = helper._run(
            "zsh", return_side_effects=True)
        mock_notify.notify.assert_called_once()
        args, kwargs = mock_notify.notify.call_args
        assert args[0] == "AUTOEXIT"
        assert args[1] == "demo"          # project name from listing
        assert "m" in kwargs.get("detail", "")  # "10m" etc.

    def test_no_notify_when_exit_did_not_complete(self):
        """Claude still foreground → exit unconfirmed → no
        notification (it must never announce an exit that didn't
        happen)."""
        helper = TestAutoExitIdle()
        _, _, _, mock_notify = helper._run(
            "claude", return_side_effects=True)
        mock_notify.notify.assert_not_called()


class TestNotifyAutoExitGating:
    """AUTOEXIT bypasses the @ccm-notify per-state opt-in list (it
    announces an autonomous destructive-looking action) but still
    honors the global 'off' kill switch."""

    def _notify(self, setting, state="AUTOEXIT"):
        import ccm_notify
        sent = []
        def fake_tmux(*args):
            if "@ccm-notify" in args and "-gqv" in args:
                return setting
            return ""
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux), \
             patch.object(ccm_notify, "_terminal_notifier_path",
                          return_value=None), \
             patch("ccm_notify.subprocess.Popen",
                   side_effect=lambda *a, **k: sent.append(a) or MagicMock()):
            ccm_notify.notify(state, "proj", detail="10m")
        return sent

    def test_fires_with_default_setting(self):
        # default "permit,completed" does not contain "autoexit" —
        # AUTOEXIT must fire anyway.
        assert self._notify("permit,completed")

    def test_fires_with_empty_setting(self):
        assert self._notify("")

    def test_silenced_by_off(self):
        assert self._notify("off") == []

    def test_other_states_still_gated(self):
        # sanity: the bypass is AUTOEXIT-only; BUSY stays gated by
        # the setting list.
        assert self._notify("permit,completed", state="BUSY") == []


class TestAutoExitEvidenceLog:
    """A desktop notification tells whoever is looking at the screen.
    It tells nobody afterwards.

    Claude Code reports an auto-exit as `SessionEnd` with reason
    `prompt_input_exit` — the same value a person typing `/exit`
    produces. So the only place the difference can be recorded is
    here, and without it the question has no answer anywhere: an
    auto-exit and a crash look the same to anyone reading the
    transcripts.
    """

    def _isolate(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CCM_AUTO_EXIT_LOG",
                           str(tmp_path / "state" / "auto-exit.log"))

    def _records(self):
        try:
            with open(ccm_runtime.auto_exit_log_path(), encoding="utf-8") as f:
                return [json.loads(line) for line in f if line.strip()]
        except OSError:
            return []

    def test_a_confirmed_exit_is_recorded(self, monkeypatch, tmp_path):
        self._isolate(monkeypatch, tmp_path)
        TestAutoExitIdle()._run("zsh")
        records = self._records()
        assert len(records) == 1, records
        assert records[0]["project"] == TestAutoExitIdle.PROJECT_NAME

    def test_the_record_carries_the_session_id(self, monkeypatch, tmp_path):
        """The join key. Whatever else watched the session end knows it
        by this id and by nothing else ccm has."""
        self._isolate(monkeypatch, tmp_path)
        TestAutoExitIdle()._run("zsh")
        assert self._records()[0]["session"] == TestAutoExitIdle.SESSION_ID

    def test_an_exit_that_did_not_land_is_not_recorded(
            self, monkeypatch, tmp_path):
        """Same gate as the notification: the log must never claim an
        exit that did not happen."""
        self._isolate(monkeypatch, tmp_path)
        TestAutoExitIdle()._run("claude")
        assert self._records() == []

    def test_the_count_matches_what_was_written(self, monkeypatch, tmp_path):
        self._isolate(monkeypatch, tmp_path)
        assert ccm_runtime.auto_exit_log_count() == 0
        TestAutoExitIdle()._run("zsh")
        assert ccm_runtime.auto_exit_log_count() == 1

    def test_an_unwritable_log_does_not_break_the_exit(
            self, monkeypatch, tmp_path):
        """The session was closed cleanly; failing to write about it
        must not turn that into an error."""
        monkeypatch.setenv("CCM_AUTO_EXIT_LOG", "/proc/nonexistent/x.log")
        TestAutoExitIdle()._run("zsh")   # must not raise

    def test_the_log_rotates_at_the_cap(self, monkeypatch, tmp_path):
        log = tmp_path / "state" / "auto-exit.log"
        log.parent.mkdir(parents=True)
        log.write_text("x" * 64)
        monkeypatch.setenv("CCM_AUTO_EXIT_LOG", str(log))
        monkeypatch.setattr(ccm_runtime, "AUTO_EXIT_LOG_MAX_BYTES", 32)
        ccm_runtime._log_auto_exit("demo", "abc", 600, 1)
        assert (tmp_path / "state" / "auto-exit.log.1").exists()
        assert len(self._records()) == 1


AGENTS_VIEW_TAIL = (
    "Claude Code v9.9.9 \u00b7 nothing running\n"
    "Your conversation moved to the background \u2014 enter opens it "
    "\u00b7 esc returns to it \u00b7 ctrl+c twice quits\n"
    "enter to open \u00b7 space to reply \u00b7 ctrl+x to delete \u00b7 ? for shortcuts\n"
)


class TestAutoExitAgentsView:
    """IDLE says the conversation is at rest; it does not say the
    screen takes a slash command. A pane showing the agent view —
    where a session lands after `/background`, `\u2190 \u2190`, or
    `/exit` inside an attached background session — can start a new
    session from typed text, and Escape there moves between views.
    Auto-exit therefore looks before it types, and records why it
    did not.
    """

    def _declined(self):
        try:
            with open(ccm_runtime.auto_exit_declined_log_path(),
                      encoding="utf-8") as f:
                return [json.loads(line) for line in f if line.strip()]
        except OSError:
            return []

    def _exits(self):
        try:
            with open(ccm_runtime.auto_exit_log_path(), encoding="utf-8") as f:
                return [json.loads(line) for line in f if line.strip()]
        except OSError:
            return []

    def test_agent_view_before_send_types_nothing(self):
        """Escape included: it would return the conversation to the
        foreground, and `/exit` after it would detach it again."""
        send_calls, set_state, autosave, notify = TestAutoExitIdle()._run(
            "claude", return_side_effects=True, captures=[AGENTS_VIEW_TAIL])
        assert send_calls == []
        set_state.assert_not_called()
        autosave.assert_not_called()
        notify.notify.assert_not_called()
        records = self._declined()
        assert [r["outcome"] for r in records] == [ccm_runtime.DECLINED_AGENTS_VIEW]
        assert records[0]["project"] == TestAutoExitIdle.PROJECT_NAME
        assert records[0]["session"] == TestAutoExitIdle.SESSION_ID
        assert self._exits() == []

    def test_unreadable_pane_types_nothing(self):
        """"Cannot read the pane" is not "an ordinary conversation":
        an autonomous keystroke needs a positive reason."""
        for blank in ("", "   \n"):
            send_calls = TestAutoExitIdle()._run("zsh", captures=[blank])
            assert send_calls == [], repr(blank)
        assert [r["outcome"] for r in self._declined()] == [
            ccm_runtime.DECLINED_CAPTURE_UNREADABLE]

    def test_ordinary_conversation_still_exits(self):
        send_calls = TestAutoExitIdle()._run("zsh")
        assert any("/exit" in c for c in send_calls)
        assert self._declined() == []
        assert len(self._exits()) == 1

    def test_agent_view_after_send_is_recorded_and_nothing_else_happens(self):
        """The foreground stays `claude` and the pane shows the agent
        view after `/exit` — what an attached background session does
        (it detaches). Not an exit — no SHELL write, no clear, no
        autosave, no success notification, no further keys — but
        recorded as what was seen."""
        send_calls, set_state, autosave, notify = TestAutoExitIdle()._run(
            "claude", return_side_effects=True,
            captures=["\u276f \n", AGENTS_VIEW_TAIL])
        sent = [c[3] for c in send_calls if len(c) >= 4]
        assert "/exit" in sent and "clear" not in sent
        keys = [c for c in send_calls if '-X' not in c]
        assert len(keys) == 2  # Escape, /exit — nothing after
        set_state.assert_not_called()
        autosave.assert_not_called()
        notify.notify.assert_not_called()
        assert [r["outcome"] for r in self._declined()] == [
            ccm_runtime.DECLINED_AGENTS_VIEW_AFTER]
        assert self._exits() == []

    def test_slow_exit_is_not_called_a_detach(self):
        """Foreground still `claude`, pane still a conversation: a slow
        shutdown. Unconfirmed, not declined."""
        TestAutoExitIdle()._run("claude")
        assert self._declined() == []
        assert self._exits() == []

    def test_declined_records_are_rate_limited_per_project_and_outcome(self):
        runner = TestAutoExitIdle()
        runner._run("claude", captures=[AGENTS_VIEW_TAIL])
        runner._run("claude", captures=[AGENTS_VIEW_TAIL])
        assert len(self._declined()) == 1
        runner._run("zsh", captures=[""])
        assert [r["outcome"] for r in self._declined()] == [
            ccm_runtime.DECLINED_AGENTS_VIEW, ccm_runtime.DECLINED_CAPTURE_UNREADABLE]
        assert ccm_runtime.auto_exit_declined_log_count() == 2

    def test_declined_records_carry_no_pane_content(self):
        TestAutoExitIdle()._run("claude", captures=[AGENTS_VIEW_TAIL + "SECRET-LINE\n"])
        raw = open(ccm_runtime.auto_exit_declined_log_path(), encoding="utf-8").read()
        assert "SECRET" not in raw and "enter to open" not in raw
        assert set(json.loads(raw)) == {"ts", "project", "session", "outcome"}

    def test_an_unwritable_declined_log_does_not_break_the_pass(self, monkeypatch):
        monkeypatch.setenv("CCM_AUTO_EXIT_DECLINED_LOG", "/proc/nonexistent/x.log")
        TestAutoExitIdle()._run("claude", captures=[AGENTS_VIEW_TAIL])  # must not raise


@pytest.mark.parametrize('kind', ['manual', 'sidekick', 'missing', 'unreadable', 'primary', 'shell'])
def test_idle_exit_obeys_restored_roles(monkeypatch, kind):
    import ccm_roles
    def query(*a):
        if a[-1] == ccm_roles.MANAGED_OPTION:
            return '1'
        if kind == 'missing':
            return ''
        if kind == 'unreadable':
            return None
        return json.dumps({'role': kind, 'agent': 'claude' if kind == 'primary' else None,
                           'ignore': False})
    monkeypatch.setattr(ccm_core, "tmux_query", query)
    calls = TestAutoExitIdle()._run('zsh')
    assert bool(calls) is (kind in ('primary', 'shell', 'missing'))


@pytest.mark.parametrize('has_primary', [False, True])
@pytest.mark.parametrize('command', ['zsh', 'claude', 'codex'])
def test_idle_exit_handles_unreserved_pane(monkeypatch, has_primary, command):
    import ccm_roles
    def query(*a):
        if a[-1] == ccm_roles.MANAGED_OPTION:
            return '1'
        target = a[a.index('-t') + 1]
        if target == '%1' and has_primary:
            return json.dumps({'role': 'primary', 'agent': 'claude', 'ignore': False})
        return ''
    monkeypatch.setattr(ccm_core, 'tmux_query', query)
    calls = TestAutoExitIdle()._run(
        'zsh', panes_listing=f'0\t1000\t{command}\n1\t2000\tzsh',
        ps_output='1000 999 1000 zsh 01:00:00\n1001 1000 1001 claude 00:30:00\n'
                  '2000 999 2000 zsh 01:00:00\n')
    assert bool(calls) is (not has_primary and command != 'codex')


@pytest.mark.parametrize('has_primary', [False, True])
@pytest.mark.parametrize('command', ['zsh', 'codex'])
def test_idle_exit_with_unreserved_sibling_respects_background_work(monkeypatch, has_primary, command):
    import ccm_roles
    def query(*a):
        if a[-1] == ccm_roles.MANAGED_OPTION:
            return '1'
        target = a[a.index('-t') + 1]
        if target == '%0' and has_primary:
            return json.dumps({'role': 'primary', 'agent': 'claude', 'ignore': False})
        return ''
    monkeypatch.setattr(ccm_core, 'tmux_query', query)
    calls = TestAutoExitIdle()._run(
        'zsh', panes_listing=f'0\t1000\tclaude\n1\t2000\t{command}',
        ps_output='1000 999 1000 zsh 01:00:00\n1001 1000 1001 claude 00:30:00\n'
                  f'2000 999 2000 {command} 01:00:00\n')
    # A running sibling agent still triggers the independent live-work guard.
    assert any(a[3] == '/exit' and a[2] == '%0' for a in calls) is (command == 'zsh')


class TestIdleConfirmed:
    """`_idle_confirmed` is the last check before an exit: the pane is
    still the window's, the window detected on its own is idle, and it
    is still past the timeout. It updates nothing the window stores."""

    NOW = 100000
    TIMEOUT = 600
    OLD = NOW - TIMEOUT
    # (window, pane pid, pane, command, active, height, ignore, role)
    PANES = [("@7", "1000", "%70", "claude", "1", "40", "", "")]
    # The pane's shell and the Claude it runs.
    PS = ["1000 999 1000 zsh 00:01:00", "1001 1000 1001 claude 00:00:30"]
    IDLE_SCREEN = "\u276f\u00a0\n"

    @classmethod
    def _stored(cls, state="IDLE", completed=None, activity=None,
                idle_since="", bg=""):
        """What tmux prints for the window's stored values, as it
        prints them: unset options are empty fields, a newline ends it."""
        return "\t".join([
            state, str(cls.OLD if completed is None else completed),
            str(cls.OLD if activity is None else activity),
            str(idle_since), bg]) + "\n"

    def _check(self, ctx=None, approval_dir="", proj_dir="work/demo",
               panes=None, stored=None, build_error=None, screen=None,
               ps=None):
        from conftest import make_ctx
        ran = []
        built = {}
        return_captures = self.captures = []

        def build(*args, **kwargs):
            built["args"], built["kwargs"] = args, kwargs
            if build_error:
                raise build_error
            return ctx if ctx is not None else make_ctx(raw="IDLE")

        def run(argv, **kwargs):
            ran.append(tuple(argv))
            if argv[1] == "capture-pane":
                out = self.IDLE_SCREEN if screen is None else screen
            else:
                out = self._stored() if stored is None else stored
            return MagicMock(returncode=0, stdout=out.encode())

        with patch("ccm_detection.build_detection_context", side_effect=build), \
             patch("ccm_core._build_panes_cache",
                   return_value=self.PANES if panes is None else panes), \
             patch("ccm_signals.approval_dir_checked", return_value=approval_dir), \
             patch("ccm_core.subprocess.run", side_effect=run), \
             patch("ccm_core.log_caught_exception"):
            result = _idle_confirmed(
                "@7", proj_dir, "%70", "1000", self.PS if ps is None else ps,
                self.TIMEOUT, self.NOW)
        assert [c for c in ran
                if c[1] not in ("display-message", "capture-pane")] == []
        captures = [c for c in ran if c[1] == "capture-pane"]
        assert {c[c.index("-t") + 1] for c in captures} <= {"%70"}
        return_captures.extend(captures)
        return result, built

    def test_an_idle_window_past_the_timeout_is_confirmed(self):
        result, built = self._check()
        assert result is True
        assert built["args"][:5] == ("@7", "work/demo", "IDLE", self.PANES, self.PS)
        assert built["kwargs"]["write_session_cache"] is False

    def test_the_approval_directory_is_passed_to_the_detection(self):
        _, built = self._check(approval_dir="reports")
        assert built["kwargs"]["approval_dir"] == "reports"

    def test_a_request_waiting_in_an_approval_tool_is_not(self):
        from conftest import make_ctx
        result, _ = self._check(make_ctx(raw="IDLE", external_wait="tool"))
        assert result is False

    @pytest.mark.parametrize("raw", ["BUSY", "PERMIT", "SHELL"])
    def test_a_window_detected_in_another_state_is_not(self, raw):
        from conftest import make_ctx
        result, _ = self._check(make_ctx(raw=raw, prev_state="IDLE"))
        assert result is False

    def test_a_claude_that_is_still_starting_is_not(self):
        from conftest import make_ctx
        result, _ = self._check(make_ctx(raw="BUSY", claude_pid_age=2))
        assert result is False

    def test_background_work_claude_code_reports_is_not(self):
        from conftest import make_ctx
        result, _ = self._check(make_ctx(raw="IDLE", background_work=True))
        assert result is False

    @pytest.mark.parametrize("panes", [
        [],
        [("@8", "1000", "%70", "claude", "1", "40", "", "")],   # moved away
        [("@7", "1000", "%71", "claude", "1", "40", "", "")],   # another pane
        [("@7", "1001", "%70", "claude", "1", "40", "", "")],   # another process
        [("@7", "1000", "%70", "claude", "1", "40", "1", "")],  # ignored since
    ])
    def test_a_pane_that_is_no_longer_the_window_s_is_not(self, panes):
        result, built = self._check(panes=panes)
        assert result is False
        assert built == {}

    # The window's own state is IDLE in each of these (another pane's
    # Claude waits for input): the pane that takes the keys decides.

    def test_a_dialog_on_the_pane_itself_is_not(self):
        result, _ = self._check(screen=(
            "Do you want to proceed?\n"
            " Esc to cancel \u00b7 Tab to amend \u00b7 ctrl+e to explain\n"))
        assert result is False

    def test_a_short_pane_is_read_like_any_other(self):
        short = [("@7", "1000", "%70", "claude", "1", "3", "", "")]
        dialog = ("Do you want to proceed?\n"
                  " Esc to cancel \u00b7 Tab to amend \u00b7 ctrl+e to explain\n")
        assert self._check(panes=short)[0] is True
        assert self._check(panes=short, screen=dialog)[0] is False

    def test_a_pane_whose_screen_could_not_be_read_is_not(self):
        # Neither the screen nor the alternate screen gave any text.
        result, _ = self._check(screen="")
        assert result is False
        assert len(self.captures) == 2

    def test_a_shell_in_front_of_the_pane_s_claude_is_not(self):
        result, _ = self._check(
            panes=[("@7", "1000", "%70", "zsh", "1", "40", "", "")])
        assert result is False

    def test_a_pane_whose_claude_is_working_is_not(self):
        result, _ = self._check(ps=self.PS + ["1002 1001 1002 node 00:00:05"],
                                screen="Running the tests\n")
        assert result is False

    def test_a_pane_whose_claude_has_gone_is_not(self):
        result, _ = self._check(ps=self.PS[:1])
        assert result is False

    def test_an_approval_directory_that_could_not_be_read_is_not(self):
        result, built = self._check(approval_dir=None)
        assert result is False
        assert built == {}

    def test_a_window_without_a_directory_is_not(self):
        result, built = self._check(proj_dir="")
        assert result is False
        assert built == {}

    def test_a_detection_that_fails_is_not(self):
        result, _ = self._check(build_error=RuntimeError("detection failed"))
        assert result is False

    def test_a_turn_that_ended_since_the_listing_restarts_the_wait(self):
        result, _ = self._check(stored=self._stored(completed=self.NOW - 1))
        assert result is False

    def test_output_since_the_listing_restarts_the_wait(self):
        result, _ = self._check(stored=self._stored(activity=self.OLD + 1))
        assert result is False

    @pytest.mark.parametrize("stored", ["BUSY", "PERMIT", "SHELL", ""])
    def test_a_stored_state_that_is_no_longer_idle_is_not(self, stored):
        result, _ = self._check(stored=self._stored(state=stored))
        assert result is False

    def test_a_stored_background_flag_is_not(self):
        result, _ = self._check(stored=self._stored(bg="1"))
        assert result is False

    def test_the_idle_clock_counts_when_no_other_time_is_known(self):
        at = self._stored(completed="", activity="", idle_since=self.OLD)
        after = self._stored(completed="", activity="", idle_since=self.OLD + 1)
        assert self._check(stored=at)[0] is True
        assert self._check(stored=after)[0] is False

    def test_no_known_time_is_not(self):
        result, _ = self._check(
            stored=self._stored(completed="", activity=""))
        assert result is False

    def test_stored_values_that_could_not_be_read_are_not(self):
        result, _ = self._check(stored="")
        assert result is False
