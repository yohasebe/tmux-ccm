"""Tests for ccm_commands.

Auto-split from test_ccm_core.py. Shared fixtures + helpers
(write_jsonl, make_ps_lines, real_activity_record, system_record,
iso_ts) live in conftest.py; import them here when used.
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from unittest.mock import patch, MagicMock, call

import pytest

import ccm_core
import ccm_activity
import ccm_agentview
import ccm_canaries
import ccm_commands
import ccm_presentation
import ccm_constants
import ccm_detection
import ccm_jsonl
import ccm_notify
import ccm_pane_state
import ccm_render
import ccm_rules
import ccm_runtime
import ccm_send
import ccm_signals
import ccm_snapshot
import ccm_window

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

class TestCmdErrors:
    """`ccm errors [--clear]` reads the silent-exception log."""

    def test_no_log_prints_friendly_message(self, tmp_path, capsys):
        log_path = tmp_path / "errors.log"
        prev_path = tmp_path / "errors.log.1"
        with patch.object(ccm_core, "CCM_ERRORS_LOG", str(log_path)), \
                patch.object(ccm_core, "CCM_ERRORS_LOG_PREV", str(prev_path)):
            ccm_commands.cmd_errors([])
        out = capsys.readouterr().out
        assert "No silent-caught errors logged." in out

    def test_prints_records_in_chronological_order(self, tmp_path, capsys):
        log_path = tmp_path / "errors.log"
        prev_path = tmp_path / "errors.log.1"
        prev_path.write_text(json.dumps({
            "ts": 1000, "scope": "older_scope",
            "type": "ValueError", "msg": "older",
            "traceback": "  File 'x', line 1\n    foo\n",
        }) + "\n")
        log_path.write_text(json.dumps({
            "ts": 2000, "scope": "newer_scope",
            "type": "RuntimeError", "msg": "newer",
            "traceback": "",
        }) + "\n")
        with patch.object(ccm_core, "CCM_ERRORS_LOG", str(log_path)), \
                patch.object(ccm_core, "CCM_ERRORS_LOG_PREV", str(prev_path)):
            ccm_commands.cmd_errors([])
        out = capsys.readouterr().out
        # Older first
        assert out.find("older_scope") < out.find("newer_scope")
        assert "ValueError: older" in out
        assert "RuntimeError: newer" in out
        # Indented traceback line
        assert "    File 'x', line 1" in out

    def test_clear_removes_both_files(self, tmp_path, capsys):
        log_path = tmp_path / "errors.log"
        prev_path = tmp_path / "errors.log.1"
        log_path.write_text("garbage")
        prev_path.write_text("garbage")
        with patch.object(ccm_core, "CCM_ERRORS_LOG", str(log_path)), \
                patch.object(ccm_core, "CCM_ERRORS_LOG_PREV", str(prev_path)):
            ccm_commands.cmd_errors(["--clear"])
        assert not log_path.exists()
        assert not prev_path.exists()
        assert "cleared" in capsys.readouterr().out.lower()

    def test_malformed_lines_skipped(self, tmp_path, capsys):
        log_path = tmp_path / "errors.log"
        prev_path = tmp_path / "errors.log.1"
        log_path.write_text(
            "not-json\n"
            + json.dumps({"ts": 1, "scope": "ok", "type": "X", "msg": "y"}) + "\n"
        )
        with patch.object(ccm_core, "CCM_ERRORS_LOG", str(log_path)), \
                patch.object(ccm_core, "CCM_ERRORS_LOG_PREV", str(prev_path)):
            ccm_commands.cmd_errors([])
        out = capsys.readouterr().out
        assert "X: y" in out
        # No traceback raised, no failure to print the well-formed record.


class TestCmdDoctor:
    """`ccm doctor` aggregates dependency / setup / canary / project
    diagnostics into a single output. Each section is independent;
    these tests verify the output structure and that each canary
    branch (warn vs ok) renders correctly. The full-system
    integration is exercised by manual runs — these tests focus on
    not crashing and on rendering each section's text."""

    def _stub_world(self, monkeypatch, tmp_path,
                    hooks=True, hooks_log_warning="",
                    disable_warning="", managed_warning="",
                    cluster_warnings=(), projects=(),
                    errors_log_lines=0, ps_text="", panes_cache=(),
                    focus_events="on", timeout_warning="",
                    lookalike_warning="", own_hook_entries=16,
                    real_hook_helpers=False):
        """Stub every external dependency cmd_doctor reads, returning
        controlled values so each test exercises a specific branch
        without standing up real tmux / claude state.

        HOME points at an empty directory under tmp_path, so nothing
        doctor reads from the home directory is the real user's. With
        `real_hook_helpers` the settings-reading hook helpers run for
        real against that HOME instead of being stubbed."""
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        monkeypatch.setenv("HOME", str(home))
        if not real_hook_helpers:
            monkeypatch.setattr(ccm_core, "hooks_configured", lambda: hooks)
            monkeypatch.setattr(ccm_core, "hook_timeout_warning", lambda: timeout_warning)
            monkeypatch.setattr(ccm_core, "hook_lookalike_warning", lambda: lookalike_warning)
            monkeypatch.setattr(ccm_core, "own_hook_entry_count", lambda: own_hook_entries)
        monkeypatch.setattr(ccm_canaries, "hooks_log_warning",
                            lambda: hooks_log_warning)
        monkeypatch.setattr(ccm_canaries, "hooks_log_size",
                            lambda: 1024 * 1024 if not hooks_log_warning else -1)
        monkeypatch.setattr(ccm_canaries, "disable_all_hooks_warning",
                            lambda *a, **kw: disable_warning)
        monkeypatch.setattr(ccm_canaries, "managed_hooks_only_warning",
                            lambda *a, **kw: managed_warning)
        monkeypatch.setattr(ccm_agentview, "continue_blocker_warnings",
                            lambda projects, bg_sessions=None: [])
        monkeypatch.setattr(ccm_canaries, "shell_cluster_warnings",
                            lambda p: list(cluster_warnings))
        monkeypatch.setattr(ccm_core, "build_project_list",
                            lambda fast=False: list(projects))
        # tmux_cmd is called for show-option @ccm_session_id per
        # project; return empty for all of them.
        def fake_tmux(*a, **kw):
            if "focus-events" in a:
                return focus_events
            return ""
        monkeypatch.setattr(ccm_core, "tmux_cmd", fake_tmux)
        monkeypatch.setattr(ccm_core, "tmux_query", fake_tmux)
        # The multi-claude row reads the bulk panes cache plus a ps
        # snapshot. Both would trip conftest's live-subprocess guard,
        # and the scan swallows that failure — so without these stubs
        # it would silently no-op in every doctor test.
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: ps_text)
        monkeypatch.setattr(ccm_core, "_build_panes_cache",
                            lambda: list(panes_cache))
        # Errors log
        log_path = tmp_path / "errors.log"
        if errors_log_lines:
            log_path.write_text("\n".join(
                json.dumps({"ts": i, "scope": "x", "type": "E", "msg": "e"})
                for i in range(errors_log_lines)
            ) + "\n")
        monkeypatch.setattr(ccm_core, "CCM_ERRORS_LOG", str(log_path))
        # subprocess.run for `which`/`--version` calls — return
        # something plausible for each.
        def fake_run(args, **kw):
            cmd = args[0] if args else ""
            if cmd == "which":
                tool = args[1]
                stdout = f"/usr/bin/{tool}" if tool != "missing" else ""
                return MagicMock(returncode=0 if stdout else 1, stdout=stdout)
            if cmd.endswith("claude"):
                return MagicMock(returncode=0, stdout="2.1.126 (Claude Code)\n")
            if cmd == "tmux":
                return MagicMock(returncode=0, stdout="tmux 3.5\n")
            return MagicMock(returncode=0, stdout="")
        monkeypatch.setattr("subprocess.run", fake_run)

    def test_session_ids_are_read_from_the_window_id(self, monkeypatch, capsys, tmp_path):
        # The project's number may belong to another window by now.
        self._stub_world(monkeypatch, tmp_path, projects=(ccm_core.Project(
            win_target="0:1", win_idx="1", name="alpha", directory="/p/a",
            state="IDLE", window_id="@4"),))
        def tmux(*a, **kw):
            if "@ccm_session_id" in a:
                return {"@4": "sid-own", "0:1": "sid-other"}.get(a[3], "")
            return "on" if "focus-events" in a else ""
        monkeypatch.setattr(ccm_core, "tmux_cmd", tmux)
        ccm_commands.cmd_doctor(verbose=True)
        out = capsys.readouterr().out
        assert "sid-own" in out
        assert "sid-other" not in out

    def test_expired_spool_points_to_review(self, monkeypatch, capsys, tmp_path):
        import ccm_spool
        self._stub_world(monkeypatch, tmp_path)
        monkeypatch.setattr(ccm_spool, "SPOOL_TTL_SEC", 3600)
        root = tmp_path / "spool"
        monkeypatch.setattr(ccm_spool, "SPOOL_ROOT", str(root))
        record = root / "demo" / "expired" / "1000-origin.msg"
        record.parent.mkdir(parents=True)
        record.write_text("Review request")
        ccm_commands.cmd_doctor()
        out = capsys.readouterr().out
        assert "1 " + ccm_presentation.record_spec("expired").label in out
        assert "`ccm spool list`" in out
        assert record.read_text() == "Review request"

    def test_clean_environment_renders_all_sections(self, tmp_path,
                                                    monkeypatch, capsys):
        self._stub_world(monkeypatch, tmp_path)
        ccm_commands.cmd_doctor(verbose=True)
        out = capsys.readouterr().out
        for section in ("Environment", "Setup", "Runtime canaries",
                        "Active projects", "Silent-exception log",
                        "Configuration"):
            assert section in out, f"missing section: {section}"

    def test_focus_events_off_is_flagged(self, tmp_path, monkeypatch,
                                         capsys):
        """Claude Code asks tmux for focus-events in a startup banner
        that scrolls away. ccm is what put the session in tmux, so
        the setting belongs in the report that does not scroll."""
        self._stub_world(monkeypatch, tmp_path, focus_events="off")
        ccm_commands.cmd_doctor()
        out = capsys.readouterr().out
        assert "focus-events" in out
        assert "set -g focus-events on" in out

    def test_focus_events_on_is_not_flagged(self, tmp_path, monkeypatch,
                                            capsys):
        self._stub_world(monkeypatch, tmp_path, focus_events="on")
        ccm_commands.cmd_doctor(verbose=True)
        out = capsys.readouterr().out
        assert "focus-events" in out
        assert "set -g focus-events on" not in out

    def test_warns_when_hooks_not_installed(self, tmp_path,
                                            monkeypatch, capsys):
        self._stub_world(monkeypatch, tmp_path, hooks=False)
        ccm_commands.cmd_doctor()
        out = capsys.readouterr().out
        assert "Hooks not installed" in out
        assert "ccm setup-hooks" in out  # actionable guidance

    @pytest.mark.parametrize("hooks", [True, False], ids=["installed", "not-installed"])
    @pytest.mark.parametrize("which", ["timeout", "lookalike"])
    def test_hook_warnings_show_whether_or_not_hooks_are_installed(
            self, tmp_path, monkeypatch, capsys, hooks, which):
        """Each warning's helper decides whether it has something to say;
        a partial install, or only another ccm's hooks, must not hide it."""
        texts = {"timeout": "TIMEOUT-BODY-7", "lookalike": "LOOKALIKE-BODY-3"}
        labels = {"timeout": "Hook timeout", "lookalike": "Other hooks"}
        self._stub_world(monkeypatch, tmp_path, hooks=hooks,
                         **{f"{which}_warning": texts[which]})
        ccm_commands.cmd_doctor(verbose=True)
        out = capsys.readouterr().out
        other = "lookalike" if which == "timeout" else "timeout"
        line = next(l for l in out.splitlines() if labels[which] in l)
        assert texts[which] in line
        assert labels[other] not in out and texts[other] not in out

    @pytest.mark.parametrize("hooks", [True, False], ids=["installed", "not-installed"])
    def test_both_hook_warnings_show_together(self, tmp_path, monkeypatch, capsys, hooks):
        """ccm's own stale timeout and another directory's hooks are
        independent facts; one must not hide the other."""
        self._stub_world(monkeypatch, tmp_path, hooks=hooks,
                         timeout_warning="TIMEOUT-BODY-7", lookalike_warning="LOOKALIKE-BODY-3")
        ccm_commands.cmd_doctor(verbose=True)
        lines = capsys.readouterr().out.splitlines()
        assert any("Hook timeout" in l and "TIMEOUT-BODY-7" in l for l in lines)
        assert any("Other hooks" in l and "LOOKALIKE-BODY-3" in l for l in lines)

    @pytest.mark.parametrize("hooks", [True, False], ids=["installed", "not-installed"])
    def test_hook_warnings_are_absent_when_their_helpers_are_quiet(
            self, tmp_path, monkeypatch, capsys, hooks):
        self._stub_world(monkeypatch, tmp_path, hooks=hooks)
        ccm_commands.cmd_doctor()
        out = capsys.readouterr().out
        assert "Hook timeout" not in out and "Other hooks" not in out

    def test_hooks_found_but_none_from_this_ccm_are_not_called_installed(
            self, tmp_path, monkeypatch, capsys):
        self._stub_world(monkeypatch, tmp_path, hooks=True, own_hook_entries=0)
        ccm_commands.cmd_doctor()
        out = capsys.readouterr().out
        assert "Hooks not from this ccm" in out and "Hooks installed" not in out

    @pytest.mark.parametrize("own_hook_entries", [16, None], ids=["some", "unreadable"])
    def test_hooks_with_entries_of_this_ccm_are_installed(
            self, tmp_path, monkeypatch, capsys, own_hook_entries):
        self._stub_world(monkeypatch, tmp_path, hooks=True, own_hook_entries=own_hook_entries)
        ccm_commands.cmd_doctor(verbose=True)
        out = capsys.readouterr().out
        if own_hook_entries is None:
            assert "could not inspect hook ownership" in out and "Hooks installed" not in out
        else:
            assert "Hooks installed" in out and "Hooks not from this ccm" not in out

    @pytest.mark.parametrize("scripts", ["all", "one"])
    def test_another_ccm_s_hooks_through_the_real_helpers(
            self, tmp_path, monkeypatch, capsys, scripts):
        """The settings hold only hooks at a previous ccm path — every
        script, or a single one left over. Doctor, reading them for real,
        does not call that this ccm's install, names the directory with
        its entries, and has no timeout warning for hooks that are not
        its own."""
        root = tmp_path / "ccm-now"
        (root / "hooks").mkdir(parents=True)
        monkeypatch.setattr(ccm_core, "CCM_ROOT", str(root))
        self._stub_world(monkeypatch, tmp_path, real_hook_helpers=True)
        names = list(ccm_core.HOOK_SCRIPTS) if scripts == "all" else ["on-stop.sh"]
        settings = {"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": f"/old/ccm/hooks/{n}", "timeout": 5000}
            for n in names]}]}}
        if scripts == "all":
            # A complete registration at a different installation remains
            # distinct from a partial registration and from ownership.
            fixture = os.path.join(os.path.dirname(__file__), "fixtures", "hooks-complete.json")
            with open(fixture) as stream:
                settings = json.load(stream)
            for entries in settings["hooks"].values():
                for entry in entries:
                    for hook in entry["hooks"]:
                        hook["command"] = hook["command"].replace("/plugin/", "/old/ccm/")
                        hook["timeout"] = 5000
        claude_dir = tmp_path / "home" / ".claude"
        claude_dir.mkdir(parents=True)
        (claude_dir / "settings.json").write_text(json.dumps(settings))
        ccm_commands.cmd_doctor(verbose=True)
        out = capsys.readouterr().out
        if scripts == "all":
            assert "Hooks not from this ccm" in out
        else:
            assert "Hooks not installed" in out
        assert "Hooks installed" not in out
        other = next(l for l in out.splitlines() if "Other hooks" in l)
        n = sum(len(entry["hooks"]) for entries in settings["hooks"].values() for entry in entries)
        assert f"/old/ccm/hooks ({n} {'entry' if n == 1 else 'entries'})" in other
        assert "Hook timeout" not in out

    def test_an_unreadable_settings_file_is_unknown_not_unset(
            self, tmp_path, monkeypatch, capsys):
        """A file cut off mid-object says nothing this side can read,
        so neither "hooks not installed" nor "flag not set" is a
        statement doctor can make about it. Runs the real canary
        reader against a throwaway HOME."""
        self._stub_world(monkeypatch, tmp_path, real_hook_helpers=True)
        claude_dir = tmp_path / "home" / ".claude"
        claude_dir.mkdir(parents=True)
        settings = claude_dir / "settings.json"
        settings.write_text('{"hooks": {"Stop": [')
        monkeypatch.setattr(ccm_canaries, "CLAUDE_SETTINGS_FILE", str(settings))
        ccm_commands.cmd_doctor()
        lines = capsys.readouterr().out.splitlines()
        flag = next(l for l in lines if "disableAllHooks" in l)
        assert "unknown" in flag and "user settings" in flag
        assert "not set" not in flag
        assert any("cannot be read as JSON" in l for l in lines)
        assert not any("Hooks not installed" in l or "Hooks installed" in l
                       for l in lines)

    @pytest.mark.parametrize("flag,expected", [
        ("allowManagedHooksOnly", "user-scope hooks"),
        ("disableAllHooks", "ignored"),
    ])
    def test_managed_nonboolean_is_not_a_tick(
            self, tmp_path, monkeypatch, capsys, flag, expected):
        real_disable = ccm_canaries.disable_all_hooks_warning
        real_managed = ccm_canaries.managed_hooks_only_warning
        self._stub_world(monkeypatch, tmp_path)
        monkeypatch.setattr(ccm_canaries, "disable_all_hooks_warning", real_disable)
        monkeypatch.setattr(ccm_canaries, "managed_hooks_only_warning", real_managed)
        path = tmp_path / "managed.json"
        path.write_text(json.dumps({flag: "true"}))
        monkeypatch.setattr(ccm_canaries, "MANAGED_SETTINGS_FILES", {})
        monkeypatch.setattr(ccm_canaries, "MANAGED_SETTINGS_DEFAULT", str(path))
        ccm_commands.cmd_doctor()
        row = next(line for line in capsys.readouterr().out.splitlines() if flag in line)
        assert "non-boolean" in row and "managed-settings.json" in row
        assert expected in row
        assert "✓" not in row and "not set" not in row

    def test_an_absent_settings_file_is_simply_unset(
            self, tmp_path, monkeypatch, capsys):
        """Absent is an answer: nothing is set there."""
        self._stub_world(monkeypatch, tmp_path, hooks=False)
        monkeypatch.setattr(ccm_canaries, "CLAUDE_SETTINGS_FILE",
                            str(tmp_path / "home" / ".claude" / "settings.json"))
        monkeypatch.setattr(ccm_canaries, "MANAGED_SETTINGS_FILES", {})
        monkeypatch.setattr(ccm_canaries, "MANAGED_SETTINGS_DEFAULT",
                            str(tmp_path / "no-managed.json"))
        ccm_commands.cmd_doctor(verbose=True)
        flag = next(l for l in capsys.readouterr().out.splitlines()
                    if "disableAllHooks" in l)
        assert "not set" in flag and "unknown" not in flag

    def test_warns_on_hooks_log_bloat(self, tmp_path, monkeypatch, capsys):
        self._stub_world(
            monkeypatch, tmp_path,
            hooks_log_warning="hooks.log is 250 MB — see anthropics/...",
        )
        ccm_commands.cmd_doctor()
        out = capsys.readouterr().out
        assert "250 MB" in out

    def test_warns_on_disable_all_hooks(self, tmp_path, monkeypatch, capsys):
        self._stub_world(
            monkeypatch, tmp_path,
            disable_warning="disableAllHooks=true; ccm hooks won't fire",
        )
        ccm_commands.cmd_doctor()
        out = capsys.readouterr().out
        assert "disableAllHooks=true" in out

    def test_lists_projects_with_states(self, tmp_path, monkeypatch, capsys):
        proj_a = ccm_core.Project(
            win_target="0:1", win_idx="1", name="alpha",
            directory="/p/a", state="BUSY",
        )
        proj_b = ccm_core.Project(
            win_target="0:2", win_idx="2", name="beta",
            directory="/p/b", state="IDLE",
        )
        self._stub_world(monkeypatch, tmp_path,
                         projects=(proj_a, proj_b))
        ccm_commands.cmd_doctor(verbose=True)
        out = capsys.readouterr().out
        assert "alpha" in out and "BUSY" in out
        assert "beta" in out and "IDLE" in out
        assert "(2)" in out  # active projects (2)

    # ── multi-claude windows row ────────────────────────────────────
    # Two panes hosting claude in window 0:1 — shell pids 100 and 200,
    # each given a claude child by `_PS_TWO_CLAUDE` so
    # `find_claude_pid` resolves both. panes_cache entries are
    # `_build_panes_cache`'s 7-tuples: (target, pid, pane_id,
    # current_command, pane_active, pane_height, ignore).
    _PS_TWO_CLAUDE = "900 100 900 claude\n901 200 901 claude"
    _PANES_TWO_CLAUDE = (
        ("@1", "100", "%10", "claude", "1", "40", ""),
        ("@1", "200", "%11", "claude", "0", "40", ""),
    )

    def _one_project(self):
        return ccm_core.Project(
            win_target="0:1", win_idx="1", name="alpha",
            directory="/p/a", state="BUSY", window_id="@1",
        )

    def test_reports_windows_hosting_two_visible_claudes(
        self, tmp_path, monkeypatch, capsys
    ):
        """The informational row: state the fact, name both readings.

        It must NOT read as "hide one" — the same window shape is a
        normal Agent Teams split, where hiding a teammate costs the
        reader that teammate's PERMIT."""
        self._stub_world(
            monkeypatch, tmp_path,
            projects=(self._one_project(),),
            ps_text=self._PS_TWO_CLAUDE,
            panes_cache=self._PANES_TWO_CLAUDE,
        )
        ccm_commands.cmd_doctor(verbose=True)
        out = capsys.readouterr().out
        assert "multi-claude windows" in out
        assert "alpha (2)" in out
        assert "Agent Teams" in out, "the teammate reading is missing"
        assert "CCM_IGNORE" in out, "the sidekick reading is missing"

    def test_no_multi_claude_row_for_a_single_claude_window(
        self, tmp_path, monkeypatch, capsys
    ):
        """The ordinary one-claude window must stay silent — this row
        exists to explain a surprise, not to annotate normality."""
        self._stub_world(
            monkeypatch, tmp_path,
            projects=(self._one_project(),),
            ps_text="900 100 900 claude",
            panes_cache=(("@1", "100", "%10", "claude", "1", "40", ""),),
        )
        ccm_commands.cmd_doctor()
        assert "multi-claude" not in capsys.readouterr().out

    def test_ignored_sidekick_pane_is_not_counted(
        self, tmp_path, monkeypatch, capsys
    ):
        """Once the sidekick is hidden the window has ONE visible
        claude, so the row disappears. Counting ignored panes here
        would keep nagging a reader who already acted on it."""
        self._stub_world(
            monkeypatch, tmp_path,
            projects=(self._one_project(),),
            ps_text=self._PS_TWO_CLAUDE,
            panes_cache=(
                ("@1", "100", "%10", "claude", "1", "40", ""),
                ("@1", "200", "%11", "claude", "0", "40", "1"),
            ),
        )
        ccm_commands.cmd_doctor()
        assert "multi-claude" not in capsys.readouterr().out

    def test_multi_claude_scan_failure_is_reported_not_dropped(
        self, tmp_path, monkeypatch, capsys
    ):
        """When the scan itself fails, say so. A check that vanishes
        silently reads as a check that passed, and doctor is the
        command you run when something is already wrong."""
        self._stub_world(monkeypatch, tmp_path,
                         projects=(self._one_project(),))
        monkeypatch.setattr(ccm_core, "_build_panes_cache",
                            lambda: (_ for _ in ()).throw(OSError("tmux gone")))
        ccm_commands.cmd_doctor()
        out = capsys.readouterr().out
        assert "multi-claude windows" in out
        assert "not checked" in out

    def test_empty_ps_output_does_not_pass_the_scan_guard(
        self, tmp_path, monkeypatch, capsys
    ):
        """`"".split("\\n")` is `[""]`, which is truthy — so an empty ps
        snapshot must not wave the guard through with no data.

        Asserting only "no row appears" would pass either way, since a
        scan over `[""]` resolves no claude and prints nothing anyway.
        So assert the scan is not entered at all: with no process list
        there is nothing to resolve panes against, and the guard exists
        to say so."""
        scanned = []
        monkeypatch.setattr(
            ccm_pane_state, "find_claude_pid",
            lambda pid, ps: scanned.append(pid),
        )
        self._stub_world(
            monkeypatch, tmp_path,
            projects=(self._one_project(),),
            ps_text="",
            panes_cache=self._PANES_TWO_CLAUDE,
        )
        ccm_commands.cmd_doctor()
        out = capsys.readouterr().out
        assert scanned == [], f"scanned panes with no ps data: {scanned}"
        assert "multi-claude" not in out

    def test_reports_empty_errors_log(self, tmp_path, monkeypatch, capsys):
        self._stub_world(monkeypatch, tmp_path)
        ccm_commands.cmd_doctor(verbose=True)
        out = capsys.readouterr().out
        assert "errors.log" in out
        assert "empty" in out

    def test_reports_errors_log_record_count(self, tmp_path,
                                             monkeypatch, capsys):
        self._stub_world(monkeypatch, tmp_path, errors_log_lines=7)
        ccm_commands.cmd_doctor(verbose=True)
        out = capsys.readouterr().out
        assert "7 record(s)" in out
        assert "ccm errors" in out  # actionable guidance

    def test_lists_cluster_shell_warnings_when_present(
            self, tmp_path, monkeypatch, capsys):
        self._stub_world(
            monkeypatch, tmp_path,
            cluster_warnings=("alpha cluster: 4 SHELL transitions in 8 min",),
        )
        ccm_commands.cmd_doctor()
        out = capsys.readouterr().out
        assert "4 SHELL transitions" in out

    def test_missing_probe_binaries_render_not_found_not_crash(
            self, tmp_path, monkeypatch, capsys):
        """Regression: doctor is the dependency-check command — when
        `which` / `tmux` themselves are absent, every probe raises
        FileNotFoundError. That must degrade to 'not found' rows,
        not crash the whole report."""
        self._stub_world(monkeypatch, tmp_path)

        def raising_run(*a, **kw):
            raise FileNotFoundError("no such file or directory")
        monkeypatch.setattr("subprocess.run", raising_run)

        ccm_commands.cmd_doctor()
        out = capsys.readouterr().out
        assert "binary not found" in out          # claude
        assert "not found" in out                  # tmux
        assert "not found (recommended)" in out    # jq / fzf


# ─── cmd_add ───

class TestCmdAdd:
    @pytest.fixture(autouse=True)
    def _no_tmux_environment(self, monkeypatch):
        """The launch-command verdict reads tmux's environment through
        `tmux_query`; answer "nothing set" unless a test says otherwise."""
        monkeypatch.setattr(ccm_core, "tmux_query", lambda *a: "")

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_core.hooks_configured", return_value=True)
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.tmux_cmd")
    @patch("ccm_core.require_session", return_value="main")
    def test_add_creates_window(self, mock_session, mock_tmux, mock_batch, mock_hooks, mock_auto, tmp_path):
        """cmd_add creates a new tmux window with correct metadata tags."""
        proj_dir = tmp_path / "my-project"
        proj_dir.mkdir()

        def tmux_side_effect(*args, **kwargs):
            if args[0] == "list-windows":
                return ""  # no existing windows
            if args[0] == "new-window":
                return "@3" if "#{window_id}" in args else "3"
            if args[0] == "display-message":
                return "my-project"
            return ""
        mock_tmux.side_effect = tmux_side_effect

        ccm_commands.cmd_add(str(proj_dir), "my-project")

        # Verify tmux_batch was called to set metadata
        assert mock_batch.called
        batch_args = mock_batch.call_args[0]
        tag_names = [a[3] for a in batch_args if len(a) > 3]
        assert "@ccm_project" in tag_names
        assert "@ccm_dir" in tag_names
        # On the new window by id, which another window cannot take over.
        assert {a[2] for a in batch_args} == {"main:@3"}

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_core.hooks_configured", return_value=True)
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.tmux_cmd")
    @patch("ccm_core.require_session", return_value="main")
    def test_add_passes_the_directory_to_new_window_as_a_literal(
            self, mock_session, mock_tmux, mock_batch, mock_hooks, mock_auto, tmp_path):
        """`new-window -c` expands tmux formats, so a `#(...)` in a
        directory name would run as a shell command when the window
        opens. Every `#` is doubled for `-c`; the stored `@ccm_dir`
        (set-option does not expand) keeps the real path."""
        proj_dir = tmp_path / "proj #(true) #{pane_id}"
        proj_dir.mkdir()
        real = os.path.realpath(str(proj_dir))

        def tmux_side_effect(*args, **kwargs):
            if args[0] == "new-window":
                return "3"
            if args[0] == "display-message":
                return "proj"
            return ""
        mock_tmux.side_effect = tmux_side_effect

        ccm_commands.cmd_add(str(proj_dir), "proj")

        new_window = next(c.args for c in mock_tmux.call_args_list
                          if c.args[0] == "new-window")
        cwd = new_window[new_window.index("-c") + 1]
        assert cwd == real.replace("#", "##")
        assert cwd.replace("##", "#") == real
        stored = {a[3]: a[4] for a in mock_batch.call_args[0] if len(a) > 4}
        assert stored["@ccm_dir"] == real

    @pytest.mark.parametrize("has_history", [True, False])
    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_core.hooks_configured", return_value=True)
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.tmux_cmd")
    @patch("ccm_core.require_session", return_value="main")
    def test_add_types_the_command_for_the_new_windows_history(
            self, mock_session, mock_tmux, mock_batch, mock_hooks, mock_auto,
            tmp_path, monkeypatch, has_history):
        """A new project starts fresh; a directory with a conversation
        resumes. The verdict reads the tmux environment the new
        window's shell inherits, for the session the window is in."""
        import ccm_jsonl
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_PROJECT_DIR_NAME", raising=False)
        projects = tmp_path / "projects"; projects.mkdir()
        monkeypatch.setattr(ccm_jsonl, "CLAUDE_PROJECTS_DIR", str(projects))
        proj_dir = tmp_path / "my-project"; proj_dir.mkdir()
        # Only the history decides here, however long the temporary
        # directory is; a slug past the limit has its own test.
        monkeypatch.setattr(ccm_jsonl, "PROJECT_SLUG_MAX", max(
            len(ccm_jsonl._project_slug(str(p))) for p in (proj_dir, proj_dir.resolve())))
        if has_history:
            slug = projects / ccm_jsonl._project_slug(str(proj_dir)); slug.mkdir()
            (slug / "s.jsonl").write_text("{}\n")
        typed = []

        def tmux_side_effect(*args, **kwargs):
            if args[0] == "new-window":
                return "3"
            if args[0] == "send-keys":
                typed.append(args)
            return ""
        mock_tmux.side_effect = tmux_side_effect
        queried = []

        def fake_query(*args):
            queried.append(args)
            return "PATH=/usr/bin"
        monkeypatch.setattr(ccm_core, "tmux_query", fake_query)

        ccm_commands.cmd_add(str(proj_dir), "my-project")

        expected = ccm_constants.CLAUDE_CMD if has_history else ccm_constants.CLAUDE_CMD_FRESH
        assert typed == [("send-keys", "-t", "main:3", expected, "Enter")]
        assert ("show-environment", "-t", "main") in queried

    def test_add_missing_dir_exits(self):
        with pytest.raises(SystemExit):
            ccm_commands.cmd_add("/nonexistent/directory/xyz")

    def test_add_empty_dir_exits(self):
        with pytest.raises(SystemExit):
            ccm_commands.cmd_add("")

    @patch("ccm_core.find_window", return_value="1")
    @patch("ccm_core.require_session", return_value="main")
    def test_add_duplicate_name_exits(self, mock_session, mock_find, tmp_path):
        proj_dir = tmp_path / "dup"
        proj_dir.mkdir()
        with pytest.raises(SystemExit):
            ccm_commands.cmd_add(str(proj_dir), "existing")

    @pytest.mark.parametrize("registered, given", [("fall", "Fall"), ("Fall", "fall")])
    @patch("ccm_core.tmux_cmd")
    @patch("ccm_core.require_session", return_value="main")
    def test_add_refuses_a_directory_registered_in_another_letter_case(
            self, mock_session, mock_tmux, tmp_path, registered, given):
        (tmp_path / "Fall").mkdir()
        if ccm_core._F_GETPATH is None or not (tmp_path / "fall").is_dir():
            pytest.skip("needs a case-insensitive volume and F_GETPATH")

        def tmux(*args, **kwargs):
            if args[0] == "list-windows":
                return f"1\tw\tw\t{tmp_path / registered}\t@1"
            if args[0] == "new-window":
                pytest.fail("a window was created for a registered directory")
            return ""
        mock_tmux.side_effect = tmux
        with pytest.raises(SystemExit):
            ccm_commands.cmd_add(str(tmp_path / given), "other")

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_core.hooks_configured", return_value=True)
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.tmux_cmd")
    @patch("ccm_core.require_session", return_value="main")
    def test_add_defaults_name_to_basename(self, mock_session, mock_tmux, mock_batch, mock_hooks, mock_auto, tmp_path):
        proj_dir = tmp_path / "cool-project"
        proj_dir.mkdir()

        def tmux_side_effect(*args, **kwargs):
            if args[0] == "list-windows":
                return ""
            if args[0] == "new-window":
                return "1"
            if args[0] == "display-message":
                return "cool-project"
            return ""
        mock_tmux.side_effect = tmux_side_effect

        ccm_commands.cmd_add(str(proj_dir))

        # Check @ccm_project was set to basename
        batch_args = mock_batch.call_args[0]
        project_tag = [a for a in batch_args if len(a) > 3 and a[3] == "@ccm_project"]
        assert project_tag[0][4] == "cool-project"

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_core.hooks_configured", return_value=True)
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.tmux_cmd")
    @patch("ccm_core.require_session", return_value="main")
    def test_add_create_dir_creates_missing_leaf(
        self, mock_session, mock_tmux, mock_batch, mock_hooks, mock_auto, tmp_path
    ):
        """create_dir=True + missing leaf + existing parent → mkdir
        then proceed. The created directory is tagged on @ccm_dir
        and registered as a project."""
        target = tmp_path / "fresh-project"
        assert not target.exists()

        def tmux_side_effect(*args, **kwargs):
            if args[0] == "list-windows":
                return ""
            if args[0] == "new-window":
                return "1"
            if args[0] == "display-message":
                return "fresh-project"
            return ""
        mock_tmux.side_effect = tmux_side_effect

        ccm_commands.cmd_add(str(target), "fresh-project", create_dir=True)

        assert target.is_dir(), "leaf directory should have been created"
        assert mock_batch.called

    def test_add_create_dir_refuses_recursive(self, tmp_path):
        """Parent-must-exist gate: refuse to recursively create.
        Typo'd deep paths are a far more common failure mode than
        legitimate deep-tree creation, so the safer default is
        explicit refusal that forces the caller to spell intent."""
        target = tmp_path / "gone" / "leaf"
        with pytest.raises(SystemExit):
            ccm_commands.cmd_add(str(target), create_dir=True)
        assert not target.exists()
        assert not target.parent.exists()

    def test_add_create_dir_refuses_existing_file(self, tmp_path):
        """A non-directory already at the path is a user error; the
        underlying mkdir would fail anyway, but the tailored message
        tells the user exactly why."""
        f = tmp_path / "afile"
        f.write_text("x")
        with pytest.raises(SystemExit):
            ccm_commands.cmd_add(str(f), create_dir=True)

    def test_add_create_dir_false_is_default(self, tmp_path):
        """Default behavior is unchanged: missing dir dies, no mkdir.
        Snapshot-load relies on this — a stale snapshot whose dir
        was deleted must skip with a warning, not silently re-create
        an empty directory."""
        target = tmp_path / "nope"
        with pytest.raises(SystemExit):
            ccm_commands.cmd_add(str(target))  # create_dir defaults False
        assert not target.exists()

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_core.hooks_configured", return_value=True)
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.tmux_cmd")
    @patch("ccm_core.require_session", return_value="main")
    def test_add_loading_skips_autosave(self, mock_session, mock_tmux, mock_batch, mock_hooks, mock_auto, tmp_path):
        proj_dir = tmp_path / "loading-test"
        proj_dir.mkdir()

        def tmux_side_effect(*args, **kwargs):
            if args[0] == "list-windows":
                return ""
            if args[0] == "new-window":
                return "1"
            if args[0] == "display-message":
                return "loading-test"
            return ""
        mock_tmux.side_effect = tmux_side_effect

        ccm_commands.cmd_add(str(proj_dir), "loading-test", start_claude=False, _loading=True)

        mock_auto.assert_not_called()


# ─── cmd_unregister ───

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.project_exists", return_value=False)
    @patch("ccm_core.require_session", return_value="main")
    def test_register_by_index_tags_the_window_by_id(self, _s, _e, mock_batch, _a):
        def tmux(*args, **kw):
            if args[:3] == ("display-message", "-t", "main:2"):
                return {"#{window_id}\t#{window_name}": "@6\tshell",
                        "#{window_index}\t#{window_name}": "2\tshell"}.get(args[-1], "")
            return ""
        with patch("ccm_core.tmux_cmd", side_effect=tmux):
            ccm_commands.cmd_register("2", "proj")
        assert {a[2] for a in mock_batch.call_args.args} == {"main:@6"}

    @pytest.mark.parametrize("target, replies", [
        ("second", {"list-windows": "@5\tfirst\n\tsecond"}),
        ("2", {"display-message": "\tsecond"}),
    ])
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.require_session", return_value="main")
    def test_register_of_a_window_without_an_id_writes_nothing(
            self, _s, mock_batch, target, replies):
        # `main:` would name the session's current window.
        with patch("ccm_core.tmux_cmd", side_effect=lambda *a, **k: replies.get(a[0], "")):
            with pytest.raises(SystemExit):
                ccm_commands.cmd_register(target, "proj")
        mock_batch.assert_not_called()

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.project_exists", return_value=False)
    @patch("ccm_core.require_session", return_value="main")
    def test_register_by_name_tags_the_window_by_id(self, _s, _e, mock_batch, _a):
        def tmux(*args, **kw):
            if args[0] == "list-windows":
                return "@5\tother\n@6\tshell" if "#{window_id}\t#{window_name}" in args else ""
            return ""
        with patch("ccm_core.tmux_cmd", side_effect=tmux):
            ccm_commands.cmd_register("shell", "proj")
        assert {a[2] for a in mock_batch.call_args.args} == {"main:@6"}

def _window_options(*args, **kw):
    """A window whose `@ccm_dir` is /x/proj-dir and whose Claude
    session is sid-own; other tmux calls answer ""."""
    if "@ccm_dir" in args:
        return "/x/proj-dir"
    if "@ccm_session_id" in args:
        return "sid-own"
    return ""


class TestCmdUnregister:
    @pytest.fixture(autouse=True)
    def _no_live_session_lookup(self, monkeypatch):
        monkeypatch.setattr(ccm_signals, "_session_in_use_elsewhere", lambda sid, wid: True)

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.tmux_cmd", return_value="orig-name")
    @patch("ccm_core.find_window", return_value="2")
    @patch("ccm_core.get_session", return_value="main")
    def test_unregister_removes_tags(self, mock_session, mock_find, mock_tmux, mock_batch, mock_auto):
        ccm_commands.cmd_unregister("my-proj")

        # Should call tmux_batch to remove all tags
        assert mock_batch.called
        batch_args = mock_batch.call_args[0]
        # Every command should be a set-option -u (unset)
        for cmd in batch_args:
            assert "-u" in cmd

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.tmux_cmd", return_value="orig-name")
    @patch("ccm_core.find_window", return_value="2")
    @patch("ccm_core.get_session", return_value="main")
    def test_unregister_restores_original_name(self, mock_session, mock_find, mock_tmux, mock_batch, mock_auto):
        ccm_commands.cmd_unregister("my-proj")

        # Should call rename-window with original name
        rename_calls = [c for c in mock_tmux.call_args_list
                        if c[0][0] == "rename-window"]
        assert len(rename_calls) == 1
        assert rename_calls[0][0][-1] == "orig-name"

    def test_unregister_empty_name_exits(self):
        with pytest.raises(SystemExit):
            ccm_commands.cmd_unregister("")

    @patch("ccm_core.find_window", return_value=None)
    @patch("ccm_core.get_session", return_value="main")
    def test_unregister_not_found_exits(self, mock_session, mock_find):
        with pytest.raises(SystemExit):
            ccm_commands.cmd_unregister("nonexistent")

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.tmux_cmd", return_value="orig-name")
    @patch("ccm_core.find_window", return_value="2")
    @patch("ccm_core.get_session", return_value="main")
    def test_unregister_triggers_autosave(self, mock_session, mock_find, mock_tmux, mock_batch, mock_auto):
        ccm_commands.cmd_unregister("proj")
        mock_auto.assert_called_once()

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_signals.cleanup_project_runtime_files")
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.tmux_cmd", side_effect=_window_options)
    @patch("ccm_core.find_window", return_value="2")
    @patch("ccm_core.get_session", return_value="main")
    def test_unregister_cleans_runtime_files(
        self, mock_session, mock_find, mock_tmux, mock_batch,
        mock_cleanup, mock_auto,
    ):
        """Unregister must sweep the project's hook signal / notify
        marker / caches — otherwise re-registering the same dir later
        inherits stale state."""
        ccm_commands.cmd_unregister("proj")
        # By the window's own session: another window of the directory
        # runs another one.
        mock_cleanup.assert_called_once_with("/x/proj-dir", "sid-own", "2")
        unset = list(mock_batch.call_args_list[0].args)
        assert ("set-option", "-wt", "main:2", "-u", "@ccm_session_id") in unset
        reads = [c.args for c in mock_tmux.call_args_list if "@ccm_session_id" in c.args]
        assert reads and all("main:2" in r for r in reads)


# ─── cmd_remove ───

class TestCmdRemove:
    @pytest.fixture(autouse=True)
    def _query_through_tmux_cmd(self, monkeypatch):
        """Closing a window goes through `tmux_query`, which reports a
        failure; here it answers as the patched `tmux_cmd` does."""
        monkeypatch.setattr(ccm_core, "tmux_query",
                            lambda *a, **k: ccm_core.tmux_cmd(*a, **k))

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_signals.cleanup_project_runtime_files")
    @patch("ccm_core.tmux_cmd", side_effect=_window_options)
    @patch("ccm_core.find_window", return_value="3")
    @patch("ccm_core.get_session", return_value="main")
    def test_remove_kills_window_and_cleans(
        self, mock_session, mock_find, mock_tmux, mock_cleanup, mock_auto,
    ):
        ccm_commands.cmd_remove("proj")
        # kill-window called on the resolved win_target
        kill_calls = [c for c in mock_tmux.call_args_list
                      if c[0][0] == "kill-window"]
        assert len(kill_calls) == 1
        assert kill_calls[0][0][-1] == "main:3"
        # cleanup runs AFTER resolving @ccm_dir and the window's session
        # id (both read before the window closes) but before returning
        mock_cleanup.assert_called_once_with("/x/proj-dir", "sid-own", "3")
        calls = [c.args for c in mock_tmux.call_args_list]
        assert (calls.index(("show-option", "-wt", "main:3", "-qv", "@ccm_session_id"))
                < calls.index(("kill-window", "-t", "main:3")))
        mock_auto.assert_called_once()

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_signals.cleanup_project_runtime_files")
    @patch("ccm_core.find_window", return_value="@3")
    @patch("ccm_core.get_session", return_value="main")
    def test_a_window_that_could_not_be_closed_is_reported(
        self, mock_session, mock_find, mock_cleanup, mock_auto, monkeypatch,
    ):
        monkeypatch.setattr(ccm_core, "tmux_cmd", lambda *a, **k: "/x/d")
        monkeypatch.setattr(ccm_core, "tmux_query", lambda *a, **k: None)
        with pytest.raises(SystemExit):
            ccm_commands.cmd_remove("proj")
        mock_cleanup.assert_not_called()
        mock_auto.assert_not_called()

    def test_remove_empty_name_exits(self):
        with pytest.raises(SystemExit):
            ccm_commands.cmd_remove("")

    @patch("ccm_core.find_window", return_value=None)
    @patch("ccm_core.get_session", return_value="main")
    def test_remove_not_found_exits(self, mock_session, mock_find):
        with pytest.raises(SystemExit):
            ccm_commands.cmd_remove("nonexistent")


    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_signals.cleanup_project_runtime_files")
    @patch("ccm_core.find_window")
    @patch("ccm_core.get_session", return_value="main")
    def test_a_given_window_is_removed_without_a_name_lookup(
        self, mock_session, mock_find, mock_cleanup, mock_auto,
    ):
        with patch("ccm_core.tmux_cmd", return_value="/x/d") as tmux:
            ccm_commands.cmd_remove("proj", window="other:@6")
        mock_find.assert_not_called()
        assert ("kill-window", "-t", "other:@6") in [c.args for c in tmux.call_args_list]

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_signals.cleanup_project_runtime_files")
    @patch("ccm_core.find_window")
    def test_a_given_window_is_unregistered_without_a_name_lookup(
        self, mock_find, mock_cleanup, mock_auto,
    ):
        with patch("ccm_core.tmux_cmd", return_value="") as tmux, \
             patch("ccm_core.tmux_batch") as batch:
            ccm_commands.cmd_unregister("proj", window="other:@6")
        mock_find.assert_not_called()
        assert {a[2] for a in batch.call_args.args} == {"other:@6"}

    def test_a_given_window_is_ignored_without_a_name_lookup(self, monkeypatch):
        seen = []
        monkeypatch.setattr(ccm_core, "find_window",
                            lambda *a, **k: pytest.fail("looked the name up"))
        monkeypatch.setattr(ccm_core, "tmux_cmd",
                            lambda *a, **k: seen.append(a) or ("%3" if a[0] == "list-panes" else ""))
        assert ccm_commands._resolve_ignore_targets("proj", "other:@6") == ["%3"]
        assert seen[0] == ("list-panes", "-t", "other:@6", "-F", "#{pane_id}")


class TestFindWindowNeedsAnId:
    def test_a_window_without_an_id_is_not_found(self, monkeypatch):
        # tmux's reply arrives stripped, so a lone row with an empty id
        # loses its trailing tab.
        for reply in ("proj", "proj\t", "other\t@1\nproj\t"):
            monkeypatch.setattr(ccm_core, "tmux_cmd", lambda *a, r=reply, **k: r)
            assert ccm_core.find_window("main", "proj") is None
            # ...but its name is still taken.
            assert ccm_core.project_exists("main", "proj")


# ─── cmd_reset ───

class TestCmdReset:
    """`ccm reset <name>` — runtime-state recovery hatch. Must wipe
    only ephemeral runtime artefacts; the conversation JSONL,
    Claude Code's session info, and the tmux window itself stay
    untouched. Whitelist-driven design — see `_RESET_WINDOW_OPTIONS`."""

    def test_reset_empty_name_exits(self):
        with pytest.raises(SystemExit):
            ccm_commands.cmd_reset("")

    @patch("ccm_core.find_window", return_value=None)
    @patch("ccm_core.get_session", return_value="main")
    def test_reset_not_found_exits(self, mock_session, mock_find):
        with pytest.raises(SystemExit):
            ccm_commands.cmd_reset("nonexistent")

    @patch("ccm_signals.cleanup_project_runtime_files")
    @patch("ccm_core.tmux_cmd", side_effect=_window_options)
    @patch("ccm_core.find_window", return_value="3")
    @patch("ccm_core.get_session", return_value="main")
    def test_reset_calls_cleanup_with_project_dir(
        self, mock_session, mock_find, mock_tmux, mock_cleanup,
    ):
        ccm_commands.cmd_reset("proj")
        # cleanup_project_runtime_files runs with the resolved @ccm_dir
        # and the window's own session id, read before it is unset
        mock_cleanup.assert_called_once_with("/x/proj-dir", "sid-own", "3")

    @patch("ccm_signals.cleanup_project_runtime_files")
    @patch("ccm_core.tmux_cmd", return_value="/x/proj-dir")
    @patch("ccm_core.find_window", return_value="3")
    @patch("ccm_core.get_session", return_value="main")
    def test_reset_unsets_only_whitelisted_window_options(
        self, mock_session, mock_find, mock_tmux, mock_cleanup,
    ):
        ccm_commands.cmd_reset("proj")
        unset_options = {
            c.args[-1] for c in mock_tmux.call_args_list
            if c.args[:1] == ("set-option",) and "-u" in c.args
        }
        # Must touch the whitelisted ephemeral options...
        assert unset_options == set(ccm_commands._RESET_WINDOW_OPTIONS)
        # ...and never the source-of-truth options that identify
        # the window as a ccm project.
        assert "@ccm_project" not in unset_options
        assert "@ccm_dir" not in unset_options

    @patch("ccm_signals.cleanup_project_runtime_files")
    @patch("ccm_core.tmux_cmd")
    @patch("ccm_core.find_window", return_value="3")
    @patch("ccm_core.get_session", return_value="main")
    def test_reset_does_not_kill_window_or_exit_claude(
        self, mock_session, mock_find, mock_tmux, mock_cleanup,
    ):
        mock_tmux.return_value = "/x/proj-dir"
        ccm_commands.cmd_reset("proj")
        commands = [c.args[0] for c in mock_tmux.call_args_list if c.args]
        # Recovery, not removal — must not kill or send exit signals.
        assert "kill-window" not in commands
        assert "send-keys" not in commands

    @patch("ccm_signals.cleanup_project_runtime_files")
    @patch("ccm_core.tmux_cmd",
           side_effect=lambda *a, **k: "sid-own" if "@ccm_session_id" in a else "")
    @patch("ccm_core.find_window", return_value="3")
    @patch("ccm_core.get_session", return_value="main")
    def test_reset_without_a_proj_dir_still_cleans_the_session(
        self, mock_session, mock_find, mock_tmux, mock_cleanup,
    ):
        # `@ccm_dir` empty (e.g. registration drift): the session's
        # records still go; the cleanup skips only the cwd-keyed caches.
        ccm_commands.cmd_reset("proj")
        mock_cleanup.assert_called_once_with("", "sid-own", "3")


# ─── cmd_rename ───

class TestCmdRename:
    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.find_window")
    @patch("ccm_core.get_session", return_value="main")
    def test_rename_updates_tag_and_window(self, mock_session, mock_find, mock_batch, mock_auto):
        # find_window returns index for old name, None for new name (not duplicate)
        mock_find.side_effect = lambda sess, name, require_id=True: "1" if name == "old" else None

        ccm_commands.cmd_rename("old", "new")

        assert mock_batch.called
        batch_args = mock_batch.call_args[0]
        # Should set @ccm_project to "new" and rename window
        set_cmd = [a for a in batch_args if "set-option" in a[0] and "@ccm_project" in a]
        assert set_cmd[0][-1] == "new"
        rename_cmd = [a for a in batch_args if "rename-window" in a[0]]
        assert rename_cmd[0][-1] == "new"

    def test_rename_empty_old_exits(self):
        with pytest.raises(SystemExit):
            ccm_commands.cmd_rename("", "new")

    def test_rename_empty_new_exits(self):
        with pytest.raises(SystemExit):
            ccm_commands.cmd_rename("old", "")

    @patch("ccm_core.find_window", return_value=None)
    @patch("ccm_core.get_session", return_value="main")
    def test_rename_not_found_exits(self, mock_session, mock_find):
        with pytest.raises(SystemExit):
            ccm_commands.cmd_rename("nonexistent", "new")

    @patch("ccm_core.find_window")
    @patch("ccm_core.get_session", return_value="main")
    def test_rename_duplicate_exits(self, mock_session, mock_find):
        # Both old and new names exist
        mock_find.return_value = "1"
        with pytest.raises(SystemExit):
            ccm_commands.cmd_rename("old", "taken")

    @patch("ccm_commands._autosave_trigger")
    @patch("ccm_core.tmux_batch")
    @patch("ccm_core.find_window")
    @patch("ccm_core.get_session", return_value="main")
    def test_rename_triggers_autosave(self, mock_session, mock_find, mock_batch, mock_auto):
        mock_find.side_effect = lambda sess, name, require_id=True: "1" if name == "old" else None
        ccm_commands.cmd_rename("old", "new")
        mock_auto.assert_called_once()


class TestCmdStopAll:
    """`ccm stop --all` must persist `_autosave` before killing
    windows. The snapshot save is the only on-shutdown guarantee
    that a `ccm start _autosave` later restores the workspace."""

    @pytest.fixture(autouse=True)
    def _query_through_tmux_cmd(self, monkeypatch):
        """Closing a window goes through `tmux_query`, which reports a
        failure; here it answers as the patched `tmux_cmd` does."""
        monkeypatch.setattr(ccm_core, "tmux_query",
                            lambda *a, **k: ccm_core.tmux_cmd(*a, **k))

    @patch("ccm_core.tmux_cmd")
    @patch("ccm_snapshot.autosave_and",
           side_effect=lambda then: then("saved", []))
    @patch("ccm_core.list_windows_raw", return_value=[])
    @patch("ccm_core.get_session", return_value="main")
    def test_no_windows_skips_save(self, mock_sess, mock_list, mock_save, mock_tmux):
        ccm_commands.cmd_stop("--all")
        mock_save.assert_not_called()

    @patch("ccm_core.init_dirs")
    @patch("ccm_snapshot.autosave_and",
           side_effect=lambda then: then("saved", [("@7", "proj1"), ("@8", "proj2")]))
    @patch("ccm_core.list_windows_raw",
           return_value=[("1", "w", "proj1", "/dir1", "@7"), ("2", "w", "proj2", "/dir2", "@8")])
    @patch("ccm_core.get_session", return_value="main")
    def test_a_window_that_could_not_be_closed_is_not_reported_stopped(
        self, mock_sess, mock_list, mock_save, mock_init, monkeypatch, capsys
    ):
        monkeypatch.setattr(ccm_core, "tmux_cmd", lambda *a, **k: "")
        monkeypatch.setattr(ccm_core, "tmux_query",
                            lambda *a, **k: None if a[-1] == "main:@7" else "")
        ccm_commands.cmd_stop("--all")
        out = capsys.readouterr()
        assert "Stopped: proj1" not in out.out + out.err
        assert "Not stopped: proj1" in out.out + out.err
        assert "Stopped: proj2" in out.out + out.err

    @patch("ccm_core.tmux_cmd")
    @patch("ccm_core.init_dirs")
    @patch("ccm_snapshot.autosave_and",
           side_effect=lambda then: then("saved", [("", "proj1"), ("@8", "proj2")]))
    @patch("ccm_core.list_windows_raw",
           return_value=[("1", "w", "proj1", "/dir1", ""), ("2", "w", "proj2", "/dir2", "@8")])
    @patch("ccm_core.get_session", return_value="main")
    def test_a_window_without_an_id_is_not_closed(
        self, mock_sess, mock_list, mock_save, mock_init, mock_tmux
    ):
        # `main:` would name the session's current window.
        ccm_commands.cmd_stop("--all")
        kills = [c.args for c in mock_tmux.call_args_list if c.args[:1] == ("kill-window",)]
        assert kills == [("kill-window", "-t", "main:@8")]

    @patch("ccm_core.tmux_cmd")
    @patch("ccm_core.init_dirs")
    @patch("ccm_snapshot.autosave_and",
           side_effect=lambda then: then("saved", [("@7", "proj1"), ("@8", "proj2")]))
    @patch(
        "ccm_core.list_windows_raw",
        return_value=[("1", "session-id", "proj1", "/dir1", "@7"),
                      ("2", "other", "proj2", "/dir2", "@8")],
    )
    @patch("ccm_core.get_session", return_value="main")
    def test_with_windows_saves_then_kills(
        self, mock_sess, mock_list, mock_save, mock_init, mock_tmux
    ):
        ccm_commands.cmd_stop("--all")
        mock_save.assert_called_once()
        # By id: closing the first window may renumber the second.
        kill_calls = [c.args for c in mock_tmux.call_args_list if c.args[:1] == ("kill-window",)]
        assert kill_calls == [("kill-window", "-t", "main:@7"),
                              ("kill-window", "-t", "main:@8")]


    @patch("ccm_core.tmux_cmd")
    @patch("ccm_core.init_dirs")
    @patch("ccm_snapshot.autosave_and", side_effect=OSError("disk full"))
    @patch("ccm_core.list_windows_raw",
           return_value=[("1", "w", "proj1", "/dir1", "@7")])
    @patch("ccm_core.get_session", return_value="main")
    def test_a_failed_save_closes_no_window(
        self, mock_sess, mock_list, mock_save, mock_init, mock_tmux
    ):
        with ccm_core.raise_on_die(), pytest.raises(ccm_core.CCMError) as err:
            ccm_commands.cmd_stop("--all")
        assert "Nothing was stopped" in str(err.value)
        kills = [c.args for c in mock_tmux.call_args_list if c.args[:1] == ("kill-window",)]
        assert kills == []

    @pytest.mark.parametrize("outcome,closes", [
        ("saved", True), ("unchanged", True), ("protected", True),
        ("paused", False), ("outdated", False), ("empty", False),
        ("some-new-outcome", False),
    ])
    @patch("ccm_core.tmux_cmd")
    @patch("ccm_core.init_dirs")
    @patch("ccm_core.list_windows_raw",
           return_value=[("1", "w", "proj1", "/dir1", "@7")])
    @patch("ccm_core.get_session", return_value="main")
    def test_windows_close_only_while_a_snapshot_holds_them(
        self, mock_sess, mock_list, mock_init, mock_tmux, outcome, closes
    ):
        with patch("ccm_snapshot.autosave_and",
                   side_effect=lambda then: then(outcome, [("@7", "proj1")])):
            if closes:
                ccm_commands.cmd_stop("--all")
            else:
                with ccm_core.raise_on_die(), pytest.raises(ccm_core.CCMError) as err:
                    ccm_commands.cmd_stop("--all")
                assert "Nothing was stopped" in str(err.value)
        kills = [c.args for c in mock_tmux.call_args_list if c.args[:1] == ("kill-window",)]
        assert bool(kills) is closes

    @patch("ccm_core.tmux_cmd")
    @patch("ccm_core.init_dirs")
    @patch("ccm_core.list_windows_raw",
           return_value=[("1", "w", "proj1", "/dir1", "@7")])
    @patch("ccm_core.get_session", return_value="main")
    def test_an_incomplete_restore_closes_no_window(
        self, mock_sess, mock_list, mock_init, mock_tmux, monkeypatch, tmp_path
    ):
        # Through the real save: it declines while a restore is incomplete.
        import ccm_restore
        monkeypatch.setattr(ccm_core, "CCM_SNAPSHOT_DIR", str(tmp_path))
        ccm_restore.save_job({"source": "_autosave"})
        with ccm_core.raise_on_die(), pytest.raises(ccm_core.CCMError) as err:
            ccm_commands.cmd_stop("--all")
        assert "Restore incomplete" in str(err.value)
        kills = [c.args for c in mock_tmux.call_args_list if c.args[:1] == ("kill-window",)]
        assert kills == []


class TestDispatcherPassthrough:
    """`send` / `capture` / `errors` / `stop` accept flags that
    argparse would otherwise reject or swallow. The dispatcher must
    pass raw argv through to the handler instead of letting argparse
    intercept the flags."""

    @patch("ccm_send.cmd_send")
    def test_send_with_file_flag_passes_through(self, mock_send):
        ccm_core.dispatch(["send", "demo", "--file", "/tmp/m.txt"])
        mock_send.assert_called_once_with(["demo", "--file", "/tmp/m.txt"])

    @patch("ccm_send.cmd_send")
    def test_send_with_yes_flag_passes_through(self, mock_send):
        ccm_core.dispatch(["send", "demo", "msg", "-y"])
        mock_send.assert_called_once_with(["demo", "msg", "-y"])

    @patch("ccm_send.cmd_send")
    def test_send_with_force_flag_passes_through(self, mock_send):
        ccm_core.dispatch(["send", "demo", "--force", "queued msg"])
        mock_send.assert_called_once_with(["demo", "--force", "queued msg"])

    @patch("ccm_send.cmd_send")
    def test_send_preserves_double_dash_separator(self, mock_send):
        # `--` lets users send messages that start with `-`
        ccm_core.dispatch(["send", "demo", "--", "--literal-flag-as-message"])
        mock_send.assert_called_once_with(
            ["demo", "--", "--literal-flag-as-message"]
        )

    @patch("ccm_commands.cmd_capture")
    def test_capture_with_leading_copy_flag(self, mock_capture):
        # `ccm capture --copy demo` — a flag BEFORE the positional
        # reaches the handler too.
        ccm_core.dispatch(["capture", "--copy", "demo"])
        mock_capture.assert_called_once_with(["--copy", "demo"])

    @patch("ccm_commands.cmd_capture")
    def test_capture_with_trailing_copy_flag(self, mock_capture):
        ccm_core.dispatch(["capture", "demo", "--copy"])
        mock_capture.assert_called_once_with(["demo", "--copy"])

    @patch("ccm_commands.cmd_stop")
    def test_stop_all_reaches_handler(self, mock_stop):
        # `ccm stop --all` must reach cmd_stop, not stop at argparse as
        # an unknown option: the stop subcommand uses the same raw-argv
        # passthrough as capture/send.
        ccm_core.dispatch(["stop", "--all"])
        mock_stop.assert_called_once_with("--all")

    @patch("ccm_commands.cmd_stop")
    def test_stop_name_reaches_handler(self, mock_stop):
        # Existing `ccm stop <name>` behaviour is unchanged.
        ccm_core.dispatch(["stop", "demo"])
        mock_stop.assert_called_once_with("demo")

    @patch("ccm_commands.cmd_stop")
    def test_stop_without_args_reaches_handler(self, mock_stop):
        # No arg → cmd_stop prints usage and dies.
        ccm_core.dispatch(["stop"])
        mock_stop.assert_called_once_with("")

    def test_stop_extra_args_rejected(self):
        # `ccm stop a b` is not a valid invocation; die with usage
        # instead of silently dropping the extra argument.
        with pytest.raises(SystemExit):
            ccm_core.dispatch(["stop", "a", "b"])

    @patch("ccm_commands.cmd_errors")
    def test_errors_with_clear_flag(self, mock_errors):
        ccm_core.dispatch(["errors", "--clear"])
        mock_errors.assert_called_once_with(["--clear"])

    @patch("ccm_commands.cmd_errors")
    def test_errors_with_no_args(self, mock_errors):
        ccm_core.dispatch(["errors"])
        mock_errors.assert_called_once_with([])

    def test_unknown_command_still_rejected(self):
        # Strict argparse validation preserved for non-passthrough
        # commands (catches typos like `ccm sttatus`).
        with pytest.raises(SystemExit):
            ccm_core.dispatch(["nonexistent-cmd"])

    @patch("ccm_commands.cmd_attach")
    def test_strict_command_with_unknown_flag_still_rejected(self, mock_attach):
        # `attach` is not a passthrough — argparse should still
        # reject unknown flags, not silently pass them through.
        with pytest.raises(SystemExit):
            ccm_core.dispatch(["attach", "demo", "--bogus-flag"])
        mock_attach.assert_not_called()

    def test_send_help_prints_usage(self, capsys):
        # Passthrough handler must intercept -h/--help itself since
        # the dispatcher bypasses argparse.
        ccm_core.dispatch(["send", "--help"])
        out = capsys.readouterr().out
        assert "Usage: ccm send" in out

    def test_capture_help_prints_usage(self, capsys):
        ccm_core.dispatch(["capture", "-h"])
        out = capsys.readouterr().out
        assert "Usage: ccm capture" in out

    def test_errors_help_prints_usage(self, capsys):
        ccm_core.dispatch(["errors", "--help"])
        out = capsys.readouterr().out
        assert "Usage: ccm errors" in out

    def test_passthrough_set_derived_from_marker(self):
        # The set must be derived from `_passthrough_argparse_config`
        # identity, not a hand-maintained list. Adding a new
        # passthrough subcommand should require no separate edit.
        names = {n for n, c, _ in ccm_core._SUBCOMMANDS
                 if c is ccm_core._passthrough_argparse_config}
        assert names == set(ccm_core._PASSTHROUGH_COMMANDS)
        assert {"send", "capture", "errors"} <= names




# ─── cmd_attach ───

class TestCmdAttach:
    """`ccm attach <name|number>` switches to a project window and
    auto-starts claude when the window has no claude process. The
    claude check must scan EVERY pane of the window (split-pane
    layouts put claude in pane 2+), and any ps failure (exception OR
    non-zero rc) must fall to the safe side — assume claude is
    running rather than auto-starting a duplicate into a live
    session."""

    def _stub_attach(self, monkeypatch, *, pane_pids="1001",
                     ps_stdout=b"", ps_returncode=0, ps_exc=None,
                     current_idx="1", find_window="2",
                     windows=None, window_names=""):
        """Stub the tmux/ps world cmd_attach reads. Returns the
        (auto_start, reset, tmux_cmd) mocks for assertion."""
        monkeypatch.setattr(ccm_core, "require_session", lambda: "main")
        monkeypatch.setattr(ccm_core, "find_window",
                            lambda s, n, require_id=True: find_window)
        monkeypatch.setattr(ccm_core, "list_windows_raw",
                            lambda s: list(windows or []))
        tmux_mock = MagicMock()

        def tmux_side_effect(*args, **kw):
            if args[0] == "display-message":
                return current_idx
            if args[0] == "list-panes":
                return pane_pids
            if args[0] == "list-windows":
                return window_names
            return ""
        tmux_mock.side_effect = tmux_side_effect
        monkeypatch.setattr(ccm_core, "tmux_cmd", tmux_mock)
        # The final select goes through `tmux_query`, which reports a
        # failure; recorded on the same mock.
        monkeypatch.setattr(ccm_core, "tmux_query", tmux_mock)

        if ps_exc is not None:
            def raising_run(*a, **kw):
                raise ps_exc
            monkeypatch.setattr("subprocess.run", raising_run)
        else:
            monkeypatch.setattr(
                "subprocess.run",
                lambda *a, **kw: MagicMock(returncode=ps_returncode,
                                           stdout=ps_stdout))

        auto_start = MagicMock()
        reset = MagicMock()
        monkeypatch.setattr(ccm_window, "auto_start_claude", auto_start)
        monkeypatch.setattr(ccm_window, "reset_window_after_attach", reset)
        return auto_start, reset, tmux_mock

    def test_attach_goes_through_the_shared_launch_path(self, monkeypatch):
        """`cmd_attach` does not inspect processes itself: whether
        a pane already hosts claude is decided by `launch_claude`,
        from a fresh snapshot of every pane, the same way the
        dashboard and `ccm send --start` decide it."""
        auto_start, reset, tmux_mock = self._stub_attach(monkeypatch)
        ccm_commands.cmd_attach("proj")
        auto_start.assert_called_once_with("main:2")
        reset.assert_called_once_with("main:2")
        select_calls = [c for c in tmux_mock.call_args_list
                        if c.args[:1] == ("select-window",)]
        assert len(select_calls) == 1
        assert "main:2" in select_calls[0].args

    def test_attach_reports_when_nothing_could_be_launched(self, monkeypatch, capsys):
        auto_start, _, _ = self._stub_attach(monkeypatch)
        auto_start.return_value = ccm_window.LaunchResult(ccm_window.UNAVAILABLE)
        ccm_commands.cmd_attach("proj")
        out = capsys.readouterr()
        assert "not auto-started" in (out.out + out.err)

    def test_attach_prints_the_handoff_notice_after_a_launch(self, monkeypatch, capsys):
        auto_start, _, _ = self._stub_attach(monkeypatch)
        auto_start.return_value = ccm_window.LaunchResult(
            ccm_window.LAUNCHED, "proj: hand-off notice", "%0")
        ccm_commands.cmd_attach("proj")
        out = capsys.readouterr()
        assert "hand-off notice" in (out.out + out.err)

    def test_attach_by_window_index(self, monkeypatch):
        auto_start, _, tmux_mock = self._stub_attach(
            monkeypatch,
            windows=[("2", "sess", "proj", "/dir", "@5")],
            ps_stdout=b"  PPID COMM\n  1001 claude\n",
        )
        ccm_commands.cmd_attach("2")
        auto_start.assert_called_once_with("main:@5")
        select_calls = [c for c in tmux_mock.call_args_list
                        if c.args[:1] == ("select-window",)]
        assert len(select_calls) == 1
        assert "main:@5" in select_calls[0].args

    def test_attach_by_window_index_not_found_exits(self, monkeypatch):
        self._stub_attach(monkeypatch, windows=[])
        with pytest.raises(SystemExit):
            ccm_commands.cmd_attach("9")

    def test_attach_by_window_name_fallback(self, monkeypatch):
        """find_window misses; fall back to matching the tmux window
        name column."""
        auto_start, _, tmux_mock = self._stub_attach(
            monkeypatch,
            find_window=None,
            window_names="@1\twin-a\n@3\tmyproj",
            ps_stdout=b"  PPID COMM\n  1001 claude\n",
        )
        ccm_commands.cmd_attach("myproj")
        select_calls = [c for c in tmux_mock.call_args_list
                        if c.args[:1] == ("select-window",)]
        assert len(select_calls) == 1
        assert "main:@3" in select_calls[0].args

    def test_attach_to_a_window_that_left_the_session_fails(self, monkeypatch):
        auto_start, reset, tmux_mock = self._stub_attach(monkeypatch)
        monkeypatch.setattr(ccm_core, "tmux_query", lambda *a, **k: None)
        with pytest.raises(SystemExit):
            ccm_commands.cmd_attach("proj")

    def test_attach_by_window_name_needs_its_id(self, monkeypatch):
        # Without an id, `main:` would name the session's current window.
        self._stub_attach(monkeypatch, find_window=None,
                          window_names="\tmyproj")
        with pytest.raises(SystemExit):
            ccm_commands.cmd_attach("myproj")

    def test_project_not_found_exits(self, monkeypatch):
        self._stub_attach(monkeypatch, find_window=None, window_names="")
        with pytest.raises(SystemExit):
            ccm_commands.cmd_attach("ghost")

    def test_no_session_exits(self, monkeypatch):
        monkeypatch.setattr(ccm_core, "get_session", lambda: None)
        monkeypatch.setattr(ccm_core, "tmux_query", lambda *a, **kw: None)
        with pytest.raises(SystemExit):
            ccm_commands.cmd_attach("proj")


# ─── cmd_capture ───

class TestCmdCapture:
    """`ccm capture [--copy] <name|window_index>` dumps the
    visible pane content or pipes it to the clipboard."""

    def _stub_capture(self, monkeypatch, *, find_window="2",
                      windows=None, captured="line1\nline2",
                      clipboard_ok=True):
        monkeypatch.setattr(ccm_core, "get_session", lambda: "main")
        monkeypatch.setattr(ccm_core, "find_window",
                            lambda s, n, require_id=True: find_window)
        monkeypatch.setattr(ccm_core, "list_windows_raw",
                            lambda s: list(windows or []))
        tmux_mock = MagicMock()
        tmux_mock.side_effect = lambda *a, **kw: (
            captured if a[0] == "capture-pane" else "")
        monkeypatch.setattr(ccm_core, "tmux_cmd", tmux_mock)
        clipboard = MagicMock(return_value=clipboard_ok)
        monkeypatch.setattr(ccm_core, "clipboard_copy", clipboard)
        return clipboard, tmux_mock

    def test_help_prints_usage(self, capsys):
        ccm_commands.cmd_capture(["--help"])
        assert "Usage: ccm capture" in capsys.readouterr().out

    def test_missing_target_exits(self):
        with pytest.raises(SystemExit):
            ccm_commands.cmd_capture([])

    def test_capture_by_name_prints_content(self, monkeypatch, capsys):
        self._stub_capture(monkeypatch)
        ccm_commands.cmd_capture(["proj"])
        out = capsys.readouterr().out
        assert "=== ccm capture: proj ===" in out
        assert "line1" in out and "line2" in out
        assert "=== end ===" in out

    def test_capture_says_so_when_it_read_nothing(self, monkeypatch,
                                                  capsys):
        """A read that came back with nothing must not look like a
        window that shows nothing. This output is what an agent reads
        to decide whether a message landed or whether a peer is still
        working, and a pane hosting a session is never blank."""
        self._stub_capture(monkeypatch, captured="")
        ccm_commands.cmd_capture(["proj"])
        out = capsys.readouterr().out
        assert "nothing captured" in out
        assert "=== end ===" in out

    def test_capture_of_whitespace_only_is_also_reported(self, monkeypatch,
                                                         capsys):
        self._stub_capture(monkeypatch, captured="   \n\n")
        ccm_commands.cmd_capture(["proj"])
        assert "nothing captured" in capsys.readouterr().out

    def test_capture_by_window_index(self, monkeypatch, capsys):
        self._stub_capture(
            monkeypatch,
            windows=[("1", "sess", "indexed-proj", "/dir", "@3")],
        )
        ccm_commands.cmd_capture(["1"])
        out = capsys.readouterr().out
        assert "indexed-proj" in out
        assert "line1" in out

    def test_capture_by_window_index_needs_its_id(self, monkeypatch):
        self._stub_capture(
            monkeypatch,
            windows=[("1", "sess", "indexed-proj", "/dir", "")],
        )
        with pytest.raises(SystemExit):
            ccm_commands.cmd_capture(["1"])

    def test_attach_by_window_index_needs_its_id(self, monkeypatch):
        monkeypatch.setattr(ccm_core, "require_session", lambda: "main")
        monkeypatch.setattr(ccm_core, "list_windows_raw",
                            lambda s: [("2", "w", "proj", "/dir", "")])
        monkeypatch.setattr(ccm_core, "tmux_cmd",
                            lambda *a, **k: pytest.fail(f"acted: {a}"))
        with pytest.raises(SystemExit):
            ccm_commands.cmd_attach("2")

    def test_capture_by_hash_id(self, monkeypatch, capsys):
        self._stub_capture(
            monkeypatch,
            windows=[("1", "sess", "hash-proj", "/dir", "@3")],
        )
        ccm_commands.cmd_capture(["#1"])
        assert "hash-proj" in capsys.readouterr().out

    def test_capture_unknown_index_exits(self, monkeypatch):
        self._stub_capture(monkeypatch, windows=[])
        with pytest.raises(SystemExit):
            ccm_commands.cmd_capture(["7"])

    def test_capture_unknown_name_exits(self, monkeypatch):
        self._stub_capture(monkeypatch, find_window=None)
        with pytest.raises(SystemExit):
            ccm_commands.cmd_capture(["ghost"])

    def test_copy_mode_success(self, monkeypatch, capsys):
        clipboard, _ = self._stub_capture(monkeypatch)
        ccm_commands.cmd_capture(["--copy", "proj"])
        clipboard.assert_called_once_with("line1\nline2")
        out = capsys.readouterr().out
        assert "clipboard" in out
        assert "proj" in out

    def test_copy_mode_without_clipboard_tool_warns(self, monkeypatch,
                                                    capsys):
        clipboard, _ = self._stub_capture(monkeypatch, clipboard_ok=False)
        ccm_commands.cmd_capture(["-c", "proj"])
        clipboard.assert_called_once()
        # ccm_warn writes to stderr.
        assert "No clipboard tool" in capsys.readouterr().err


class TestCmdCaptureSplitWindow:
    """`capture-pane -t <window>` delivers only the window's ACTIVE
    pane. capture enumerates the panes and labels each section, so a
    split window is fully visible and the result does not depend on
    focus."""

    def _stub(self, monkeypatch, panes, bodies, ignore_map=None):
        """Stub a window whose `list-panes` yields `panes`
        (pane_id, pane_pid, active, current_command) and whose
        per-pane capture returns `bodies[pane_id]`."""
        monkeypatch.setattr(ccm_core, "get_session", lambda: "main")
        monkeypatch.setattr(ccm_core, "find_window", lambda s, n, require_id=True: "2")
        monkeypatch.setattr(ccm_core, "list_windows_raw", lambda s: [])
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")
        ignore_map = ignore_map or {}

        def fake_tmux(*a, **kw):
            if a[0] == "list-panes":
                if "#{pane_id}" == a[-1]:          # cheap count probe
                    return "\n".join(p[0] for p in panes)
                return "\n".join(                   # full enumeration
                    f"{pid}\t{ppid}\t{1 if act else 0}\t{cmd}\t"
                    f"{ignore_map.get(pid, '')}"
                    for pid, ppid, act, cmd in panes)
            if a[0] == "capture-pane":
                return bodies.get(a[2], "")
            return ""

        monkeypatch.setattr(ccm_core, "tmux_cmd", fake_tmux)

    def test_all_panes_captured_with_labels(self, monkeypatch, capsys):
        """The regression: a 2-pane window must show BOTH panes."""
        self._stub(
            monkeypatch,
            panes=[("%1", "100", True, "zsh"), ("%94", "200", False, "kimi")],
            bodies={"%1": "claude side", "%94": "kimi side"},
        )
        ccm_commands.cmd_capture(["proj"])
        out = capsys.readouterr().out
        assert "claude side" in out and "kimi side" in out, \
            "a split window must not silently drop a pane"
        assert "--- pane %1 [zsh] (active) ---" in out
        assert "--- pane %94 [kimi] ---" in out

    def test_claude_pane_labelled_by_role_not_command(self, monkeypatch,
                                                     capsys):
        """A claude pane reports a versioned launcher as its
        foreground command (e.g. `2_1_220`), which reads as noise —
        the process-tree resolution must label it `claude`."""
        monkeypatch.setattr(
            "ccm_pane_state.find_claude_pid",
            lambda pid, ps: "999" if pid == "100" else None)
        self._stub(
            monkeypatch,
            panes=[("%1", "100", True, "2_1_220"),
                   ("%94", "200", False, "kimi")],
            bodies={"%1": "a", "%94": "b"},
        )
        ccm_commands.cmd_capture(["proj"])
        out = capsys.readouterr().out
        assert "[claude]" in out and "2_1_220" not in out

    def test_ignored_pane_is_captured_and_marked(self, monkeypatch, capsys):
        """`CCM_IGNORE` means "ccm does not track or write to this
        pane", not "hide it from a read the user explicitly asked
        for" — the sidekick is often the very thing being inspected.
        It is captured, and marked so the output still says which
        pane ccm keeps its hands off."""
        self._stub(
            monkeypatch,
            panes=[("%1", "100", True, "zsh"), ("%94", "200", False, "kimi")],
            bodies={"%1": "a", "%94": "sidekick body"},
            ignore_map={"%94": "1"},
        )
        ccm_commands.cmd_capture(["proj"])
        out = capsys.readouterr().out
        assert "sidekick body" in out
        assert "(ignored)" in out

    def test_single_pane_output_unchanged(self, monkeypatch, capsys):
        """Backward compatibility: one pane → no section headers,
        and no `ps` snapshot is taken (the label walk is only needed
        once there are labels to print)."""
        def boom():
            raise AssertionError("single-pane capture must not run ps")
        self._stub(
            monkeypatch,
            panes=[("%1", "100", True, "zsh")],
            # The single-pane path captures the WINDOW target.
            bodies={"main:2": "solo"},
        )
        monkeypatch.setattr(ccm_core, "ps_snapshot", boom)
        ccm_commands.cmd_capture(["proj"])
        out = capsys.readouterr().out
        assert "solo" in out
        assert "--- pane" not in out

    def test_enumeration_failure_falls_back_to_window(self, monkeypatch,
                                                     capsys):
        """tmux hiccup → empty enumeration → window-target capture
        rather than an empty result."""
        monkeypatch.setattr(ccm_core, "get_session", lambda: "main")
        monkeypatch.setattr(ccm_core, "find_window", lambda s, n, require_id=True: "2")
        monkeypatch.setattr(ccm_core, "list_windows_raw", lambda s: [])
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")

        def fake_tmux(*a, **kw):
            if a[0] == "list-panes":
                # count probe sees two panes, enumeration then fails
                return "%1\n%94" if a[-1] == "#{pane_id}" else ""
            if a[0] == "capture-pane":
                return "fallback body" if a[2] == "main:2" else ""
            return ""

        monkeypatch.setattr(ccm_core, "tmux_cmd", fake_tmux)
        ccm_commands.cmd_capture(["proj"])
        assert "fallback body" in capsys.readouterr().out


# ─── cmd_debug_trace ───

class _StopTrace(Exception):
    """Sentinel raised by the stubbed time.sleep to break out of the
    trace loop after one tick."""


class TestCmdDebugTrace:
    """`ccm debug trace <project>` is a read-only observer loop. These
    tests cover the project-name resolution (exact match preferred
    over substring, substring against name or dir basename) and the
    shape of one emitted tick line; the loop itself is broken via a
    stubbed time.sleep after the first tick."""

    def _run_one_tick(self, monkeypatch, capsys, *, rows, needle,
                      session="main", ctx=None):
        """Run cmd_debug_trace for exactly one tick. Returns the
        (stdout, stderr) captured up to the loop break."""
        monkeypatch.setattr(ccm_core, "get_session", lambda: session)

        def tmux_side_effect(*args, **kw):
            if args[0] == "list-windows":
                return rows
            if args[0] == "list-panes":
                return ""
            if args[0] == "display-message":
                # The window named by id, answered with its number.
                sess, _, wid = args[3].partition(":")
                return (f"{sess}:{wid[1:]}\t{wid}\t100" if wid.startswith("@")
                        else "main:1\t@1\t100")
            return ""  # show-option etc.
        monkeypatch.setattr(ccm_core, "tmux_cmd", tmux_side_effect)
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")
        monkeypatch.setattr(ccm_detection, "build_detection_context",
                            lambda *a, **kw: ctx or make_ctx(raw="IDLE"))
        rule = ccm_rules.Rule(name="default", phase="idle")
        monkeypatch.setattr(
            ccm_detection, "resolve_state_from_context",
            lambda ctx, d, events_out=None: ("IDLE", rule, None))
        # Don't touch the real SIGINT handler, and break the loop
        # after the first tick.
        monkeypatch.setattr("signal.signal", lambda *a, **kw: None)

        def stop_sleep(_seconds):
            raise _StopTrace
        monkeypatch.setattr("time.sleep", stop_sleep)

        with pytest.raises(_StopTrace):
            ccm_commands.cmd_debug_trace(needle, interval=5.0)
        captured = capsys.readouterr()
        return captured.out, captured.err

    def test_exact_match_preferred_over_substring(self, monkeypatch,
                                                  capsys):
        # "alpha" is a substring of the first row's name but an exact
        # match of the second — the exact row must win.
        rows = ("main:@1\talpha-two\t/dir/alpha-two\n"
                "main:@2\talpha\t/dir/alpha")
        _, err = self._run_one_tick(monkeypatch, capsys,
                                    rows=rows, needle="alpha")
        assert "alpha (main:2)" in err

    def test_substring_match_on_name(self, monkeypatch, capsys):
        rows = ("main:@1\talpha\t/dir/alpha\n"
                "main:@2\talpha-two\t/dir/alpha-two")
        _, err = self._run_one_tick(monkeypatch, capsys,
                                    rows=rows, needle="two")
        assert "alpha-two (main:2)" in err

    def test_substring_match_on_dir_basename(self, monkeypatch, capsys):
        rows = "main:@1\tproj-x\t/code/demo-engine"
        _, err = self._run_one_tick(monkeypatch, capsys,
                                    rows=rows, needle="demo")
        assert "proj-x (main:1)" in err

    def test_tick_line_shows_bg_interrupt_and_queue(self, monkeypatch, capsys):
        now = int(time.time())
        ctx = make_ctx(raw="BUSY", now=now, jsonl_interrupt_age=4,
                       jsonl_queue_op="dequeue", jsonl_queue_ts=now - 2)
        out, _ = self._run_one_tick(monkeypatch, capsys,
                                    rows="main:@1\talpha\t/dir/alpha",
                                    needle="alpha", ctx=ctx)
        assert "→ IDLE(bg)" in out
        assert "  int=4  queue=dequeue,2" in out

    @pytest.mark.parametrize("stored,flag", [("1", True), ("0", False), ("", False)])
    def test_trace_reads_the_stored_bg_flag(self, monkeypatch, capsys, stored, flag):
        seen = {}
        monkeypatch.setattr(ccm_core, "get_session", lambda: "main")

        def tmux(*args, **kw):
            if args[0] == "list-windows":
                return "main:@1\talpha\t/dir/alpha"
            if args[0] == "display-message":
                return "main:1\t@1\t100"
            if args[0] == "show-option" and "@ccm_bg_active" in args:
                return stored
            return ""
        monkeypatch.setattr(ccm_core, "tmux_cmd", tmux)
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")

        def build(*a, **kw):
            seen.update(kw)
            return make_ctx(raw="IDLE")
        monkeypatch.setattr(ccm_detection, "build_detection_context", build)
        rule = ccm_rules.Rule(name="default", phase="idle")
        monkeypatch.setattr(ccm_detection, "resolve_state_from_context",
                            lambda ctx, d, events_out=None: ("IDLE", rule, None))
        monkeypatch.setattr("signal.signal", lambda *a, **kw: None)

        def stop_sleep(_seconds):
            raise _StopTrace
        monkeypatch.setattr("time.sleep", stop_sleep)
        with pytest.raises(_StopTrace):
            ccm_commands.cmd_debug_trace("alpha", interval=5.0)
        assert seen["prev_bg_active"] is flag

    def test_tick_line_contains_context_columns(self, monkeypatch,
                                                capsys):
        rows = "main:@1\talpha\t/dir/alpha"
        out, err = self._run_one_tick(monkeypatch, capsys,
                                      rows=rows, needle="alpha")
        assert "raw=IDLE" in out
        assert "prev=-" in out
        assert "default[idle]" in out
        assert "→ IDLE" in out and "[WRITE]" in out
        # No claude here, so nothing published to compare against.
        assert "cli=-/none@-,- → IDLE:identity:none" in out
        # Header documents the trace target and columns.
        assert "interval=5.0s" in err

    def test_no_match_exits(self, monkeypatch):
        monkeypatch.setattr(ccm_core, "get_session", lambda: "main")
        # Neither a project match nor a resolvable tmux target: the
        # display-message probe returns "" for an unknown target.
        monkeypatch.setattr(ccm_core, "tmux_cmd",
                            lambda *a, **kw: "main:1\talpha\t/dir/alpha"
                            if a[0] == "list-windows" else "")
        with pytest.raises(SystemExit):
            ccm_commands.cmd_debug_trace("ghost")

    def test_no_session_exits(self, monkeypatch):
        monkeypatch.setattr(ccm_core, "get_session", lambda: None)
        with pytest.raises(SystemExit):
            ccm_commands.cmd_debug_trace("alpha")


class TestDebugTraceStopsByItself:
    """A trace started in the background outlives whatever started it,
    so it has to end on its own: when the window it watches is gone
    (or its server was replaced), and after a time limit."""

    LIVE = "main:1\t@1\t100"

    def _run(self, monkeypatch, capsys, *, windows, max_time=0,
             interval=1.0, ticks=50):
        """windows: display-message replies, one per loop pass (the
        first is the lookup at start); the last one repeats. A fake
        clock advances by `interval` per sleep. Returns (stderr,
        session:index targets scanned, display-message targets,
        clock at exit)."""
        clock = {"now": 1000.0}
        replies = list(windows)
        scanned_targets = []
        looked_up = []
        monkeypatch.setattr(ccm_core, "get_session", lambda: "main")
        monkeypatch.setattr(ccm_commands, "_resolve_trace_target",
                            lambda _: ("main:1", "alpha", "/dir/alpha"))

        def tmux(*args, **kw):
            if args[0] == "display-message":
                looked_up.append(args[args.index("-t") + 1])
                return replies.pop(0) if len(replies) > 1 else replies[0]
            if args[0] == "show-option" and "@ccm_prev_state" in args:
                scanned_targets.append(args[args.index("-t") + 1])
            return ""
        monkeypatch.setattr(ccm_core, "tmux_cmd", tmux)
        monkeypatch.setattr(ccm_core, "ps_snapshot", lambda: "")
        monkeypatch.setattr(ccm_detection, "build_detection_context",
                            lambda *a, **kw: make_ctx(raw="IDLE"))
        rule = ccm_rules.Rule(name="default", phase="idle")
        monkeypatch.setattr(ccm_detection, "resolve_state_from_context",
                            lambda ctx, d, events_out=None: ("IDLE", rule, None))
        monkeypatch.setattr("signal.signal", lambda *a, **kw: None)
        monkeypatch.setattr("time.monotonic", lambda: clock["now"])
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) > ticks:
                raise _StopTrace
            clock["now"] += interval
        monkeypatch.setattr("time.sleep", sleep)
        ccm_commands.cmd_debug_trace("alpha", interval=interval,
                                     max_time=max_time)
        return (capsys.readouterr().err, scanned_targets, looked_up,
                clock["now"] - 1000.0)

    def test_stops_when_window_is_gone_past_the_grace(self, monkeypatch,
                                                      capsys):
        # Seen at t=0 and t=1, gone from t=2 (":\t\t" is what tmux
        # returns for a closed window; a dead server gives "").
        err, scanned, _, elapsed = self._run(
            monkeypatch, capsys,
            windows=[self.LIVE, self.LIVE, self.LIVE, ":\t\t"])
        assert "window @1 is gone" in err
        assert len(scanned) == 2
        # Missing since t=2, so it stops at t=2+5.
        assert elapsed == 2 + ccm_commands.TRACE_TARGET_GONE_GRACE

    def test_grace_is_five_seconds(self):
        assert ccm_commands.TRACE_TARGET_GONE_GRACE == 5.0

    def test_missing_just_under_the_grace_does_not_stop(self, monkeypatch,
                                                       capsys):
        # Missing at t=1..t=5 (4 s since first miss at t=1 when last
        # checked), then back: no stop until the time limit.
        err, scanned, _, _ = self._run(
            monkeypatch, capsys, max_time=12,
            windows=[self.LIVE, self.LIVE, "", "", "", "", "", self.LIVE])
        assert "is gone" not in err
        assert "reached the 12s limit" in err
        assert len(scanned) == 7

    def test_looks_up_the_pinned_window_id(self, monkeypatch, capsys):
        _, _, looked_up, _ = self._run(monkeypatch, capsys, max_time=3,
                                       windows=[self.LIVE])
        assert looked_up[0] == "main:1"
        assert set(looked_up[1:]) == {"@1"}

    def test_restarted_server_stops_the_trace(self, monkeypatch, capsys):
        # Same window id and position, different server pid: a window
        # of a new server, not the one traced.
        err, scanned, _, elapsed = self._run(
            monkeypatch, capsys, max_time=10,
            windows=[self.LIVE, self.LIVE, "main:1\t@1\t200"])
        assert "tmux server restarted" in err
        assert len(scanned) == 1
        assert elapsed == 1

    def test_stops_at_the_time_limit(self, monkeypatch, capsys):
        err, scanned, _, _ = self._run(monkeypatch, capsys, max_time=3,
                                       windows=[self.LIVE])
        assert "reached the 3s limit" in err
        assert len(scanned) == 3

    def test_zero_means_no_limit(self, monkeypatch, capsys):
        with pytest.raises(_StopTrace):
            self._run(monkeypatch, capsys, max_time=0, ticks=200,
                      windows=[self.LIVE])

    def test_follows_a_moved_window(self, monkeypatch, capsys):
        # Read by id throughout, so the move changes nothing it reads.
        _, scanned, _, _ = self._run(monkeypatch, capsys, max_time=3, windows=[
            self.LIVE, self.LIVE, "main:7\t@1\t100"])
        assert scanned == ["@1", "@1", "@1"]

    def test_header_states_how_it_stops(self, monkeypatch, capsys):
        with pytest.raises(_StopTrace):
            self._run(monkeypatch, capsys, max_time=43200,
                      windows=[self.LIVE], ticks=0)
        err = capsys.readouterr().err
        assert "stops by itself when the window closes or after 12h" in err

    def test_unidentifiable_window_exits(self, monkeypatch, capsys):
        with pytest.raises(SystemExit):
            self._run(monkeypatch, capsys, windows=[":\t\t"])


class TestDebugTraceMaxTimeArgument:
    def _parse(self, *extra):
        parser, _ = ccm_core._build_parser()
        return parser.parse_args(
            ["debug", "trace", "alpha", *extra])

    def test_default_is_twelve_hours(self):
        assert self._parse().max_time == 12 * 3600

    def test_zero_is_accepted(self):
        assert self._parse("--max-time", "0").max_time == 0

    def test_negative_is_rejected(self):
        with pytest.raises(SystemExit):
            self._parse("--max-time", "-1")

    def test_non_number_is_rejected(self):
        with pytest.raises(SystemExit):
            self._parse("--max-time", "1h")


class TestResolveTraceTarget:
    """`debug trace` accepts an unregistered tmux target so a probe
    session — the kind spun up for an experiment and never registered
    as a ccm project — can be observed directly instead of by grepping
    across every session's event log."""

    WINDOWS = "main:@1\talpha\t/dir/alpha"

    def _tmux(self, *, windows=WINDOWS, display=""):
        def side_effect(*args, **kw):
            if args[0] == "list-windows":
                return windows
            if args[0] == "display-message":
                return display
            return ""
        return side_effect

    def test_project_match_wins_over_tmux_target(self, monkeypatch):
        # A registered project must keep its meaning even when tmux
        # would also resolve the same string, so pass 1 runs first.
        monkeypatch.setattr(
            ccm_core, "tmux_cmd",
            self._tmux(display="other:@9\t/somewhere/else"))
        assert ccm_commands._resolve_trace_target("alpha") == (
            "main:@1", "alpha", "/dir/alpha")

    def test_pane_id_resolves_with_pane_cwd(self, monkeypatch):
        monkeypatch.setattr(
            ccm_core, "tmux_cmd",
            self._tmux(display="probe:@0\t/w/probe-dir"))
        win, label, d = ccm_commands._resolve_trace_target("%42")
        assert win == "probe:@0"
        assert d == "/w/probe-dir"
        # The label must say the target is not a ccm project, so trace
        # output is never mistaken for a managed window.
        assert "unregistered" in label

    def test_window_id_resolves(self, monkeypatch):
        monkeypatch.setattr(
            ccm_core, "tmux_cmd", self._tmux(display="probe:@7\t/w/w"))
        win, _, d = ccm_commands._resolve_trace_target("@7")
        assert (win, d) == ("probe:@7", "/w/w")

    def test_a_project_window_is_found_by_id(self, monkeypatch):
        seen = []
        def tmux(*a, **k):
            seen.append(a)
            return self.WINDOWS if a[0] == "list-windows" else ""
        monkeypatch.setattr(ccm_core, "tmux_cmd", tmux)
        ccm_commands._resolve_trace_target("alpha")
        assert seen[0][-1].startswith("#{session_name}:#{window_id}")

    def test_a_project_window_without_an_id_is_not_followed(self, monkeypatch):
        monkeypatch.setattr(ccm_core, "tmux_cmd",
                            self._tmux(windows="main:\talpha\t/dir/alpha", display=":"))
        assert ccm_commands._resolve_trace_target("alpha") is None

    def test_unknown_target_returns_none(self, monkeypatch):
        # tmux behaviour: `display-message -t %9999` exits 0 and
        # substitutes empty fields, so the reply is the bare ":"
        # separator rather than "". The stub returns that response.
        monkeypatch.setattr(ccm_core, "tmux_cmd", self._tmux(display=":"))
        assert ccm_commands._resolve_trace_target("ghost") is None

    def test_unknown_target_with_cwd_field_returns_none(self, monkeypatch):
        # Same empty-target reply, but with the cwd field present.
        monkeypatch.setattr(ccm_core, "tmux_cmd", self._tmux(display=":\t"))
        assert ccm_commands._resolve_trace_target("ghost") is None

    def test_empty_display_reply_returns_none(self, monkeypatch):
        monkeypatch.setattr(ccm_core, "tmux_cmd", self._tmux(display=""))
        assert ccm_commands._resolve_trace_target("ghost") is None

    @pytest.mark.parametrize("blank", ["", "   ", "\t"])
    def test_blank_target_returns_none(self, monkeypatch, blank):
        """An empty needle is a substring of every name, so the pass-1
        substring loop would return whichever project is listed first
        and trace a window the caller never named."""
        monkeypatch.setattr(
            ccm_core, "tmux_cmd", self._tmux(display="probe:0\t/tmp/p"))
        assert ccm_commands._resolve_trace_target(blank) is None

    def test_target_without_cwd_field_still_resolves(self, monkeypatch):
        # A pane whose current path tmux cannot report yields an empty
        # dir rather than refusing: the event-log path is keyed on
        # session_id, so a missing cwd degrades JSONL lookup only.
        monkeypatch.setattr(
            ccm_core, "tmux_cmd", self._tmux(display="probe:@0"))
        win, _, d = ccm_commands._resolve_trace_target("%1")
        assert (win, d) == ("probe:@0", "")

    def test_no_registered_windows_falls_through_to_tmux(self, monkeypatch):
        monkeypatch.setattr(
            ccm_core, "tmux_cmd",
            self._tmux(windows="", display="probe:@0\t/w/p"))
        assert ccm_commands._resolve_trace_target("%1")[0] == "probe:@0"



# ─── cmd_open ───

class TestCmdOpen:
    @pytest.mark.parametrize("has_history", [True, False])
    def test_open_always_resumes(self, tmp_path, monkeypatch, has_history):
        """The command runs after a `cd` in the caller's shell, where a
        directory-change hook can move the CLI's transcript location
        before it starts; ccm never claims there is nothing to
        resume, so `ccm open` types `--continue` with no fallback."""
        import ccm_jsonl
        projects = tmp_path / "projects"; projects.mkdir()
        monkeypatch.setattr(ccm_jsonl, "CLAUDE_PROJECTS_DIR", str(projects))
        proj_dir = tmp_path / "my-project"; proj_dir.mkdir()
        if has_history:
            slug = projects / ccm_jsonl._project_slug(str(proj_dir.resolve())); slug.mkdir()
            (slug / "s.jsonl").write_text("{}\n")
        typed = []
        monkeypatch.setattr(ccm_core, "tmux_cmd", lambda *a: typed.append(a) or "")
        monkeypatch.setattr(ccm_core, "tmux_query",
                            lambda *a: pytest.fail("ccm open consulted the tmux environment"))

        ccm_commands.cmd_open(str(proj_dir))

        assert len(typed) == 1 and typed[0][0] == "send-keys"
        assert typed[0][1].endswith(f" && {ccm_constants.CLAUDE_CMD}")
        assert "||" not in typed[0][1] and "2>" not in typed[0][1]


class TestCmdResetWindow:
    def test_resets_the_current_window_by_id(self, monkeypatch):
        seen = []
        monkeypatch.setattr(ccm_core, "tmux_cmd", lambda *a, **k: "main\t@4")
        monkeypatch.setattr(ccm_commands.ccm_window, "reset_window_after_attach", seen.append)
        ccm_commands.cmd_reset_window()
        assert seen == ["main:@4"]

    def test_without_an_id_nothing_is_reset(self, monkeypatch):
        seen = []
        monkeypatch.setattr(ccm_core, "tmux_cmd", lambda *a, **k: "main\t")
        monkeypatch.setattr(ccm_commands.ccm_window, "reset_window_after_attach", seen.append)
        ccm_commands.cmd_reset_window()
        assert seen == []
