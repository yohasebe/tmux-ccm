"""Tests for ccm_send — `ccm send` cross-pane prompt delivery with
state-based gating (PERMIT hard-refuse, BUSY behind --force,
SHELL behind --start)."""

import io
import os

from unittest.mock import patch

import pytest

import ccm_composer
import ccm_constants
import ccm_core
import ccm_window
from ccm_pane_state import PaneInfo


def _is_launch(call):
    """True for a send-keys call that types one of the launch commands."""
    return bool(call) and call[0] == "send-keys" and any(
        cmd in call for cmd in ccm_constants.LAUNCH_COMMANDS)
import ccm_send
import ccm_signals


def composer_screen(*composer_rows, scrollback=True):
    """A pane capture shaped like Claude Code's real screen.

    The composer sits between two horizontal rules with the status
    lines under them, and — crucially — submitted prompts are drawn
    into the transcript above with the SAME glyph. A fixture without
    that scrollback cannot tell a draft from a message already sent,
    so a guard that refuses every send while any prompt is on screen
    would pass.
    """
    rule = "\u2500" * 80
    out = []
    if scrollback:
        out += ["\u276f a prompt sent earlier", "\u23fa and its response", ""]
    out += [rule] + list(composer_rows) + [
        rule,
        "  /tmp/demo  main  Opus 5  ctx 42%",
        "  \u23f5\u23f5 auto mode on (shift+tab to cycle)",
    ]
    return "\n".join(out) + "\n"


def _show_typed_body(monkeypatch, calls, message):
    """Render the body only between its literal typing and final submit."""
    def capture(pane):
        items = calls()
        bodies = [i for i, c in enumerate(items)
                  if c[0] == "send-keys" and "-l" in c and c[-1] == message]
        visible = bool(bodies) and not any(
            c[0] == "send-keys" and c[-1] == "Enter"
            for c in items[bodies[-1] + 1:])
        return composer_screen("❯ " + (message if visible else "")), None
    monkeypatch.setattr(ccm_send, "capture_composer_snapshot", capture)


class TestCmdSend:
    """Unit tests for `ccm send` — the cross-project prompt injector."""

    def _make_project(self, name="demo", state="IDLE", win_target="0:5"):
        return ccm_core.Project(
            win_target=win_target,
            win_idx=win_target.split(":")[1],
            name=name,
            directory=f"/tmp/{name}",
            state=state,
        )

    def _patch_resolution(self, monkeypatch, project=None, session="0"):
        """Install stubs for session / caller / target resolution."""
        monkeypatch.setattr(ccm_core, "tmux_query", lambda *a, **kw: "")
        monkeypatch.setattr(ccm_core, "caller_context",
                            lambda **kw: ("unknown", os.environ.get("TMUX_PANE", "")))
        if project is None:
            project = self._make_project()
        monkeypatch.setattr(ccm_core, "require_session", lambda: session)
        monkeypatch.setattr(
            ccm_core, "find_window",
            lambda sess, name: project.win_idx if name == project.name else None,
        )
        monkeypatch.setattr(
            ccm_core, "build_project_list", lambda fast=False: [project],
        )
        # _resolve_delivery_pane shells out to ps; with tmux_cmd stubbed
        # to "" pane enumeration comes back empty either way, so an
        # empty snapshot preserves the window-target fallback these
        # tests assert against.
        # A non-empty snapshot: `launch_claude` refuses to type when
        # ps failed. The window-target fallback these tests assert
        # against still applies to delivery, since tmux_cmd is "".
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "100 1 100 zsh 00:05\n")
        # `launch_claude` (the --start path) reads the window itself
        # and refuses when the panes cannot be listed; give it one
        # shell pane whose id matches the delivery target above.
        monkeypatch.setattr(
            ccm_window, "enumerate_window_panes",
            lambda wt, ps: [PaneInfo("0:5", "100", True, "zsh", False, None)])
        # Non-interactive by default so the confirmation prompt is skipped
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)
        return project

    def _tmux_calls(self, mock_tmux):
        """Return the positional args of every tmux_cmd call."""
        return [tuple(c.args) for c in mock_tmux.call_args_list]

    # --- happy path ---

    def test_basic_send(self, monkeypatch):
        self._patch_resolution(monkeypatch)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", "hello"])
        calls = self._tmux_calls(mock_tmux)
        # Cancel any stuck mode
        assert ("send-keys", "-t", "0:5", "-X", "cancel") in calls
        # Literal send of "hello"
        assert ("send-keys", "-t", "0:5", "-l", "--", "hello") in calls
        # Final Enter
        assert ("send-keys", "-t", "0:5", "Enter") in calls
        # Enter comes after the literal send
        literal_i = calls.index(("send-keys", "-t", "0:5", "-l", "--", "hello"))
        enter_i = calls.index(("send-keys", "-t", "0:5", "Enter"))
        assert enter_i > literal_i

    def test_send_concatenates_multiple_positional_args(self, monkeypatch):
        """`ccm send demo hello world` joins the remaining argv into a
        single message, matching how the shell passes unquoted words."""
        self._patch_resolution(monkeypatch)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", "hello", "world"])
        calls = self._tmux_calls(mock_tmux)
        assert ("send-keys", "-t", "0:5", "-l", "--", "hello world") in calls

    def test_send_no_enter(self, monkeypatch):
        self._patch_resolution(monkeypatch)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", "--no-enter", "hi"])
        calls = self._tmux_calls(mock_tmux)
        assert ("send-keys", "-t", "0:5", "-l", "--", "hi") in calls
        assert ("send-keys", "-t", "0:5", "Enter") not in calls

    def test_hyphen_leading_lines_are_flag_safe(self, monkeypatch):
        """Lines starting with `-` (Markdown bullets, CLI examples)
        must reach send-keys behind a `--` terminator. Without it,
        tmux parses the line as a flag cluster, errors with "invalid
        flag", and the line is SILENTLY dropped while surrounding
        M-Enters land — the receiver gets the message with every
        bullet line missing. The delivery-verification signature survives
        in non-bullet lines, so only a content-level comparison catches
        it."""
        self._patch_resolution(monkeypatch)
        message = "header\n- bullet one\n- bullet two\n--flag-like"
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", message])
        calls = self._tmux_calls(mock_tmux)
        assert ("send-keys", "-t", "0:5", "-l", "--", "- bullet one") in calls
        assert ("send-keys", "-t", "0:5", "-l", "--", "- bullet two") in calls
        assert ("send-keys", "-t", "0:5", "-l", "--", "--flag-like") in calls
        # Every literal-line send must carry the terminator: no
        # bare ("-l", <text>) form may survive anywhere.
        for c in calls:
            if len(c) >= 5 and c[0] == "send-keys" and c[3] == "-l":
                assert c[4] == "--", f"unterminated literal send: {c}"

    def test_send_multiline_uses_m_enter_between_lines(self, monkeypatch):
        self._patch_resolution(monkeypatch)
        message = "line1\nline2\nline3"
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", message])
        calls = self._tmux_calls(mock_tmux)
        assert ("send-keys", "-t", "0:5", "-l", "--", "line1") in calls
        assert ("send-keys", "-t", "0:5", "-l", "--", "line2") in calls
        assert ("send-keys", "-t", "0:5", "-l", "--", "line3") in calls
        # Two M-Enter separators, one final Enter
        m_enter_count = sum(
            1 for c in calls if c == ("send-keys", "-t", "0:5", "M-Enter")
        )
        enter_count = sum(
            1 for c in calls if c == ("send-keys", "-t", "0:5", "Enter")
        )
        assert m_enter_count == 2
        assert enter_count == 1

    def test_send_from_file(self, monkeypatch, tmp_path):
        self._patch_resolution(monkeypatch)
        f = tmp_path / "msg.txt"
        f.write_text("from file")
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", "--file", str(f)])
        calls = self._tmux_calls(mock_tmux)
        assert ("send-keys", "-t", "0:5", "-l", "--", "from file") in calls

    def test_send_from_stdin(self, monkeypatch):
        self._patch_resolution(monkeypatch)
        monkeypatch.setattr("sys.stdin", io.StringIO("piped"))
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", "--stdin"])
        calls = self._tmux_calls(mock_tmux)
        assert ("send-keys", "-t", "0:5", "-l", "--", "piped") in calls

    def test_send_dash_alias_for_stdin(self, monkeypatch):
        self._patch_resolution(monkeypatch)
        monkeypatch.setattr("sys.stdin", io.StringIO("piped2"))
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", "-"])
        calls = self._tmux_calls(mock_tmux)
        assert ("send-keys", "-t", "0:5", "-l", "--", "piped2") in calls

    def test_send_stdin_from_tty_skips_confirmation(self, monkeypatch):
        """Regression guard for the silent-cancel bug:

        A TTY user running `ccm send demo --stdin` and typing a
        message terminated by Ctrl-D consumes stdin. The confirmation
        prompt's `input()` call would then raise EOFError because
        stdin is exhausted, and the `except EOFError` branch would
        silently cancel — the user sees "Cancelled" and never gets
        the preview, and the message is lost.

        Fix: reading stdin force-sets skip_confirm. This test simulates
        the scenario with isatty=True and a StringIO stdin, and asserts
        the message is still sent."""
        self._patch_resolution(monkeypatch)
        monkeypatch.setattr("sys.stdin", io.StringIO("typed body"))
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("sys.stdout.isatty", lambda: True)

        # Patch builtins.input so that if the fix regressed we would
        # raise a clear error instead of EOFError.
        def _fail_input(*a, **k):
            raise AssertionError(
                "confirmation prompt should have been skipped after "
                "consuming stdin"
            )
        monkeypatch.setattr("builtins.input", _fail_input)

        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", "--stdin"])
        calls = self._tmux_calls(mock_tmux)
        assert ("send-keys", "-t", "0:5", "-l", "--", "typed body") in calls
        assert ("send-keys", "-t", "0:5", "Enter") in calls

    def test_send_double_dash_ends_flag_parsing(self, monkeypatch):
        """`--` makes subsequent args positional even if they start with `-`."""
        self._patch_resolution(monkeypatch)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", "--", "--force-looking-message"])
        calls = self._tmux_calls(mock_tmux)
        assert (
            "send-keys", "-t", "0:5", "-l", "--", "--force-looking-message"
        ) in calls

    def test_send_resolves_numeric_index(self, monkeypatch):
        project = self._make_project(win_target="0:7")
        self._patch_resolution(monkeypatch, project=project)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["7", "hello"])
        calls = self._tmux_calls(mock_tmux)
        assert any("0:7" in c for c in calls)

    def test_send_resolves_hash_index(self, monkeypatch):
        project = self._make_project(win_target="0:7")
        self._patch_resolution(monkeypatch, project=project)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["#7", "hello"])
        calls = self._tmux_calls(mock_tmux)
        assert any("0:7" in c for c in calls)

    def test_send_prefers_name_match_over_numeric_index(self, monkeypatch):
        """A legacy digit-only project name ("123") must resolve by
        NAME, not as window index 123. validate_name now rejects new
        digit-only names, but projects created before that guard stay
        reachable — name match wins, `#123` remains the explicit
        index escape hatch."""
        project = self._make_project(name="123", win_target="0:7")
        self._patch_resolution(monkeypatch, project=project)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["123", "hello"])
        calls = self._tmux_calls(mock_tmux)
        assert ("send-keys", "-t", "0:7", "-l", "--", "hello") in calls

    # --- same-directory second window (seen_dirs dedup fallout) ---

    def _patch_same_dir_second_window(self, monkeypatch, sibling_state):
        """Stub resolution for a send to `dup`, a second window
        (0:9) registered against the same directory as the tracked
        sibling `main` (0:5). build_project_list drops `dup` via
        seen_dirs, so only the sibling appears in the project list."""
        sibling = ccm_core.Project(
            win_target="0:5", win_idx="5", name="main",
            directory="/tmp/shared", state=sibling_state,
        )
        monkeypatch.setattr(ccm_core, "require_session", lambda: "0")
        monkeypatch.setattr(
            ccm_core, "find_window",
            lambda sess, name: "9" if name == "dup" else None,
        )
        monkeypatch.setattr(
            ccm_core, "build_project_list", lambda fast=False: [sibling],
        )
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")
        monkeypatch.setattr(ccm_signals, "approval_dir_checked", lambda: "")
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)

        def fake_tmux(*args):
            if args[0] == "show-option":
                if "@ccm_project" in args:
                    return "dup"
                if "@ccm_dir" in args:
                    return "/tmp/shared"
            if args[0] == "display-message" and "#{window_id}" in args:
                return "@9"
            return ""
        return fake_tmux

    def test_send_same_dir_second_window_accepted(self, monkeypatch):
        """A send to the second same-dir window must not die with "not a
        registered ccm project" because the window is missing from build_project_list (seen_dirs dedup). The send
        must succeed, borrowing the tracked sibling's state for
        gating while delivering to the target window itself."""
        fake_tmux = self._patch_same_dir_second_window(monkeypatch, "IDLE")
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux) as mock_tmux:
            ccm_send.cmd_send(["dup", "hello"])
        calls = self._tmux_calls(mock_tmux)
        # Delivery targets the SECOND window (@9, shown as 0:9), not
        # the sibling.
        assert ("send-keys", "-t", "@9", "-l", "--", "hello") in calls

    def test_send_same_dir_second_window_gated_by_sibling_state(
        self, monkeypatch, capsys
    ):
        """The borrowed gating state comes from the tracked sibling:
        sibling PERMIT → send refused. The refusal must name the
        window the user addressed ("dup"), not the sibling."""
        fake_tmux = self._patch_same_dir_second_window(monkeypatch, "PERMIT")
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["dup", "--now", "hello"])
        err = capsys.readouterr().err
        assert "dup is in PERMIT state" in err

    def test_send_same_dir_second_window_sibling_shell_refused(
        self, monkeypatch, capsys
    ):
        """Order-dependent limit of the seen_dirs dedup, pinned as a
        regression test: when the FIRST same-dir window (the one the
        dedup keeps) is a bare shell and the second window hosts the
        running claude, the borrowed gating state is SHELL, so a
        plain send to the second window is refused even though Claude
        is actually running there. The current approximation accepts
        this — the workaround is `--start`, or swapping which window
        was opened first."""
        fake_tmux = self._patch_same_dir_second_window(monkeypatch, "SHELL")
        with patch("ccm_core.tmux_cmd", side_effect=fake_tmux), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["dup", "--now", "hello"])
        err = capsys.readouterr().err
        assert "dup is in SHELL state" in err

    def test_send_unregistered_window_still_rejected(self, monkeypatch):
        """A window with no ccm tags at all (empty @ccm_project /
        @ccm_dir) must still die as unregistered — the same-dir
        fallback is not a blanket bypass."""
        self._patch_resolution(monkeypatch)
        with patch("ccm_core.tmux_cmd", return_value=""), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["6", "hello"])

    # --- state gating ---

    def test_send_ignored_rejected_with_unignore_guidance(
        self, monkeypatch, capsys
    ):
        """IGNORED is a hard guard: ccm cannot see a delivery target,
        so the send is refused — not queued, not auto-started — and
        the refusal names `ccm unignore` as the only exit."""
        project = self._make_project(state="IGNORED")
        self._patch_resolution(monkeypatch, project=project)
        with patch("ccm_core.tmux_cmd", return_value=""), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "hello"])
        err = capsys.readouterr().err
        assert "IGNORED state" in err
        assert "ccm unignore demo" in err

    def test_send_ignored_rejected_with_start_and_force(self, monkeypatch):
        """Neither --start nor --force overrides IGNORED: launching
        would type into a visible pane (e.g. a sidekick's), and force
        only overrides BUSY."""
        project = self._make_project(state="IGNORED")
        self._patch_resolution(monkeypatch, project=project)
        for flags in (["--start"], ["--force", "--now"], ["--start", "--force"]):
            with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux, \
                    pytest.raises(SystemExit):
                ccm_send.cmd_send(["demo", *flags, "hello"])
            calls = self._tmux_calls(mock_tmux)
            assert not any(c[:2] == ("send-keys", "-t") for c in calls), flags

    def test_send_permit_rejected(self, monkeypatch, capsys):
        """PERMIT state is a hard guard — refuse unconditionally.
        (Via --now: by default the message is spooled instead; the
        queued default is covered in tests/test_spool.py.)"""
        project = self._make_project(state="PERMIT")
        self._patch_resolution(monkeypatch, project=project)
        # capture-pane returns the session-resume modal content
        resume_tail = (
            "This session is 1h 30m old and 25k tokens.\n"
            "1. Resume from summary (recommended)\n"
            "Enter to confirm · Esc to cancel"
        )
        with patch("ccm_core.tmux_cmd", return_value=resume_tail), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        err = capsys.readouterr().err
        # Refusal must expose classification + guidance + pane tail so
        # a caller (human or another Claude) can relay the situation
        # without peeking into the target pane themselves.
        assert "PERMIT state" in err
        assert "Classification: session-resume" in err
        assert "Guidance:" in err
        assert "Pane tail:" in err
        assert "Resume from summary" in err

    def test_send_permit_rejected_even_with_force(self, monkeypatch):
        """Even --force cannot override a PERMIT guard."""
        project = self._make_project(state="PERMIT")
        self._patch_resolution(monkeypatch, project=project)
        with patch("ccm_core.tmux_cmd", return_value=""), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--force", "--now", "hello"])

    def test_send_permit_refusal_classifies_permission_dialog(
        self, monkeypatch, capsys,
    ):
        """A tool permission dialog (Tab to amend footer) must be
        classified distinctly — the guidance text warns that this
        modal is dangerous to auto-dismiss."""
        project = self._make_project(state="PERMIT")
        self._patch_resolution(monkeypatch, project=project)
        perm_tail = (
            "Do you want to proceed?\n"
            "Run `ls /tmp`\n"
            "Esc to cancel · Tab to amend"
        )
        with patch("ccm_core.tmux_cmd", return_value=perm_tail), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        err = capsys.readouterr().err
        assert "Classification: permission-request" in err
        assert "DANGEROUS" in err or "dangerous" in err

    def test_send_idle_with_agents_tui_refused(self, monkeypatch, capsys):
        """An IDLE pane that's actually showing the `claude agents`
        TUI must refuse `ccm send`. The TUI shows an `❯` prompt that
        reads as IDLE in ccm's state detection, but keystrokes there
        spawn a NEW agent-view session rather than landing in any
        existing Claude conversation. Without this guard a casual
        `ccm send foo "..."` would silently dispatch a session."""
        project = self._make_project(state="IDLE")
        self._patch_resolution(monkeypatch, project=project)
        tui_tail = (
            "session a · idle  · 2m\n"
            "session b · working · 14s\n"
            "❯ \n"
            "enter to open · space to reply · ctrl+x to delete · ? for shortcuts"
        )
        with patch("ccm_core.tmux_cmd", return_value=tui_tail), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        err = capsys.readouterr().err
        assert "claude agents" in err
        assert "send refused" in err.lower() or "refused" in err.lower()
        # Pane tail surfaced so the caller can confirm classification
        assert "Pane tail:" in err or "pane tail" in err.lower()

    def test_send_agents_tui_refused_even_with_force(self, monkeypatch):
        """`--force` queues a message into a BUSY target; it does NOT
        map onto "dispatch a new agent" semantics. The TUI refusal is
        unconditional, mirroring PERMIT's behaviour."""
        project = self._make_project(state="IDLE")
        self._patch_resolution(monkeypatch, project=project)
        tui_tail = "enter to open · space to reply · ? for shortcuts"
        with patch("ccm_core.tmux_cmd", return_value=tui_tail), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--force", "--now", "hello"])

    @pytest.mark.parametrize("state,flags", [
        ("BUSY", ["--force"]), ("SHELL", ["--start"]),
    ])
    def test_agents_tui_blocks_all_delivery_paths(self, monkeypatch, state, flags):
        self._patch_resolution(monkeypatch, project=self._make_project(state=state))
        monkeypatch.setattr(ccm_send, "_resolve_delivery_pane",
                            lambda *a: ("%999", "bash"))
        monkeypatch.setattr(ccm_send, "_wait_for_target_idle", lambda *a, **k: "IDLE")
        monkeypatch.setattr(ccm_send, "_recheck_delivery_state", lambda *a: "IDLE")
        tail = "❯ \nenter to open · space to reply · ? for shortcuts"
        with patch("ccm_core.tmux_cmd", return_value=tail), \
                patch("ccm_send._type_body") as body, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", *flags, "hello"])
        body.assert_not_called()

    def test_agents_tui_opened_during_confirmation_is_refused(self, monkeypatch):
        self._patch_resolution(monkeypatch)
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        monkeypatch.setattr("sys.stdout.isatty", lambda: True)
        tail = ["❯ "]

        def confirm(_):
            tail[0] = "❯ \nenter to return · ? for shortcuts"
            return "y"

        monkeypatch.setattr("builtins.input", confirm)
        monkeypatch.setattr(ccm_send, "_recheck_delivery_state", lambda *a: "IDLE")
        with patch("ccm_core.tmux_cmd", side_effect=lambda *a: tail[0]), \
                patch("ccm_send._type_body") as body, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        body.assert_not_called()

    def test_send_busy_rejected_without_force(self, monkeypatch):
        project = self._make_project(state="BUSY")
        self._patch_resolution(monkeypatch, project=project)
        with patch("ccm_core.tmux_cmd", return_value=""), pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])

    @pytest.mark.parametrize("state", ["BUSY", "SHELL", "PERMIT"])
    def test_no_enter_is_refused_instead_of_queued(self, monkeypatch, state):
        """Delivery from the queue submits the message, so a message
        that must not be submitted is refused where another would be
        queued."""
        project = self._make_project(state=state)
        self._patch_resolution(monkeypatch, project=project)
        with patch("ccm_core.tmux_cmd", return_value=""), \
                patch("ccm_spool.enqueue", return_value=("id", 1)) as enqueue, \
                patch("ccm_send._type_body") as body, \
                pytest.raises(SystemExit) as exit_info:
            ccm_send.cmd_send(["demo", "--no-enter", "hello"])
        assert exit_info.value.code != 0
        enqueue.assert_not_called()
        body.assert_not_called()

    def test_busy_refusal_for_no_enter_names_force(self, monkeypatch, capsys):
        project = self._make_project(state="BUSY")
        self._patch_resolution(monkeypatch, project=project)
        with patch("ccm_core.tmux_cmd", return_value=""), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--no-enter", "hello"])
        err = capsys.readouterr().err
        assert "--force" in err
        assert "without submitting" in err
        assert "mix with Claude's current turn" not in err

    def test_busy_refusal_without_no_enter_is_unchanged(
            self, monkeypatch, capsys):
        project = self._make_project(state="BUSY")
        self._patch_resolution(monkeypatch, project=project)
        with patch("ccm_core.tmux_cmd", return_value=""), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        err = capsys.readouterr().err
        assert "mix with Claude's current turn" in err

    @pytest.mark.parametrize("flag", ["--now", "--no-enter"])
    def test_permit_held_by_an_external_tool_names_the_tool(
            self, monkeypatch, capsys, flag):
        """With no dialog on screen, the refusal points at the tool
        that reports the request, not at the pane."""
        project = self._make_project(state="PERMIT")
        project.permit_where = "approver"
        self._patch_resolution(monkeypatch, project=project)
        with patch("ccm_core.tmux_cmd", return_value="\u276f\u00a0\n"), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", flag, "hello"])
        err = capsys.readouterr().err
        assert "Classification: external-approval" in err
        assert "answer it in approver" in err
        assert "inspect the dialog" not in err

    def test_dialog_on_screen_is_named_even_with_an_external_tool(
            self, monkeypatch, capsys):
        project = self._make_project(state="PERMIT")
        project.permit_where = "approver"
        self._patch_resolution(monkeypatch, project=project)
        tail = ("Do you want to proceed?\n"
                "Esc to cancel \u00b7 Tab to amend")
        with patch("ccm_core.tmux_cmd", return_value=tail), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert "Classification: permission-request" in capsys.readouterr().err

    def test_send_busy_allowed_with_force(self, monkeypatch):
        project = self._make_project(state="BUSY")
        self._patch_resolution(monkeypatch, project=project)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", "--force", "hello"])
        calls = self._tmux_calls(mock_tmux)
        assert ("send-keys", "-t", "0:5", "-l", "--", "hello") in calls

    def test_send_shell_rejected_without_start(self, monkeypatch):
        project = self._make_project(state="SHELL")
        self._patch_resolution(monkeypatch, project=project)
        with patch("ccm_core.tmux_cmd", return_value=""), pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])

    def _patch_start_polling(self, monkeypatch, initial, after_start):
        """Make `build_project_list` return `initial` on the first
        call (the lookup at the top of `cmd_send`) and `after_start`
        on every subsequent call (the `_wait_for_target_idle` poll).
        Skips the 0.5 s polling sleep so the test runs fast."""
        call_count = [0]
        def stub_build(fast=False):
            call_count[0] += 1
            return [initial if call_count[0] == 1 else after_start]
        monkeypatch.setattr(ccm_core, "build_project_list", stub_build)
        monkeypatch.setattr(ccm_send, "_start_composer_ready", lambda pane: True)
        monkeypatch.setattr(ccm_send, "_recheck_delivery_state",
                            lambda *a: after_start.state)
        clock = [0.0]
        monkeypatch.setattr(ccm_send.time, "time", lambda: clock[0])
        monkeypatch.setattr(ccm_send.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))

    @pytest.mark.parametrize("panes_now", [
        [PaneInfo("0:5", "100", True, "vim", False, None)],           # editor took the foreground
        [PaneInfo("0:5", "100", True, "zsh", False, "200")],          # claude appeared by itself
        [],                                                           # panes could not be listed
    ])
    def test_start_types_nothing_when_the_window_changed_under_it(
            self, monkeypatch, panes_now):
        """The SHELL verdict is stale by the time --start acts;
        `launch_claude` re-reads the window and types the launch
        command only when a shell pane is there and no pane hosts
        claude. In every other case nothing is launched."""
        import ccm_agentview
        initial = self._make_project(state="SHELL")
        self._patch_resolution(monkeypatch, project=initial)
        self._patch_start_polling(monkeypatch, initial, initial)
        monkeypatch.setattr(ccm_window, "enumerate_window_panes",
                            lambda wt, ps: panes_now)
        monkeypatch.setattr(ccm_agentview, "continue_blocker",
                            lambda *a, **kw: None)
        # The already-running case goes on to wait for IDLE; answer
        # at once so the test does not sit out the real timeout.
        monkeypatch.setattr(ccm_send, "_wait_for_target_idle",
                            lambda *a, **k: "SHELL")
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--start", "hello"])
        calls = self._tmux_calls(mock_tmux)
        assert not any(_is_launch(c) for c in calls)
        assert not any(c[0] == "send-keys" and "-l" in c for c in calls)

    def test_start_with_failed_ps_types_nothing(self, monkeypatch):
        """ps failed: every pane would read as claude-less. Neither
        the launch command nor the body is typed."""
        initial = self._make_project(state="SHELL")
        self._patch_resolution(monkeypatch, project=initial)
        self._patch_start_polling(monkeypatch, initial, initial)
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--start", "hello"])
        calls = self._tmux_calls(mock_tmux)
        assert not any(c[0] == "send-keys" for c in calls)

    def test_start_never_launches_into_the_senders_own_pane(self, monkeypatch):
        """The sender's pane is the only shell pane in the window:
        nothing is launched (it would land in the sender's composer)
        and nothing is sent."""
        initial = self._make_project(state="SHELL")
        self._patch_resolution(monkeypatch, project=initial)
        self._patch_start_polling(monkeypatch, initial, initial)
        monkeypatch.setenv("TMUX_PANE", "0:5")
        monkeypatch.setattr(ccm_send, "_resolve_delivery_pane",
                            lambda *a: ("%1", "zsh"))
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--start", "hello"])
        calls = self._tmux_calls(mock_tmux)
        assert not any(c[0] == "send-keys" for c in calls)

    def test_already_running_reresolved_to_the_senders_pane_is_refused(self, monkeypatch):
        """First resolution: another pane. By the time claude is
        found already running, delivery resolves to the sender's own
        pane — the self-delivery guard applies again; no body typed."""
        initial = self._make_project(state="SHELL")
        idle = self._make_project(state="IDLE")
        self._patch_resolution(monkeypatch, project=initial)
        self._patch_start_polling(monkeypatch, initial, idle)
        monkeypatch.setenv("TMUX_PANE", "%2")
        resolutions = iter([("%1", "zsh"), ("%2", "claude")])
        monkeypatch.setattr(ccm_send, "_resolve_delivery_pane",
                            lambda *a: next(resolutions))
        claude_pane = [PaneInfo("%2", "200", True, "zsh", False, "300")]
        monkeypatch.setattr(ccm_window, "enumerate_window_panes", lambda wt, ps: claude_pane)
        monkeypatch.setattr(ccm_send, "enumerate_window_panes", lambda wt, ps: claude_pane)
        monkeypatch.setattr(ccm_send, "_wait_for_target_idle", lambda *a, **k: "IDLE")
        monkeypatch.setattr(ccm_send, "_recheck_delivery_state", lambda *a: "IDLE")
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--start", "hello"])
        calls = self._tmux_calls(mock_tmux)
        assert not any(c[0] == "send-keys" and "-l" in c for c in calls)

    def _already_running_setup(self, monkeypatch, panes_at_reresolve):
        """SHELL at first, claude found already running by the launch
        step; `panes_at_reresolve` is what the strict re-resolution
        sees. Delivery checks answer IDLE so only the pane pinning
        decides the outcome."""
        initial = self._make_project(state="SHELL")
        idle = self._make_project(state="IDLE")
        self._patch_resolution(monkeypatch, project=initial)
        self._patch_start_polling(monkeypatch, initial, idle)
        monkeypatch.setenv("TMUX_PANE", "%2")
        monkeypatch.setattr(ccm_send, "_resolve_delivery_pane", lambda *a: ("%1", "zsh"))
        monkeypatch.setattr(
            ccm_window, "enumerate_window_panes",
            lambda wt, ps: [PaneInfo("%1", "100", False, "zsh", False, "300"),
                            PaneInfo("%2", "200", True, "zsh", False, None)])
        monkeypatch.setattr(ccm_send, "enumerate_window_panes",
                            lambda wt, ps: panes_at_reresolve)
        monkeypatch.setattr(ccm_send, "_wait_for_target_idle", lambda *a, **k: "IDLE")
        monkeypatch.setattr(ccm_send, "_recheck_delivery_state", lambda *a: "IDLE")

    def test_already_running_with_unlistable_panes_sends_nothing(self, monkeypatch):
        """Re-resolution fails (panes unreadable for a moment): no
        window-target fallback — the body is not typed anywhere."""
        self._already_running_setup(monkeypatch, [])
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux, \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--start", "hello"])
        calls = self._tmux_calls(mock_tmux)
        assert not any(c[0] == "send-keys" and "-l" in c for c in calls)

    def test_already_running_delivers_to_the_pinned_claude_pane(self, monkeypatch):
        self._already_running_setup(
            monkeypatch,
            [PaneInfo("%1", "100", False, "zsh", False, "300"),
             PaneInfo("%2", "200", True, "zsh", False, None)])
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", "--start", "hello"])
        calls = self._tmux_calls(mock_tmux)
        assert ("send-keys", "-t", "%1", "-l", "--", "hello") in calls
        assert not any(_is_launch(c) for c in calls)

    def test_send_shell_with_start_launches_claude_first(self, monkeypatch):
        initial = self._make_project(state="SHELL")
        after_start = self._make_project(state="IDLE")
        self._patch_resolution(monkeypatch, project=initial)
        self._patch_start_polling(monkeypatch, initial, after_start)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            _show_typed_body(monkeypatch, lambda: self._tmux_calls(mock_tmux), "hello")
            ccm_send.cmd_send(["demo", "--start", "hello"])
        calls = self._tmux_calls(mock_tmux)
        # Claude launch command appears before the message payload.
        # The call tuple is ("send-keys", "-t", target, CLAUDE_CMD, "Enter").
        claude_i = next(
            (i for i, c in enumerate(calls) if _is_launch(c)),
            None,
        )
        literal_i = next(
            (i for i, c in enumerate(calls)
             if c == ("send-keys", "-t", "0:5", "-l", "--", "hello")),
            None,
        )
        assert claude_i is not None, "Claude launch not issued"
        assert literal_i is not None, "Message not sent"
        assert claude_i < literal_i

    def test_send_start_refuses_when_target_stays_busy(self, monkeypatch):
        """`/compact` auto-running on resume keeps the target in
        BUSY past the timeout. The send must refuse with a clear
        message and the captured pane tail — never silently
        deliver keystrokes to a non-prompt screen."""
        initial = self._make_project(state="SHELL")
        stuck_busy = self._make_project(state="BUSY")
        self._patch_resolution(monkeypatch, project=initial)
        self._patch_start_polling(monkeypatch, initial, stuck_busy)
        # Force timeout to one poll so the test is fast.
        monkeypatch.setattr(ccm_send, "START_WAIT_SEC", 0)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux, pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--start", "hello"])
        calls = self._tmux_calls(mock_tmux)
        # The literal message must NOT have been sent.
        literal_sent = any(
            c == ("send-keys", "-t", "0:5", "-l", "--", "hello") for c in calls
        )
        assert not literal_sent, "Refused-send leaked a literal payload"

    def test_send_start_refuses_on_permit_short_circuit(self, monkeypatch):
        """If `claude --continue` resumes into a session-resume
        picker or other PERMIT modal, the keystrokes would land on
        a permission dialog and could accidentally approve/deny.
        Refuse without waiting for the full timeout."""
        initial = self._make_project(state="SHELL")
        permit = self._make_project(state="PERMIT")
        self._patch_resolution(monkeypatch, project=initial)
        self._patch_start_polling(monkeypatch, initial, permit)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux, pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--start", "hello"])
        calls = self._tmux_calls(mock_tmux)
        literal_sent = any(
            c == ("send-keys", "-t", "0:5", "-l", "--", "hello") for c in calls
        )
        assert not literal_sent

    def test_send_start_proceeds_after_brief_busy(self, monkeypatch):
        """A short BUSY transient (MCP loading) followed by IDLE
        should still result in a successful send. Polling must
        keep retrying until the timeout, not refuse on the first
        non-IDLE observation."""
        initial = self._make_project(state="SHELL")
        busy = self._make_project(state="BUSY")
        idle = self._make_project(state="IDLE")
        states = iter([initial, busy, busy, idle, idle])
        monkeypatch.setattr(ccm_core, "tmux_query", lambda *a, **kw: "")
        monkeypatch.setattr(ccm_core, "require_session", lambda: "0")
        monkeypatch.setattr(
            ccm_core, "find_window",
            lambda sess, name: initial.win_idx if name == initial.name else None,
        )
        monkeypatch.setattr(
            ccm_core, "build_project_list",
            lambda fast=False: [next(states, idle)],
        )
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "100 1 100 zsh 00:05\n")
        monkeypatch.setattr(
            ccm_window, "enumerate_window_panes",
            lambda wt, ps: [PaneInfo("0:5", "100", True, "zsh", False, None)])
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)
        monkeypatch.setattr(ccm_send, "_start_composer_ready", lambda pane: True)
        monkeypatch.setattr(ccm_send, "_recheck_delivery_state", lambda *a: "IDLE")
        clock = [0.0]
        monkeypatch.setattr(ccm_send.time, "time", lambda: clock[0])
        monkeypatch.setattr(ccm_send.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            _show_typed_body(monkeypatch, lambda: self._tmux_calls(mock_tmux), "hello")
            ccm_send.cmd_send(["demo", "--start", "hello"])
        calls = self._tmux_calls(mock_tmux)
        assert ("send-keys", "-t", "0:5", "-l", "--", "hello") in calls

    def test_send_idle_state_allowed(self, monkeypatch):
        project = self._make_project(state="IDLE")
        self._patch_resolution(monkeypatch, project=project)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", "hi"])
        calls = self._tmux_calls(mock_tmux)
        assert ("send-keys", "-t", "0:5", "-l", "--", "hi") in calls

    # --- post-launch delivery verification (premature-IDLE fix) ---

    # A representative body for the post-launch composer check.
    _VERIFY_MSG = "delegate the queued implementation task"

    def _run_start_with_captures(self, monkeypatch, message, capture_responses):
        """Show an empty composer until typing, then the supplied snapshots.

        Return the key calls and whether delivery was refused.
        """
        initial = self._make_project(state="SHELL")
        idle = self._make_project(state="IDLE")
        self._patch_resolution(monkeypatch, project=initial)
        self._patch_start_polling(monkeypatch, initial, idle)

        cap_idx = [0]
        send_calls = []
        typed = [False]

        def capture(pane):
            if not typed[0]:
                return composer_screen("❯ "), None
            i = min(cap_idx[0], len(capture_responses) - 1)
            cap_idx[0] += 1
            return composer_screen(*capture_responses[i].split("\n")), None

        def tmux_side_effect(*args):
            if args and args[0] == "send-keys":
                send_calls.append(args)
                if "-l" in args:
                    typed[0] = True
            return ""

        monkeypatch.setattr(ccm_send, "capture_composer_snapshot", capture)
        monkeypatch.setattr(ccm_send, "held_after_submit", lambda *a, **kw: False)
        raised = False
        with patch("ccm_core.tmux_cmd", side_effect=tmux_side_effect):
            try:
                ccm_send.cmd_send(["demo", "--start", "--yes", message])
            except SystemExit:
                raised = True
        return send_calls, raised

    def test_start_delivery_verified_then_submits(self, monkeypatch):
        """Happy path: after --start launch reaches IDLE, the typed
        body IS present in the composer on the first capture, so the
        final Enter is committed and the send completes."""
        send_calls, raised = self._run_start_with_captures(
            monkeypatch, self._VERIFY_MSG,
            capture_responses=[f"❯ {self._VERIFY_MSG}"],
        )
        assert not raised, "verified delivery should not refuse"
        assert ("send-keys", "-t", "0:5", "-l", "--", self._VERIFY_MSG) in send_calls
        # The committing Enter (bare, no payload) was sent.
        assert ("send-keys", "-t", "0:5", "Enter") in send_calls

    # A long body whose head has scrolled out of the composer: a ~30-line
    # message renders as
    # `↑ 24 more` with only the trailing lines on screen.
    _LONG_MSG = "\n".join(
        [f"opening line of the queued message, part {i}" for i in range(3)]
        + [f"middle line {i} of the same message" for i in range(20)]
        + ["closing instruction: reply with ccm send when done"]
    )

    def test_start_refuses_when_only_tail_is_visible(
        self, monkeypatch
    ):
        """A visible tail cannot prove that the missing head arrived."""
        tail = "closing instruction: reply with ccm send when done"
        send_calls, raised = self._run_start_with_captures(
            monkeypatch, self._LONG_MSG,
            capture_responses=[f"↑ 24 more\n  {tail}"],
        )
        assert raised, "a visible tail cannot confirm the complete body"
        assert ("send-keys", "-t", "0:5", "Enter") not in send_calls

    def test_start_refuses_when_only_head_is_visible(
        self, monkeypatch
    ):
        """A visible head cannot prove that the missing tail arrived."""
        send_calls, raised = self._run_start_with_captures(
            monkeypatch, self._LONG_MSG,
            capture_responses=[
                "❯ opening line of the queued message, part 0"],
        )
        assert raised, "a visible head cannot confirm the complete body"
        assert ("send-keys", "-t", "0:5", "Enter") not in send_calls

    def test_start_premature_idle_refuses_without_false_sent(self, monkeypatch):
        """Premature-IDLE bug: the composer shows but the
        input handler eats the keystrokes, so the body never lands.
        Every capture returns only the placeholder. The
        send must refuse (SystemExit) and must NOT commit the Enter —
        no false 'Sent', no half-delivered prompt."""
        placeholder = '❯ Try "how does .tags work?"'
        send_calls, raised = self._run_start_with_captures(
            monkeypatch, self._VERIFY_MSG,
            capture_responses=[placeholder],  # never contains the body
        )
        assert raised, "unverified delivery must refuse, not claim Sent"
        # The committing Enter must NOT have been sent.
        assert ("send-keys", "-t", "0:5", "Enter") not in send_calls
        # An unconfirmed body is never typed again.
        body_types = [
            c for c in send_calls
            if c == ("send-keys", "-t", "0:5", "-l", "--", self._VERIFY_MSG)
        ]
        assert len(body_types) == 1, "never retype after an unconfirmed attempt"
        # No clearing key is sent.
        assert ("send-keys", "-t", "0:5", "C-u") not in send_calls

    def test_start_waits_for_render_without_retyping(self, monkeypatch):
        """A later matching snapshot must not cause another typing attempt."""
        placeholder = '❯ Try "how does .tags work?"'
        send_calls, raised = self._run_start_with_captures(
            monkeypatch, self._VERIFY_MSG,
            # Observe the later rendering without typing again.
            capture_responses=[placeholder, f"❯ {self._VERIFY_MSG}"],
        )
        assert not raised
        assert send_calls.count(("send-keys", "-t", "0:5", "Enter")) == 1
        assert sum("-l" in call for call in send_calls) == 1

    def test_start_short_message_requires_visible_body(self, monkeypatch):
        initial = self._make_project(state="SHELL")
        idle = self._make_project(state="IDLE")
        self._patch_resolution(monkeypatch, project=initial)
        self._patch_start_polling(monkeypatch, initial, idle)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux, pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--start", "--yes", "hi"])
        calls = self._tmux_calls(mock_tmux)
        assert ("send-keys", "-t", "0:5", "-l", "--", "hi") in calls
        assert ("send-keys", "-t", "0:5", "Enter") not in calls

    # --- error paths ---

    def test_send_unknown_project_rejected(self, monkeypatch):
        monkeypatch.setattr(ccm_core, "require_session", lambda: "0")
        monkeypatch.setattr(ccm_core, "find_window", lambda s, n: None)
        monkeypatch.setattr(ccm_core, "build_project_list", lambda fast=False: [])
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)
        with patch("ccm_core.tmux_cmd", return_value=""), pytest.raises(SystemExit):
            ccm_send.cmd_send(["nonexistent", "hi"])

    def test_send_no_target_rejected(self, monkeypatch):
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        with pytest.raises(SystemExit):
            ccm_send.cmd_send([])

    def test_send_empty_message_rejected(self, monkeypatch):
        self._patch_resolution(monkeypatch)
        with patch("ccm_core.tmux_cmd", return_value=""), pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "   "])

    def test_send_dual_source_rejected(self, monkeypatch, tmp_path):
        """Positional message + --file is an error (exactly one source)."""
        self._patch_resolution(monkeypatch)
        f = tmp_path / "m.txt"
        f.write_text("from file")
        with patch("ccm_core.tmux_cmd", return_value=""), pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "positional", "--file", str(f)])

    def test_send_unknown_flag_rejected(self, monkeypatch):
        self._patch_resolution(monkeypatch)
        with patch("ccm_core.tmux_cmd", return_value=""), pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--nope", "hi"])


class TestDeliveryPaneResolution:
    """Delivery-pane resolution.

    Window state is a pane aggregation (PERMIT > BUSY > IDLE >
    SHELL), but `send-keys -t <window>` lands in the ACTIVE pane.
    A split window with Claude idle in a side pane and an active
    bare zsh aggregates to IDLE; a send to the window would type the
    whole message into zsh as shell commands. The send targets the
    claude-hosting pane id directly."""

    # Two-pane window: %72 is the active zsh, %51 hosts claude
    # (pane shell pid 12077 with a claude child). A pane whose
    # foreground process is claude reports `claude` as
    # pane_current_command — `zsh` there would read as a Ctrl-Z'd
    # claude (SHELL) to detect_pane_state.
    _PANES_CLAUDE_INACTIVE = (
        "%72\t81413\t1\tzsh\n"
        "%51\t12077\t0\tclaude"
    )
    _PS_WITH_CLAUDE = (
        "61814 12077 61814 claude\n"
        "81718 81413 81718 zsh"
    )
    _PS_NO_CLAUDE = "81718 81413 81718 zsh"

    def _make_project(self, state="IDLE"):
        return ccm_core.Project(
            win_target="0:5", win_idx="5", name="demo",
            directory="/tmp/demo", state=state,
        )

    def _patch_resolution(self, monkeypatch, project, ps_text):
        monkeypatch.setattr(ccm_core, "tmux_query", lambda *a, **kw: "")
        monkeypatch.setattr(ccm_core, "require_session", lambda: "0")
        monkeypatch.setattr(
            ccm_core, "find_window",
            lambda sess, name: project.win_idx if name == project.name else None,
        )
        monkeypatch.setattr(
            ccm_core, "build_project_list", lambda fast=False: [project],
        )
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: ps_text)
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)

    def _tmux_stub(self, panes_output, capture_output="❯ "):
        calls = []

        def stub(*args):
            calls.append(tuple(args))
            if args and args[0] == "list-panes":
                return panes_output
            if args and args[0] == "capture-pane":
                return capture_output
            return ""
        return stub, calls

    def test_idle_send_targets_claude_pane_not_active_zsh(self, monkeypatch):
        """Window IDLE (from the side claude
        pane) while the active pane is a bare zsh. The literal body
        must go to the claude pane id, never to the window target
        (= active zsh pane)."""
        project = self._make_project(state="IDLE")
        self._patch_resolution(monkeypatch, project, self._PS_WITH_CLAUDE)
        stub, calls = self._tmux_stub(self._PANES_CLAUDE_INACTIVE)
        with patch("ccm_core.tmux_cmd", side_effect=stub):
            ccm_send.cmd_send(["demo", "hello"])
        assert ("send-keys", "-t", "%51", "-l", "--", "hello") in calls
        assert ("send-keys", "-t", "%51", "Enter") in calls
        # Nothing typed at the window target (active zsh pane).
        assert not any(
            c[0] == "send-keys" and c[2] == "0:5" for c in calls
        ), "keystrokes leaked to the window target / active shell pane"

    def test_shell_start_launches_in_active_shell_pane(self, monkeypatch):
        """SHELL window (no claude anywhere) + --start: the launch
        command goes to the ACTIVE pane — the pane the user is
        looking at — once it is confirmed to be a shell."""
        initial = self._make_project(state="SHELL")
        idle = self._make_project(state="IDLE")
        self._patch_resolution(monkeypatch, initial, self._PS_NO_CLAUDE)

        call_count = [0]
        def build(fast=False):
            call_count[0] += 1
            return [initial if call_count[0] == 1 else idle]
        monkeypatch.setattr(ccm_core, "build_project_list", build)
        monkeypatch.setattr("time.sleep", lambda _s: None)
        monkeypatch.setattr(ccm_send, "_start_composer_ready", lambda pane: True)
        clock = [0.0]
        monkeypatch.setattr(ccm_send.time, "time", lambda: clock[0])
        monkeypatch.setattr(ccm_send.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
        stub, calls = self._tmux_stub(self._PANES_CLAUDE_INACTIVE)
        # Claude runs there by the time the body goes.
        monkeypatch.setattr(ccm_send, "_recheck_delivery_state", lambda *a: "IDLE")
        with patch("ccm_core.tmux_cmd", side_effect=stub):
            _show_typed_body(monkeypatch, lambda: calls, "hi")
            ccm_send.cmd_send(["demo", "--start", "hi"])
        # A launch into an existing shell always resumes; only
        # `ccm add` ever types plain `claude`.
        assert ("send-keys", "-t", "%72",
                ccm_constants.CLAUDE_CMD, "Enter") in calls
        assert ("send-keys", "-t", "%72", "-l", "--", "hi") in calls

    def test_shell_start_never_types_into_the_editor_pane(self, monkeypatch):
        """SHELL window whose active pane runs vim (a claude-less
        pane reads SHELL regardless of its foreground): typing the
        launch command there would edit text, not start Claude. The
        shared launch path picks the single shell pane instead, as
        the dashboard's auto-start always has."""
        project = self._make_project(state="SHELL")
        self._patch_resolution(monkeypatch, project, self._PS_NO_CLAUDE)
        panes = "%72\t81413\t1\tvim\n%51\t12077\t0\tzsh"
        stub, calls = self._tmux_stub(panes)
        monkeypatch.setattr(ccm_send, "_wait_for_target_idle",
                            lambda *a, **k: "SHELL")
        with patch("ccm_core.tmux_cmd", side_effect=stub), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--start", "hi"])
        launches = [c for c in calls
                    if _is_launch(c)]
        assert [c[2] for c in launches] == ["%51"], (
            f"launch must go to the shell pane only: {launches}")

    def test_multiple_claude_panes_active_wins(self, monkeypatch):
        """Agent Teams split: two claude panes, active one hosts
        claude → deliver to the active pane."""
        project = self._make_project(state="IDLE")
        ps = (
            "61814 12077 61814 claude\n"
            "61999 81413 61999 claude"
        )
        self._patch_resolution(monkeypatch, project, ps)
        panes = "%72\t81413\t1\tclaude\n%51\t12077\t0\tzsh"
        stub, calls = self._tmux_stub(panes)
        with patch("ccm_core.tmux_cmd", side_effect=stub):
            ccm_send.cmd_send(["demo", "hello"])
        assert ("send-keys", "-t", "%72", "-l", "--", "hello") in calls

    def test_multiple_claude_panes_ambiguous_refused(self, monkeypatch):
        """Two claude panes and the active pane hosts neither: the
        delivery target is ambiguous — refuse instead of guessing
        (a wrong guess would inject a prompt into the wrong
        teammate's conversation)."""
        project = self._make_project(state="IDLE")
        ps = (
            "61814 12077 61814 claude\n"
            "61999 81413 61999 claude"
        )
        self._patch_resolution(monkeypatch, project, ps)
        panes = (
            "%70\t99999\t1\tzsh\n"
            "%72\t81413\t0\tzsh\n"
            "%51\t12077\t0\tzsh"
        )
        stub, calls = self._tmux_stub(panes)
        with patch("ccm_core.tmux_cmd", side_effect=stub), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "hello"])
        assert not any(
            c[0] == "send-keys" and c[3:] == ("-l", "--", "hello")
            for c in calls
        ), "literal payload leaked despite ambiguity refusal"

    def test_ambiguity_refusal_offers_the_sidekick_escape_hatch(
        self, monkeypatch, capsys
    ):
        """The refusal names CCM_IGNORE / the dashboard's `i` key.

        This is the ONE place ccm volunteers hiding a pane, chosen
        over a standing "this window has two claudes" hint precisely
        because a standing hint also reaches Agent Teams users, for
        whom hiding a teammate means losing its PERMIT. Deleting the
        line would leave a reader who hits the ambiguity with only
        "switch focus", which does not resolve it for good."""
        project = self._make_project(state="IDLE")
        ps = (
            "61814 12077 61814 claude\n"
            "61999 81413 61999 claude"
        )
        self._patch_resolution(monkeypatch, project, ps)
        stub, _calls = self._tmux_stub(
            "%70\t99999\t1\tzsh\n"
            "%72\t81413\t0\tzsh\n"
            "%51\t12077\t0\tzsh"
        )
        with patch("ccm_core.tmux_cmd", side_effect=stub), \
                pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "hello"])
        msg = capsys.readouterr().err
        assert "CCM_IGNORE" in msg
        assert "sidekick" in msg

    def test_ignoring_one_of_two_claude_panes_resolves_ambiguity(
        self, monkeypatch
    ):
        """The escape hatch the refusal advertises actually works.

        Same window as the refusal case, except %72 carries
        `@ccm_ignore`. It drops out of `live`, so a single claude
        pane remains and delivery resolves to it. Without this the
        advice above would be a promise the code does not keep."""
        project = self._make_project(state="IDLE")
        ps = (
            "61814 12077 61814 claude\n"
            "61999 81413 61999 claude"
        )
        self._patch_resolution(monkeypatch, project, ps)
        stub, calls = self._tmux_stub(
            "%70\t99999\t1\tzsh\t\n"
            "%72\t81413\t0\tclaude\t1\n"
            "%51\t12077\t0\tclaude\t"
        )
        with patch("ccm_core.tmux_cmd", side_effect=stub):
            ccm_send.cmd_send(["demo", "hello"])
        assert ("send-keys", "-t", "%51", "-l", "--", "hello") in calls
        assert not any(
            c[0] == "send-keys" and c[2] == "%72" for c in calls
        ), "delivered to the ignored sidekick pane"

    def test_pane_enumeration_failure_falls_back_to_window(self, monkeypatch):
        """list-panes returning nothing (tmux hiccup) must not break
        the send — fall back to the window target, matching the
        pre-resolution behaviour."""
        project = self._make_project(state="IDLE")
        self._patch_resolution(monkeypatch, project, self._PS_NO_CLAUDE)
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", "hello"])
        calls = [tuple(c.args) for c in mock_tmux.call_args_list]
        assert ("send-keys", "-t", "0:5", "-l", "--", "hello") in calls


class TestSendTrace:
    """`CCM_SEND_TRACE=1` opt-in mechanism that records every
    send-keys call to `$CCM_TMP_DIR/send-trace.log`. Used to diff
    sender intent vs receiver-perceived content when an operator
    reports a drop. The trace itself must:

      - Be inert when the env var is unset (no file created, no
        extra subprocess calls).
      - Be active when the env var is set (every send-keys logged,
        send-start / send-end markers bracket the loop).
      - Never block the send (file write errors are swallowed).
    """

    def _patch_resolution(self, monkeypatch, project=None, session="0"):
        if project is None:
            project = ccm_core.Project(
                win_target="0:5", win_idx="5", name="demo",
                directory="/tmp/demo", state="IDLE",
            )
        monkeypatch.setattr(ccm_core, "require_session", lambda: session)
        monkeypatch.setattr(
            ccm_core, "find_window",
            lambda sess, name: project.win_idx if name == project.name else None,
        )
        monkeypatch.setattr(
            ccm_core, "build_project_list", lambda fast=False: [project],
        )
        # See TestCmdSend._patch_resolution — _resolve_delivery_pane
        # must not shell out to the real ps.
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)
        return project

    def test_trace_off_creates_no_log(self, monkeypatch, tmp_path):
        """Default state — `CCM_SEND_TRACE` unset — leaves no trace
        artefact. Important because operators run `ccm send` in
        every interactive session; an always-on log file would
        balloon over time and could expose typed prompts to anyone
        reading $TMPDIR."""
        monkeypatch.delenv("CCM_SEND_TRACE", raising=False)
        monkeypatch.setattr(ccm_core, "CCM_TMP_DIR", str(tmp_path))
        self._patch_resolution(monkeypatch)
        with patch("ccm_core.tmux_cmd", return_value=""):
            ccm_send.cmd_send(["demo", "hello\nworld"])
        assert not (tmp_path / "send-trace.log").exists()

    def test_trace_on_records_each_send_keys_call(self, monkeypatch, tmp_path):
        """`CCM_SEND_TRACE=1` records:
          - pre-cancel  (the `-X cancel` cleanup),
          - send-start  (one marker with project / line / byte counts),
          - one line:N  per non-empty line,
          - one newline:N  between lines,
          - final-submit  (the closing Enter),
          - send-end  (closing marker).

        Each row is tab-separated `<unix-ts>\\t<target>\\t<label>\\t<keys-repr>`."""
        monkeypatch.setenv("CCM_SEND_TRACE", "1")
        monkeypatch.setattr(ccm_core, "CCM_TMP_DIR", str(tmp_path))
        self._patch_resolution(monkeypatch)
        with patch("ccm_core.tmux_cmd", return_value=""):
            ccm_send.cmd_send(["demo", "line1\nline2"])
        log = (tmp_path / "send-trace.log").read_text().splitlines()
        labels = [row.split("\t")[2] for row in log]
        assert "pre-cancel" in labels
        assert "send-start" in labels
        assert "line:0" in labels
        assert "newline:0" in labels
        assert "line:1" in labels
        assert "final-submit" in labels
        assert "send-end" in labels

    def test_trace_records_literal_line_content(self, monkeypatch, tmp_path):
        """The trace must preserve the literal text exactly as it was
        sent to `tmux send-keys -l <line>` — that's the whole point
        of capturing it. Embedded spaces, brackets, and non-ASCII
        must survive the `repr()` round-trip."""
        monkeypatch.setenv("CCM_SEND_TRACE", "1")
        monkeypatch.setattr(ccm_core, "CCM_TMP_DIR", str(tmp_path))
        self._patch_resolution(monkeypatch)
        payload = "  indented 【test】 日本語"
        with patch("ccm_core.tmux_cmd", return_value=""):
            ccm_send.cmd_send(["demo", payload])
        log = (tmp_path / "send-trace.log").read_text()
        # The line row should contain repr() of (`-l`, payload) tuple.
        assert repr(payload) in log
        assert "'-l'" in log

    @pytest.mark.parametrize("flag_value", ["0", "false", "off", "no", ""])
    def test_trace_off_for_negative_values(self, monkeypatch, tmp_path, flag_value):
        """`CCM_SEND_TRACE=0` (and other falsy spellings) must NOT
        enable tracing. Operators export the var globally for one
        debugging session and forget to unset it; reading falsy
        values as off keeps the leak window small."""
        monkeypatch.setenv("CCM_SEND_TRACE", flag_value)
        monkeypatch.setattr(ccm_core, "CCM_TMP_DIR", str(tmp_path))
        self._patch_resolution(monkeypatch)
        with patch("ccm_core.tmux_cmd", return_value=""):
            ccm_send.cmd_send(["demo", "hi"])
        assert not (tmp_path / "send-trace.log").exists()

    def test_trace_write_failure_does_not_block_send(self, monkeypatch, tmp_path):
        """The trace path being non-writable (disk full, permissions,
        $TMPDIR unwritable) must not break the actual send. The
        feature is diagnostic — its absence is acceptable, but
        breaking the message delivery would be a serious regression."""
        monkeypatch.setenv("CCM_SEND_TRACE", "1")
        # Point CCM_TMP_DIR at a file (not a directory) so open()
        # raises OSError on every trace attempt.
        bad_path = tmp_path / "not-a-dir"
        bad_path.write_text("blocker")
        monkeypatch.setattr(ccm_core, "CCM_TMP_DIR", str(bad_path))
        self._patch_resolution(monkeypatch)
        # The send itself must still complete (no exception).
        with patch("ccm_core.tmux_cmd", return_value="") as mock_tmux:
            ccm_send.cmd_send(["demo", "hi"])
        # Specifically: the literal send-keys still fired despite
        # the trace write failures.
        calls = [tuple(c.args) for c in mock_tmux.call_args_list]
        assert ("send-keys", "-t", "0:5", "-l", "--", "hi") in calls


class TestSendSelfDeliveryGuard:
    """`ccm send` resolves delivery to the Claude-hosting pane, so a
    Claude session addressing its OWN project resolves to the pane it
    is running in. Two things go wrong there: the body would be typed
    into the caller's own composer, and the state gate would consult a
    state the caller itself is producing — a session is BUSY *because*
    it is running the command, so the gate reports BUSY and appears to
    blame the target. The guard
    refuses with an explanation instead of a state verdict."""

    def _patch(self, monkeypatch, delivery_pane, caller_pane):
        monkeypatch.setattr(ccm_core, "caller_context",
                            lambda **kw: ("unknown", caller_pane or ""))
        project = ccm_core.Project(
            win_target="0:5", win_idx="5", name="demo",
            directory="/tmp/demo", state="BUSY",
        )
        monkeypatch.setattr(ccm_core, "require_session", lambda: "0")
        monkeypatch.setattr(ccm_core, "find_window",
                            lambda s, n: "5" if n == "demo" else None)
        monkeypatch.setattr(ccm_core, "build_project_list",
                            lambda fast=False: [project])
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")
        monkeypatch.setattr(ccm_send, "_resolve_delivery_pane",
                            lambda w: (delivery_pane, "claude"))
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)
        if caller_pane is None:
            monkeypatch.delenv("TMUX_PANE", raising=False)
        else:
            monkeypatch.setenv("TMUX_PANE", caller_pane)
        calls = []
        # Every pane and the window answer as window @5.
        monkeypatch.setattr(
            ccm_core, "tmux_cmd",
            lambda *a: calls.append(a) or (
                "@5" if a[:1] == ("display-message",) and "#{window_id}" in a
                else ""))
        return calls

    def test_sending_to_own_pane_is_refused(self, monkeypatch, capsys):
        calls = self._patch(monkeypatch, delivery_pane="%1", caller_pane="%1")
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "hello"])
        err = capsys.readouterr().err
        assert "IS this pane" in err
        assert not any("-l" in c for c in calls), \
            "the body must never be typed into the caller's own composer"

    def test_refusal_explains_the_busy_self_reference(self, monkeypatch,
                                                     capsys):
        """The point of the message: a caller that sees BUSY here is
        seeing itself, not the target. Saying so is the whole value —
        otherwise the state verdict misdirects."""
        self._patch(monkeypatch, delivery_pane="%1", caller_pane="%1")
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "hello"])
        err = capsys.readouterr().err
        assert "your own" in err and "BUSY" in err
        # And it points at the route that does work for a second agent.
        assert "ccm capture demo" in err

    def test_different_pane_in_same_window_still_sends(self, monkeypatch):
        """Only the caller's OWN pane is refused. A sidekick pane
        invoking `ccm send` for the Claude beside it is the supported
        path and must keep working."""
        calls = self._patch(monkeypatch, delivery_pane="%1",
                            caller_pane="%41")
        ccm_send.cmd_send(["demo", "--force", "hello"])
        assert any(c[:3] == ("send-keys", "-t", "%1") and "-l" in c
                   for c in calls)

    def test_guard_inactive_outside_tmux(self, monkeypatch):
        """No `$TMUX_PANE` (invoked outside tmux, e.g. from a script
        or MCP hook) → the guard cannot identify a caller and must not
        block anything."""
        calls = self._patch(monkeypatch, delivery_pane="%1",
                            caller_pane=None)
        ccm_send.cmd_send(["demo", "--force", "hello"])
        assert any(c[:3] == ("send-keys", "-t", "%1") and "-l" in c
                   for c in calls)


# Screens below are real 2.1.278 captures, trimmed: a prompt held
# for confirmation with the line the CLI says it in, one queued
# while the session was working, one the session took, and a draft
# typed into the composer after a send had landed.
_RULE = "─" * 40
_NOTICE = "  Removed 1 invisible character · review and press Enter to send"


def _screen(*above, composer):
    return "\n".join([*above, _RULE, composer, _RULE,
                      "  ⏵⏵ auto mode on (shift+tab to cycle)", ""])


HELD_FOR_CONFIRMATION = _screen(
    _NOTICE, composer="❯ Reply only REVIEW278_OK. AB")
HELD_NINE_REMOVED = _screen(
    "  Removed 9 invisible characters · review and press Enter to send",
    composer="❯ Reply only HOLD_OK. AB")
QUEUED_WHILE_WORKING = "\n".join([
    "· Thinking... (11s · ↓ 135 tokens)",
    "❯ Reply only REVIEW278_OK. AB",
    "  ctrl+x ctrl+s to send now",
    "",
    _RULE,
    "❯ Press up to edit queued messages",
    _RULE,
    "  ⏸ manual mode on · esc to interrupt",
    "",
])
TAKEN = _screen("❯ Reply only REVIEW278_OK. AB", "", "  REVIEW278_OK", "",
                composer="❯ ")
BARE = _screen(composer="❯ ")
DRAFT_AFTER_THE_SEND = _screen(
    "❯ Please reply only OK.", "", "  OK", "", composer="❯ reply only")
BODY_WITH_INVISIBLE = "Reply only REVIEW278_OK. A​B"
# A named session draws its name into the upper rule (2.1.304). The
# message was taken; an older rule further up the transcript must not
# become the composer's upper edge.
_NAMED_RULE = "─" * 30 + " Check the new release ─"
NAMED_MESSAGE = "Please review the attached notes and reply when done."
TAKEN_UNDER_A_NAMED_RULE = "\n".join([
    "⏺ an earlier answer", "", _RULE, "  a table border", "",
    "❯ " + NAMED_MESSAGE, "", "✶ Thinking… (2s)", "",
    _NAMED_RULE, "❯ ", _RULE,
    "  ⏵⏵ auto mode on (shift+tab to cycle)", "",
])


class TestHeldAfterSubmit:
    """Pressing Enter is a keystroke; the session taking the prompt
    is another thing, and the pane says which happened."""

    def _capture(self, monkeypatch, screens):
        """Hand out `screens` in order, repeating the last one for as
        long as the check keeps looking, and count the captures."""
        seen = list(screens)
        taken = []

        def capture(pane):
            screen = seen.pop(0) if len(seen) > 1 else seen[0]
            taken.append(screen)
            return screen, None
        monkeypatch.setattr(ccm_send, "capture_composer_snapshot", capture)
        monkeypatch.setattr(ccm_send.time, "sleep", lambda s: None)
        return taken

    def test_the_notice_is_what_it_reports(self, monkeypatch):
        self._capture(monkeypatch, [HELD_FOR_CONFIRMATION])
        assert ccm_send.held_after_submit("%51", timeout=0.2) == \
            "Removed 1 invisible character · review and press Enter to send"

    def test_a_hold_that_removed_nine_characters_is_no_different(self, monkeypatch):
        """How much was removed does not decide anything: a hold that
        removed nine characters is still a hold."""
        self._capture(monkeypatch, [HELD_NINE_REMOVED])
        assert ccm_send.held_after_submit("%51", timeout=0.2)

    @pytest.mark.parametrize("screen", [TAKEN, BARE, QUEUED_WHILE_WORKING, ""],
                             ids=["taken", "bare", "queued", "unreadable"])
    def test_without_the_notice_the_message_went(self, monkeypatch, screen):
        self._capture(monkeypatch, [screen])
        assert ccm_send.held_after_submit("%51", timeout=0.2) is None

    @pytest.mark.parametrize("screens, answer", [
        ([""], "unread"), (["", TAKEN], None),
        (["", HELD_FOR_CONFIRMATION],
         "Removed 1 invisible character · review and press Enter to send")],
        ids=["never", "then taken", "then held"])
    def test_a_pane_that_cannot_be_read_is_looked_at_again(
            self, monkeypatch, screens, answer):
        self._capture(monkeypatch, screens)
        assert ccm_send.held_after_submit(
            "%51", timeout=0.2, unread="unread") == answer

    def test_a_draft_typed_after_the_send_is_not_a_hold(self, monkeypatch):
        """The message was taken and answered, and `reply only` was
        typed afterwards. It is the message minus six characters, so a
        text comparison would call it the message held back."""
        self._capture(monkeypatch, [DRAFT_AFTER_THE_SEND])
        assert ccm_send.held_after_submit("%51", timeout=0.2) is None

    def test_a_taken_message_under_a_named_rule_is_not_a_hold(self, monkeypatch):
        """The prompt just sent is in the transcript and the composer
        is empty; the session's name sits in the upper rule."""
        taken = self._capture(monkeypatch, [TAKEN_UNDER_A_NAMED_RULE])
        assert ccm_send.held_after_submit(
            "%51", timeout=0.2, message=NAMED_MESSAGE) is None
        assert len(taken) == 1

    def test_the_notice_above_a_named_rule_is_a_hold(self, monkeypatch):
        held = "\n".join([_NOTICE, _NAMED_RULE, "❯ Reply only REVIEW278_OK. AB",
                          _RULE, "  ⏵⏵ auto mode on (shift+tab to cycle)", ""])
        self._capture(monkeypatch, [held])
        assert ccm_send.held_after_submit("%51", timeout=0.2) == _NOTICE.strip()

    def test_a_clear_composer_answers_on_the_first_capture(self, monkeypatch):
        """The ordinary send: one capture, no waiting."""
        taken = self._capture(monkeypatch, [TAKEN])
        assert ccm_send.held_after_submit("%51") is None
        assert len(taken) == 1

    def test_it_keeps_looking_while_something_is_in_the_composer(self, monkeypatch):
        """The notice takes a moment to appear, and the body is in
        the composer meanwhile."""
        typed_not_yet_judged = _screen(
            composer="❯ Reply only REVIEW278_OK. AB")
        self._capture(monkeypatch,
                      [typed_not_yet_judged, HELD_FOR_CONFIRMATION])
        assert ccm_send.held_after_submit("%51") is not None


class TestHeldAfterSubmitPassesWhatItCaptured:

    def test_a_dim_suggestion_under_the_notice_is_not_a_hold(self, monkeypatch):
        """The next-prompt suggestion is told from a draft by the
        capture's attributes, so they have to reach the reader. With
        them dropped, the notice's last moments over a suggestion
        read as a hold."""
        plain = _screen(_NOTICE, composer="\u276f try the next step")
        attributed = plain.replace("\u276f try the next step",
                                   "\u276f \x1b[2mtry the next step\x1b[0m")
        monkeypatch.setattr(ccm_send, "capture_composer_snapshot",
                            lambda pane: (plain, attributed))
        monkeypatch.setattr(ccm_send.time, "sleep", lambda s: None)
        assert ccm_send.held_after_submit("%51", timeout=0.2) is None


class TestHeldAfterSubmitInTime:
    """The same check against a clock: the notice is on screen for a
    few seconds only, so how often the pane is read, and for how
    long, decides whether it is seen. The pane here changes with the
    time, and `sleep` is what moves the time."""

    BODY_ONLY = _screen(composer="\u276f Reply only REVIEW278_OK. AB")

    def _world(self, monkeypatch, notice_from, notice_until):
        now = [0.0]
        captures = []
        monkeypatch.setattr(ccm_send.time, "time", lambda: now[0])
        monkeypatch.setattr(ccm_send.time, "sleep",
                            lambda s: now.__setitem__(0, now[0] + s))

        def capture(pane):
            captures.append(now[0])
            shown = notice_from <= now[0] < notice_until
            return (HELD_FOR_CONFIRMATION if shown else self.BODY_ONLY), None
        monkeypatch.setattr(ccm_send, "capture_composer_snapshot", capture)
        return captures

    def test_a_notice_drawn_a_moment_late_is_still_seen(self, monkeypatch):
        """A notice that appears a second late, and is gone at five,
        must be caught by the polling as configured."""
        self._world(monkeypatch, notice_from=1.0, notice_until=5.0)
        assert ccm_send.held_after_submit("%51") is not None

    def test_the_pane_is_read_more_than_once_a_second(self, monkeypatch):
        captures = self._world(monkeypatch, notice_from=99, notice_until=99)
        assert ccm_send.held_after_submit("%51") is None
        gaps = [b - a for a, b in zip(captures, captures[1:])]
        assert gaps and max(gaps) < 1.0

    def test_it_gives_up_at_the_timeout(self, monkeypatch):
        """With the default, which is what every caller uses: a send
        into a composer that stays occupied must not hang on it."""
        captures = self._world(monkeypatch, notice_from=99, notice_until=99)
        ccm_send.held_after_submit("%51")
        assert 2.0 <= captures[-1] < 3.0


class TestSendReportsWhatTheSessionTook:
    """End to end: `ccm send` must not report a delivery the target
    did not make, nor refuse one it did."""

    def _patch(self, monkeypatch, screen):
        project = ccm_core.Project(
            win_target="0:5", win_idx="5", name="demo",
            directory="/tmp/demo", state="IDLE",
        )
        monkeypatch.setattr(ccm_core, "require_session", lambda: "0")
        monkeypatch.setattr(ccm_core, "find_window",
                            lambda sess, name: project.win_idx)
        monkeypatch.setattr(ccm_core, "build_project_list",
                            lambda fast=False: [project])
        monkeypatch.setattr(ccm_core, "ps_snapshot",
                            lambda: "100 1 100 zsh 00:05\n")
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)
        from ccm_pane_state import PaneInfo
        pane = PaneInfo("%51", "12077", True, "claude", False, 12078)
        monkeypatch.setattr(ccm_send, "enumerate_window_panes",
                            lambda win, ps: [pane])
        monkeypatch.setattr(ccm_send, "detect_pane_state", lambda *a, **k: "IDLE")
        monkeypatch.setattr(ccm_send.time, "sleep", lambda s: None)
        keys = []
        monkeypatch.setattr(ccm_core, "tmux_cmd", lambda *a: keys.append(a) or "")

        def submitted():
            return any(c[-1] == "Enter" for c in keys if c[:1] == ("send-keys",))

        # Before the submit the composer is bare, as the pre-send draft
        # guard needs to see; afterwards it shows `screen`.
        monkeypatch.setattr(ccm_send, "capture_composer_snapshot",
                            lambda pane_id: (screen if submitted() else BARE,
                                             None))
        return keys

    @pytest.mark.parametrize("screen", [HELD_FOR_CONFIRMATION, HELD_NINE_REMOVED],
                             ids=["one-removed", "nine-removed"])
    def test_a_prompt_the_session_is_holding_is_reported_as_not_taken(
            self, monkeypatch, capsys, screen):
        keys = self._patch(monkeypatch, screen)
        with pytest.raises(SystemExit) as exit_info:
            ccm_send.cmd_send(["demo", "--now", BODY_WITH_INVISIBLE])
        assert exit_info.value.code not in (0, None)
        # One read: `readouterr` empties the buffers, so asking twice
        # checks the second question against nothing.
        captured = capsys.readouterr()
        assert "did not take the message" in captured.err
        assert "press Enter to send" in captured.err   # quotes what it saw
        assert "Sent to demo" not in captured.out
        # One Enter — the one that submitted. ccm does not confirm on
        # the sender's behalf.
        assert sum(1 for c in keys if c[:2] == ("send-keys", "-t")
                   and c[-1] == "Enter") == 1

    @pytest.mark.parametrize("screen", [TAKEN, DRAFT_AFTER_THE_SEND],
                             ids=["taken", "draft-typed-afterwards"])
    def test_a_prompt_the_session_took_is_reported_as_sent(
            self, monkeypatch, capsys, screen):
        self._patch(monkeypatch, screen)
        ccm_send.cmd_send(["demo", "--now", BODY_WITH_INVISIBLE])
        assert "Sent to demo" in capsys.readouterr().out

    def test_no_enter_does_not_claim_submission(self, monkeypatch, capsys):
        keys = self._patch(monkeypatch, TAKEN)
        ccm_send.cmd_send(["demo", "--now", "--no-enter", BODY_WITH_INVISIBLE])
        assert not any(c[-1] == "Enter" for c in keys if c[:1] == ("send-keys",))
        out = capsys.readouterr().out
        assert "Enter not sent" in out and "Check the input box" in out
        assert "Sent to" not in out


class TestSendPreTypeRecheck:
    """TOCTOU guard: the initial state gate runs on a
    `build_project_list` snapshot, and the interactive confirmation
    prompt can block for any length of time. If the target
    transitions to PERMIT while the operator reads the preview, the
    stale verdict would type the message into the permission dialog
    — breaking the "PERMIT never receives keystrokes" safety story.
    `_recheck_delivery_state` re-detects the delivery pane's raw
    state immediately before typing and aborts on danger."""

    def _pane(self, pane_id="%51", pid="12077", command="claude",
              claude=True):
        from ccm_pane_state import PaneInfo
        return PaneInfo(pane_id, pid, True, command, False,
                        int(pid) + 1 if claude else None)

    def _patch(self, monkeypatch, recheck_state, project_state="IDLE",
               interactive=False, pane_command="claude", pane_claude=True):
        """Stub resolution so the initial gate sees `project_state`,
        and the pre-type re-check sees `recheck_state`. Returns the
        list of tmux_cmd call args."""
        project = ccm_core.Project(
            win_target="0:5", win_idx="5", name="demo",
            directory="/tmp/demo", state=project_state,
        )
        monkeypatch.setattr(ccm_core, "require_session", lambda: "0")
        monkeypatch.setattr(
            ccm_core, "find_window",
            lambda sess, name: project.win_idx if name == project.name else None,
        )
        monkeypatch.setattr(
            ccm_core, "build_project_list", lambda fast=False: [project],
        )
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "100 1 100 zsh 00:05\n")
        monkeypatch.setattr("sys.stdin.isatty", lambda: interactive)
        monkeypatch.setattr("sys.stdout.isatty", lambda: interactive)
        panes = ([] if recheck_state is None
                 else [self._pane(command=pane_command, claude=pane_claude)])
        monkeypatch.setattr(ccm_send, "enumerate_window_panes",
                            lambda win, ps: panes)
        # `launch_claude` (the --start path) reads the window through
        # its own import of the same helper.
        monkeypatch.setattr(ccm_window, "enumerate_window_panes",
                            lambda win, ps: panes)
        monkeypatch.setattr(ccm_send, "detect_pane_state",
                            lambda *a, **k: recheck_state)
        calls = []
        monkeypatch.setattr(ccm_core, "tmux_cmd",
                            lambda *a: calls.append(a) or "")
        return calls

    def _literal_sent(self, calls, message="hello"):
        return any(
            c[:3] == ("send-keys", "-t", "%51") and "-l" in c
            and message in c
            for c in calls
        )

    def _subagent_only(self, monkeypatch, value):
        asked = []

        def only(d, s):
            asked.append((d, s))
            return value
        monkeypatch.setattr(ccm_send.ccm_signals, "permit_is_subagent_only", only)
        return asked

    def test_a_subagent_only_permit_sends_to_an_idle_screen(self, monkeypatch):
        calls = self._patch(monkeypatch, "IDLE", project_state="PERMIT")
        monkeypatch.setattr(ccm_send, "capture_pane_rows", lambda pane: ["❯ "])
        asked = self._subagent_only(monkeypatch, True)
        ccm_send.cmd_send(["demo", "--now", "hello"])
        assert asked == [("/tmp/demo", "")]
        assert self._literal_sent(calls)

    def test_a_subagent_only_permit_on_an_empty_screen_is_refused(
            self, monkeypatch):
        calls = self._patch(monkeypatch, "IDLE", project_state="PERMIT")
        self._subagent_only(monkeypatch, True)
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls)

    def test_a_subagent_only_permit_with_a_dialog_on_screen_is_refused(
            self, monkeypatch):
        calls = self._patch(monkeypatch, "PERMIT", project_state="PERMIT")
        self._subagent_only(monkeypatch, True)
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--force", "--now", "hello"])
        assert not self._literal_sent(calls)

    def test_a_subagent_only_permit_on_a_busy_screen_reads_as_busy(
            self, monkeypatch, capsys):
        calls = self._patch(monkeypatch, "BUSY", project_state="PERMIT")
        self._subagent_only(monkeypatch, True)
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls)
        assert "BUSY" in capsys.readouterr().err

    def test_a_subagent_only_permit_on_an_unreadable_screen_is_refused(
            self, monkeypatch):
        calls = self._patch(monkeypatch, None, project_state="PERMIT")
        self._subagent_only(monkeypatch, True)
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--force", "--now", "hello"])
        assert not self._literal_sent(calls)

    def _screens(self, monkeypatch, *seen):
        seq = list(seen)
        monkeypatch.setattr(ccm_send, "_recheck_delivery_state",
                            lambda w, p: seq.pop(0))
        return seq

    def _typed_anything(self, calls):
        return any(c[:3] == ("send-keys", "-t", "%51") and "-X" not in c
                   for c in calls)

    @pytest.mark.parametrize("final", [None, "PERMIT"])
    def test_a_subagent_only_bypass_needs_the_screen_again_before_typing(
            self, monkeypatch, final):
        calls = self._patch(monkeypatch, "IDLE", project_state="PERMIT")
        self._subagent_only(monkeypatch, True)
        left = self._screens(monkeypatch, "IDLE", final)
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--force", "--now", "hello"])
        assert left == []
        assert not self._typed_anything(calls)

    def test_a_subagent_only_bypass_that_turns_busy_is_refused(self, monkeypatch):
        calls = self._patch(monkeypatch, "IDLE", project_state="PERMIT")
        self._subagent_only(monkeypatch, True)
        self._screens(monkeypatch, "IDLE", "BUSY")
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._typed_anything(calls)

    def test_a_subagent_only_bypass_on_a_busy_screen_forced_still_needs_the_screen(
            self, monkeypatch):
        calls = self._patch(monkeypatch, "BUSY", project_state="PERMIT")
        self._subagent_only(monkeypatch, True)
        self._screens(monkeypatch, "BUSY", None)
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--force", "--now", "hello"])
        assert not self._typed_anything(calls)

    def test_a_subagent_only_bypass_queues_by_default_when_unreadable(
            self, monkeypatch):
        calls = self._patch(monkeypatch, "IDLE", project_state="PERMIT")
        self._subagent_only(monkeypatch, True)
        self._screens(monkeypatch, "IDLE", None)
        queued = []
        monkeypatch.setattr(ccm_send, "_queue_message",
                            lambda *a: queued.append(a))
        ccm_send.cmd_send(["demo", "hello"])
        assert len(queued) == 1
        assert not self._typed_anything(calls)

    def test_an_ordinary_idle_send_needs_only_the_last_screen(
            self, monkeypatch):
        calls = self._patch(monkeypatch, "IDLE", project_state="IDLE")
        self._screens(monkeypatch, None)
        ccm_send.cmd_send(["demo", "--now", "hello"])
        assert self._literal_sent(calls)

    def test_the_main_conversations_permit_is_refused_on_an_idle_screen(
            self, monkeypatch):
        calls = self._patch(monkeypatch, "IDLE", project_state="PERMIT")
        self._subagent_only(monkeypatch, False)
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--force", "--now", "hello"])
        assert not self._literal_sent(calls)

    def test_recheck_permit_after_confirmation_refused(
        self, monkeypatch, capsys,
    ):
        """The gate sees IDLE, the operator confirms
        ("y") after the target has transitioned to PERMIT. Without
        the re-check the body would land in the dialog."""
        calls = self._patch(monkeypatch, "PERMIT", interactive=True)
        monkeypatch.setattr("builtins.input", lambda _prompt="": "y")
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls), \
            "body typed into a PERMIT dialog after confirmation"
        assert "PERMIT" in capsys.readouterr().err

    def test_recheck_permit_refused_even_with_force(self, monkeypatch):
        """--force overrides BUSY, never PERMIT — also on re-check."""
        calls = self._patch(monkeypatch, "PERMIT")
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--force", "--now", "hello"])
        assert not self._literal_sent(calls)

    def test_recheck_shell_refused(self, monkeypatch):
        """Claude exited between the gate and the send: the body
        would be typed into a bare shell."""
        calls = self._patch(monkeypatch, "SHELL")
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls)

    @pytest.mark.parametrize("comes_back", [True, False])
    @pytest.mark.parametrize("meanwhile", ["SHELL", None])
    def test_a_shell_after_start_must_show_claude_before_the_body(
            self, monkeypatch, comes_back, meanwhile):
        """Claude can be missing from the process list for a moment
        after its launch, or have exited again; the panes can also be
        unreadable then."""
        calls = self._patch(monkeypatch, "SHELL", project_state="SHELL",
                            pane_command="zsh", pane_claude=False)
        monkeypatch.setattr(ccm_core, "tmux_query", lambda *a, **kw: "")
        monkeypatch.setattr(ccm_send, "_wait_for_target_idle",
                            lambda *a, **k: "IDLE")
        clock = [0.0]
        monkeypatch.setattr(ccm_send.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(ccm_send.time, "sleep",
                            lambda s: clock.__setitem__(0, clock[0] + s))
        monkeypatch.setattr(
            ccm_send, "_recheck_delivery_state",
            lambda *a: ("SHELL" if clock[0] == 0
                        else "IDLE" if comes_back and clock[0] > 1
                        else meanwhile))
        _show_typed_body(monkeypatch, lambda: calls, "hi")
        if comes_back:
            ccm_send.cmd_send(["demo", "--start", "hi"])
        else:
            with pytest.raises(SystemExit):
                ccm_send.cmd_send(["demo", "--start", "--now", "hi"])
        assert self._literal_sent(calls, "hi") is comes_back

    def test_recheck_busy_refused_without_force(self, monkeypatch, capsys):
        """A target that became BUSY during confirmation gets the
        same policy as the initial gate: refuse without --force."""
        calls = self._patch(monkeypatch, "BUSY")
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls)
        assert "mix with Claude's current turn" in capsys.readouterr().err

    def test_recheck_busy_refusal_for_no_enter_names_force(
            self, monkeypatch, capsys):
        calls = self._patch(monkeypatch, "BUSY")
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--no-enter", "hello"])
        assert not self._literal_sent(calls)
        err = capsys.readouterr().err
        assert "became BUSY" in err
        assert "--force" in err
        assert "without submitting" in err

    def test_recheck_busy_sends_with_force(self, monkeypatch):
        calls = self._patch(monkeypatch, "BUSY")
        ccm_send.cmd_send(["demo", "--force", "hello"])
        assert self._literal_sent(calls)

    def test_recheck_idle_proceeds(self, monkeypatch):
        """Sanity: when the re-check agrees with the gate, the send
        goes through unchanged."""
        calls = self._patch(monkeypatch, "IDLE")
        ccm_send.cmd_send(["demo", "hello"])
        assert self._literal_sent(calls)

    def test_recheck_unresolvable_fails_open(self, monkeypatch):
        """Pane enumeration failing at re-check time (tmux hiccup)
        must not break an ordinary send — it falls back the same way the
        delivery-pane resolution does."""
        calls = self._patch(monkeypatch, None)
        ccm_send.cmd_send(["demo", "hello"])
        # Delivery resolution also fell back to the window target.
        assert any(
            c[:3] == ("send-keys", "-t", "0:5") and "-l" in c
            for c in calls
        )


class TestDeliveryVerification:
    """`_body_landed` decides whether a typed body actually reached
    the composer. Its answer is reported to the caller as delivered
    or not, so a false negative is as costly as a false positive: it
    invites a resend of a message that is already there."""

    @staticmethod
    def _cap(text):
        def tmux(*args):
            return text if args[0] == "capture-pane" else ""
        return tmux

    def test_wrapped_signature_still_counts_as_landed(self, monkeypatch):
        """The composer wraps the body to its own width, and the
        break lands wherever the width falls — mid-word, or
        mid-sentence in a language written without spaces. A
        signature straddling the break is absent as a substring while
        sitting in plain view, and the send would report a delivery
        it could not confirm."""
        sig = ("the quick brown fox jumps over the lazy dog",)
        wrapped = ("  the quick brown fox jumps\n"
                   "  over the lazy dog\n")
        monkeypatch.setattr(ccm_core, "tmux_cmd", self._cap(wrapped))
        assert ccm_send._body_landed("0:5", sig)

    def test_absent_body_is_still_absent(self, monkeypatch):
        sig = ("the quick brown fox jumps over the lazy dog",)
        monkeypatch.setattr(ccm_core, "tmux_cmd",
                            self._cap("nothing of the sort here\n"))
        assert not ccm_send._body_landed("0:5", sig)

    def test_whitespace_only_difference_does_not_invent_a_match(
            self, monkeypatch):
        """Flattening whitespace must not make unrelated text match:
        the comparison drops spacing, not characters."""
        sig = ("alpha beta gamma delta epsilon zeta",)
        monkeypatch.setattr(ccm_core, "tmux_cmd",
                            self._cap("alpha beta gamma delta\n"))
        assert not ccm_send._body_landed("0:5", sig)


class TestComposerDraftGuard:
    """The composer-draft guard: state detection cannot see a
    half-typed draft (raw IDLE matches `^❯\\s`, which a composer
    holding text also satisfies), so `cmd_send` reads the composer
    line itself immediately before typing and refuses while a draft
    is present. Without it, the message merges into the user's
    in-progress text and the committing Enter submits the mix.

    These tests drive the refusal through `--now`; with the default
    spool behaviour the same draft queues the message instead
    (covered in tests/test_spool.py)."""

    def _patch(self, monkeypatch, capture, project_state="IDLE"):
        """Stub the gate to `project_state` and every capture-pane
        read to `capture` (a string, or a callable taking the tmux
        args for alt-screen variants). Returns the tmux call list."""
        project = ccm_core.Project(
            win_target="0:5", win_idx="5", name="demo",
            directory="/tmp/demo", state=project_state,
        )
        monkeypatch.setattr(ccm_core, "require_session", lambda: "0")
        monkeypatch.setattr(
            ccm_core, "find_window",
            lambda sess, name: project.win_idx if name == project.name else None,
        )
        monkeypatch.setattr(
            ccm_core, "build_project_list", lambda fast=False: [project],
        )
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")
        monkeypatch.setattr("sys.stdin.isatty", lambda: False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: False)
        # The pre-type re-check agrees with the gate; the guard under
        # test is the composer read, not the state re-check.
        monkeypatch.setattr(ccm_send, "_recheck_delivery_state",
                            lambda *a: project_state)
        calls = []

        def tmux(*args):
            calls.append(args)
            if args[0] == "capture-pane":
                return capture(args) if callable(capture) else capture
            return ""

        monkeypatch.setattr(ccm_core, "tmux_cmd", tmux)
        return calls

    @staticmethod
    def _literal_sent(calls):
        return any("-l" in c for c in calls if c[0] == "send-keys")

    def test_composer_uses_a_non_breaking_space(self):
        """The composer renders a NO-BREAK SPACE after the prompt
        glyph, not an ordinary one.
        `\\s` covers it — pinned so a future tightening to a literal
        space cannot silently stop seeing every draft."""
        import ccm_constants
        assert ccm_composer.PATTERN_COMPOSER_DRAFT.match("\u276f\u00a0text")

    def test_doubled_glyph_mode_line_is_not_a_draft(self):
        """Older builds render the accept-edits mode as `❯❯ …` at line
        start. The prompt glyph doubled is a mode line, not a draft —
        the composer always puts a space after its single glyph."""
        import ccm_constants
        assert not ccm_composer.PATTERN_COMPOSER_DRAFT.match(
            "❯❯ accept edits on")
        assert ccm_composer.PATTERN_COMPOSER_DRAFT.match("❯ a draft")

    def test_draft_refuses_and_never_types(self, monkeypatch, capsys):
        calls = self._patch(monkeypatch,
                            composer_screen("❯ half-typed thought"))
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls), \
            "body typed over a half-typed draft"
        err = capsys.readouterr().err
        # The refusal names what is sitting in the composer, so the
        # operator can tell whose draft it is.
        assert "half-typed thought" in err

    def test_bare_composer_proceeds(self, monkeypatch):
        """The normal IDLE screen: bare `❯` prompt, status line below.
        No draft → the send proceeds."""
        calls = self._patch(
            monkeypatch,
            "  ⎿  Tip: example tip line\n"
            "❯ \n"
            "  /tmp/demo  main  ·  ctx 42%\n",
        )
        ccm_send.cmd_send(["demo", "--now", "hello"])
        assert self._literal_sent(calls)

    def test_prompt_in_the_scrollback_is_not_a_draft(self, monkeypatch):
        """Claude Code draws a SUBMITTED prompt into the transcript
        with the same `❯` glyph the composer uses. Reading the pane
        top-down and taking the first hit therefore calls the user's
        previous message a draft, and refuses every send for as long
        as one is on screen — which is nearly always."""
        calls = self._patch(
            monkeypatch,
            composer_screen("❯ ", scrollback=True),
        )
        ccm_send.cmd_send(["demo", "--now", "hello"])
        assert self._literal_sent(calls), \
            "an old prompt on screen blocked a send into a bare composer"

    @staticmethod
    def _named_screen(composer_row):
        rule = "─" * 80
        return "\n".join([
            "⏺ an earlier answer", "", rule, "  a table border", "",
            "❯ a prompt sent earlier", "⏺ and its response", "",
            "─" * 60 + " Check the new release ─", composer_row, rule,
            "  /tmp/demo  main  Opus 5  ctx 42%", "",
        ])

    def test_named_session_bare_composer_proceeds(self, monkeypatch):
        """The session's name in the upper rule leaves an older rule
        as the nearest plain one; the prompt below it is history."""
        calls = self._patch(monkeypatch, self._named_screen("❯ "))
        ccm_send.cmd_send(["demo", "--now", "hello"])
        assert self._literal_sent(calls)

    @pytest.mark.parametrize("typed_rule", [
        "  " + "─" * 30 + " Check the new release ─",
        "  " + "─" * 60,
    ], ids=["named", "plain"])
    def test_rule_typed_into_a_draft_is_not_its_edge(self, monkeypatch,
                                                     capsys, typed_rule):
        """A rule-shaped line typed into a multi-line draft is an
        indented continuation row, not the composer's upper rule."""
        rule = "─" * 60
        calls = self._patch(monkeypatch, "\n".join([
            rule, "❯ Please review this section:", typed_rule,
            "  unfinished notes", rule, "  status", ""]))
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls)
        assert "Please review this section" in capsys.readouterr().err

    def test_named_session_is_ready_for_start(self, monkeypatch):
        screen = self._named_screen("❯ ")
        monkeypatch.setattr(ccm_send, "capture_composer_snapshot",
                            lambda pane: (screen, None))
        assert ccm_send._start_composer_ready("%1")

    def test_named_session_draft_refuses(self, monkeypatch, capsys):
        calls = self._patch(monkeypatch,
                            self._named_screen("❯ half-typed thought"))
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls)
        assert "half-typed thought" in capsys.readouterr().err

    @pytest.mark.parametrize("force", [[], ["--force"]])
    def test_a_dialog_on_the_draft_screen_is_not_typed_into(self, monkeypatch, force):
        """The state check may have read an earlier screen, or none."""
        calls = self._patch(
            monkeypatch,
            "❯ a prompt sent earlier\n"
            "\n"
            + "\u2500" * 80 + "\n"
            " ❯ 1. Yes\n"
            " Esc to cancel \u00b7 Tab to amend\n",
        )
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", *force, "hello"])
        assert not self._literal_sent(calls)

    @pytest.mark.parametrize("args", [["--now"], ["--force", "--now"], ["--no-enter"]])
    def test_a_screen_that_stays_unreadable_is_not_typed_into(
            self, monkeypatch, blind_screen, capsys, args):
        """Neither a draft nor a dialog would be seen on it."""
        calls = self._patch(monkeypatch, "")
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", *args, "hello"])
        assert not self._literal_sent(calls)
        assert "could not be read" in capsys.readouterr().err

    def test_a_message_for_an_unreadable_screen_is_queued(
            self, monkeypatch, blind_screen):
        calls = self._patch(monkeypatch, "")
        queued = []
        monkeypatch.setattr(ccm_send, "_queue_message", lambda *a: queued.append(a))
        ccm_send.cmd_send(["demo", "hello"])
        assert queued == [("demo", "hello", "target screen unreadable")]
        assert not self._literal_sent(calls)

    def test_force_into_a_busy_target_needs_the_last_screen_too(
            self, monkeypatch, blind_screen):
        calls = self._patch(monkeypatch, "", project_state="BUSY")
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--force", "--now", "hello"])
        assert not self._literal_sent(calls)

    def test_a_subagents_permit_needs_the_last_screen_too(
            self, monkeypatch, blind_screen):
        calls = self._patch(monkeypatch, "", project_state="PERMIT")
        monkeypatch.setattr(ccm_send.ccm_signals, "permit_is_subagent_only",
                            lambda d, s: True)
        monkeypatch.setattr(ccm_send, "_recheck_delivery_state", lambda *a: "IDLE")
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls)

    def test_a_screen_read_at_the_second_try_is_used(self, monkeypatch, blind_screen):
        screens = iter(["", "", "", ""])
        calls = self._patch(
            monkeypatch, lambda args: next(screens, composer_screen("\u276f ")))
        ccm_send.cmd_send(["demo", "--now", "hello"])
        assert self._literal_sent(calls)

    @pytest.mark.parametrize("shown", [
        "Allow?\n \u276f 1. Yes\n Enter to confirm \u00b7 Esc to cancel",
        composer_screen("\u276f typed meanwhile")])
    def test_the_last_screen_read_before_typing_decides(self, monkeypatch, shown):
        """However many earlier ones showed an empty input box."""
        seen = []

        def reads(until):
            def capture(args):
                seen.append(args)
                return composer_screen("\u276f ") if len(seen) < until else shown
            return capture
        calls = self._patch(monkeypatch, reads(10**6))
        ccm_send.cmd_send(["demo", "--now", "hello"])
        first_key = next(i for i, c in enumerate(calls)
                         if c[0] == "send-keys" and "-l" in c)
        looks = sum(c[0] == "capture-pane" for c in calls[:first_key])
        seen.clear()
        calls = self._patch(monkeypatch, reads(looks))
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls)

    def test_draft_found_via_alternate_screen(self, monkeypatch):
        """When the normal capture comes back empty the guard retries
        against the alternate screen before giving up — a draft
        visible only there must still refuse."""
        def capture(args):
            if "-a" in args:
                return composer_screen("❯ draft on the alt screen")
            return ""
        calls = self._patch(monkeypatch, capture)
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls)

    def test_multiline_draft_detected_from_first_row(self, monkeypatch,
                                                     capsys):
        """A multi-line draft carries the `❯` prompt on its first
        row; that row alone must trigger the refusal."""
        calls = self._patch(monkeypatch, composer_screen(
            "❯ first line of a draft", "  continuation"))
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls)
        assert "first line of a draft" in capsys.readouterr().err

    def test_draft_refused_even_with_force_on_busy(self, monkeypatch,
                                                   capsys):
        """`--force` licenses queueing into a BUSY turn — it does not
        license merging into the user's draft. Uniform refusal."""
        calls = self._patch(monkeypatch,
                            composer_screen("❯ do not touch this"),
                            project_state="BUSY")
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--force", "--now", "hello"])
        assert not self._literal_sent(calls)
        # The guard read the composer AFTER the defensive mode-cancel,
        # so the capture reflects the live composer, not copy-mode
        # scrollback.
        cancel_i = next(i for i, c in enumerate(calls)
                        if c == ("send-keys", "-t", "0:5", "-X", "cancel"))
        capture_i = next(i for i, c in enumerate(calls)
                         if c[0] == "capture-pane")
        assert cancel_i < capture_i

    def test_fragment_is_capped_in_the_refusal(self, monkeypatch, capsys):
        """A long draft is quoted capped, so the refusal stays a
        readable one-liner instead of flooding the terminal."""
        long_draft = "❯ " + "x" * 120
        calls = self._patch(monkeypatch, composer_screen(long_draft))
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls)
        err = capsys.readouterr().err
        # The cap is 60 chars of the whole stripped line, so the
        # `❯ ` prefix leaves room for 58 x's plus the ellipsis.
        assert "x" * 58 in err and "x" * 59 not in err
        assert "..." in err

    def test_dim_suggestion_is_not_a_draft(self, monkeypatch):
        """Claude Code draws a next-prompt SUGGESTION into the composer
        after a turn ends — the exact moment a send is meant to land —
        with the same `❯` line shape as a draft but entirely dim
        (SGR 2). A plain capture drops the attribute, so only the
        `-e` capture can tell it from a draft. The suggestion vanishes
        on the first keystroke, so it must never refuse a send."""
        ghost = "\x1b[39m❯ \x1b[2mnow try http://example.com/ and compare\x1b[0m"

        def capture(args):
            if "-e" in args:
                return composer_screen(ghost)
            return composer_screen("❯ now try http://example.com/ and compare")
        calls = self._patch(monkeypatch, capture)
        ccm_send.cmd_send(["demo", "--now", "hello"])
        assert self._literal_sent(calls), \
            "Claude's dim suggestion was mistaken for a draft"

    def test_dim_mixed_with_plain_text_is_a_draft(self, monkeypatch):
        """Only an ENTIRELY dim fragment is the suggestion. A genuine
        draft with a dim fragment mixed in keeps the draft verdict —
        the safe side."""
        mixed = "\x1b[39m❯ real words \x1b[2mthen a dim tail\x1b[0m"

        def capture(args):
            if "-e" in args:
                return composer_screen(mixed)
            return composer_screen("❯ real words then a dim tail")
        calls = self._patch(monkeypatch, capture)
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls)

    def test_unreadable_attribute_capture_uses_unreadable_composer_policy(
        self, monkeypatch, blind_screen
    ):
        """Without a readable snapshot there is no draft observation to merge."""
        def capture(args):
            if "-e" in args:
                return ""
            return composer_screen("❯ half-typed thought")
        calls = self._patch(monkeypatch, capture)
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--now", "hello"])
        assert not self._literal_sent(calls)


class TestControlCharacters:
    """`send-keys -l` types every character as a key, so a body holding
    `\\r`, ESC, `^C`, ... would press keys the sender never wrote:
    submit extra prompts, interrupt the target, or quit its Claude and
    reach the shell behind it. Bodies are refused before any key."""

    @pytest.mark.parametrize("char", [
        "\x00", "\r", "\x1b", "\x03", "\x15", "\x7f", "\x9b"])
    def test_clean_message_refuses_control_characters(self, char):
        with pytest.raises(ValueError, match="control character"):
            ccm_send.clean_message(f"first\nsecond{char}third")

    def test_tabs_expand_to_the_next_four_column_stop(self):
        assert ccm_send.clean_message("a\tb\nabc\tc\n\td") == "a   b\nabc c\n    d"

    def test_a_lone_carriage_return_in_a_message_file_is_refused(
            self, monkeypatch, capsys, tmp_path):
        path = tmp_path / "body.txt"
        path.write_bytes(b"first\rsecond")
        def no_tmux(*a, **k):
            pytest.fail("cmd_send reached tmux with a control character")
        monkeypatch.setattr(ccm_core, "tmux_cmd", no_tmux)
        monkeypatch.setattr(ccm_send, "_send_keys", no_tmux)
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", "--file", str(path)])
        assert "control character" in capsys.readouterr().err

    def test_clean_message_keeps_ordinary_text(self):
        text = "line one\r\nline\ttwo\n日本語 ✅ zero​width"
        assert ccm_send.clean_message(text) == (
            "line one\nline    two\n日本語 ✅ zero​width")

    @pytest.mark.parametrize("line", ["then\x1b[2Jgone", "a\tb"])
    def test_type_body_refuses_before_the_first_key(self, monkeypatch, line):
        keys = []
        monkeypatch.setattr(ccm_send, "_send_keys", lambda *a, **k: keys.append(a))
        with pytest.raises(ValueError):
            ccm_send._type_body("%1", ["fine", line])
        assert keys == []

    @pytest.mark.parametrize("body", ["one\rtwo", "stop\x03\x03now", "esc\x1b"])
    def test_cmd_send_refuses_before_resolving_the_target(
            self, monkeypatch, capsys, body):
        def no_tmux(*a, **k):
            pytest.fail("cmd_send reached tmux with a control character")
        monkeypatch.setattr(ccm_core, "tmux_cmd", no_tmux)
        monkeypatch.setattr(ccm_send, "_send_keys", no_tmux)
        with pytest.raises(SystemExit):
            ccm_send.cmd_send(["demo", body])
        assert "control character" in capsys.readouterr().err
