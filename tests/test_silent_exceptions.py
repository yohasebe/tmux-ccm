"""Tests for the "silent exception class" of bug.

A failure path caught by a broad `except Exception:` clause or by
`log_caught_exception` stays silent. Tests that mock the called
function pass even when the real function would NameError.

This module specifically exercises the HAPPY path of every
silent-exception site: that is, the test fails if the function
raises any NameError / AttributeError / ImportError class bug,
even though production-time the same bug would silently log.

Sites covered here:
  - `ccm_commands._autosave_trigger`
  - `ccm_snapshot.cmd_snapshot_load` post-load autosave
  - `inject_status.inject_status` main entry (smoke)
  - `dashboard.Dashboard._refresh_loop` one-iteration body (smoke)

Already covered by direct tests elsewhere (see test_runtime.py,
TestCmdStopAll in test_commands.py): `_force_autosave`,
`periodic_autosave`, `cmd_stop --all`."""

import json
import os
from unittest.mock import patch, MagicMock

import pytest

import ccm_commands
import ccm_core
import ccm_snapshot


class TestAutosaveTrigger:
    """`_autosave_trigger` is called from cmd_add / cmd_remove /
    cmd_unregister / cmd_rename. A NameError-class bug here would
    leak `Autosave failed: ...` warnings on every lifecycle action
    while users assumed the snapshot was up to date."""

    @patch("ccm_snapshot.cmd_snapshot_save")
    def test_calls_snapshot_save(self, mock_save):
        ccm_commands._autosave_trigger()
        mock_save.assert_called_once_with("_autosave", quiet=True)

    @patch("ccm_core.ccm_warn")
    @patch("ccm_snapshot.cmd_snapshot_save", side_effect=OSError("disk full"))
    def test_swallows_exception_and_warns(self, mock_save, mock_warn):
        # Best-effort: must not propagate, but must surface the failure.
        ccm_commands._autosave_trigger()
        mock_warn.assert_called_once()
        assert "Autosave failed" in mock_warn.call_args.args[0]


class TestSnapshotLoadAutosave:
    """`cmd_snapshot_load` writes `_autosave` after restoring all
    projects so `ccm start <name>` followed by a fresh ccm session
    has the right starting point. The post-load save is wrapped in
    a broad `except Exception` and the existing snapshot tests mock
    `_autosave_trigger` away — so a NameError in the save call
    site (or its callees) would be silent."""

    @patch("ccm_core.project_exists", return_value=False)
    @patch("ccm_core.require_session", lambda: "main")
    @patch("ccm_core.get_session", return_value="main")
    def test_post_load_autosave_invokes_save(
        self, mock_session, mock_exists, tmp_path
    ):
        # Minimal valid snapshot.
        proj_dir = tmp_path / "proj"
        proj_dir.mkdir()
        snap_data = {
            "version": 1,
            "name": "test-load",
            "created": "2026-05-04T00:00:00+0000",
            "projects": [{"name": "proj", "dir": str(proj_dir),
                          "auto_start_claude": False}],
        }
        (tmp_path / "test-load.json").write_text(json.dumps(snap_data))

        # Stub cmd_add so we don't recurse into tmux. The post-load
        # autosave is what we want to observe.
        with patch("ccm_commands.cmd_add"), \
             patch.object(ccm_snapshot, "_save_locked") as mock_save:
            old_dir = ccm_core.CCM_SNAPSHOT_DIR
            ccm_core.CCM_SNAPSHOT_DIR = str(tmp_path)
            try:
                ccm_snapshot.cmd_snapshot_load("test-load")
            finally:
                ccm_core.CCM_SNAPSHOT_DIR = old_dir

        # The post-load autosave call site
        # must invoke _save_locked("_autosave", asked=True). A
        # NameError-class bug there would silently warn ("Failed to
        # save autosave snapshot after load") with the broad except.
        autosave_calls = [
            c for c in mock_save.call_args_list
            if c.args[:1] == ("_autosave",)
        ]
        assert len(autosave_calls) == 1
        assert autosave_calls[0].kwargs.get("asked") is True


class TestInjectStatusSmoke:
    """`inject_status()` runs every status-interval (1-15s by tmux
    convention). It has no direct test coverage and a top-level
    `except Exception: log_caught_exception` swallows any
    NameError-class bug. This smoke test invokes the function with
    every external stubbed and asserts no exception escapes."""

    @pytest.fixture(autouse=True)
    def no_settings_read(self, monkeypatch):
        monkeypatch.setattr(ccm_core, "prefetch_global_options", lambda names: None)

    def test_inject_status_runs_without_nameerror(self, tmp_path, monkeypatch):
        import inject_status

        monkeypatch.setattr(ccm_core, "CCM_TMP_DIR", str(tmp_path))
        # acquire_lockfile expects the tmp dir to exist.
        os.makedirs(str(tmp_path), exist_ok=True)

        # Stub every external call sites reaches.
        with patch("inject_status.tmux_cmd", return_value=""), \
             patch("inject_status.tmux_batch"), \
             patch("inject_status.build_project_list", return_value=[]), \
             patch("inject_status.update_window_names"), \
             patch("inject_status.periodic_autosave"), \
             patch("inject_status.auto_exit_idle"), \
             patch("inject_status.detect_external_status_change"), \
             patch("inject_status.sanitize_orig_status"):
            # Should not raise. Lockfile may be acquired or not depending
            # on prior test state — both branches must complete cleanly.
            inject_status.inject_status()

    def test_force_fast_runs_even_when_lock_is_held(self, monkeypatch):
        """The focus-refresh path (`force_fast=True`, fired on a window
        switch) must NOT skip when another inject-status holds the
        lock. It is read-only on `@ccm_prev_state` (cached render), so
        it cannot cause the state flicker the lock guards against — and
        skipping it would leave the highlight stalled until the next
        tick whenever a switch lands during a periodic
        full-detection tick. Pin that it runs the
        impl AND issues the redraw even with the lock held."""
        import inject_status

        impl = patch("inject_status._inject_status_impl").start()
        # Lock held → acquire_lockfile returns None.
        patch("inject_status.acquire_lockfile", return_value=None).start()
        refreshed = []
        patch("inject_status.tmux_cmd",
              side_effect=lambda *a: refreshed.append(a) or "").start()
        try:
            inject_status.inject_status(force_fast=True)
        finally:
            patch.stopall()

        impl.assert_called_once()
        assert impl.call_args.kwargs.get("force_fast") is True
        assert ("refresh-client", "-S") in refreshed, (
            "force_fast must force a redraw even when the lock is held"
        )

    def test_periodic_path_still_skips_when_lock_is_held(self, monkeypatch):
        """The full-detection (periodic) path must still skip when the
        lock is held — two detections racing both write
        @ccm_prev_state and flicker the state. Only force_fast is
        exempt from the skip."""
        import inject_status

        impl = patch("inject_status._inject_status_impl").start()
        patch("inject_status.acquire_lockfile", return_value=None).start()
        try:
            inject_status.inject_status(force_fast=False)
        finally:
            patch.stopall()

        impl.assert_not_called()

    def test_a_full_pass_waits_for_another_to_end(self, monkeypatch, tmp_path):
        import inject_status

        monkeypatch.setattr(inject_status, "CCM_TMP_DIR", str(tmp_path))
        held = inject_status.acquire_lockfile()
        assert inject_status.acquire_lockfile() is None
        monkeypatch.setattr(inject_status.time, "sleep", lambda s: held.close())
        taken = inject_status.acquire_lockfile(wait=2)
        assert taken is not None
        taken.close()

        order = []
        monkeypatch.setattr(inject_status, "acquire_lockfile",
                            lambda wait=0: order.append("lock") or open(os.devnull))
        monkeypatch.setattr(ccm_core, "prefetch_global_options",
                            lambda names: order.append("settings"))
        monkeypatch.setattr(inject_status, "_inject_status_impl",
                            lambda force_fast: order.append("pass"))
        inject_status.inject_status()
        assert order == ["lock", "settings", "pass"]

        waits = []
        monkeypatch.setattr(inject_status, "acquire_lockfile",
                            lambda wait=0: waits.append(wait))
        monkeypatch.setattr(inject_status, "_inject_status_impl", lambda force_fast: None)
        monkeypatch.setattr(inject_status, "tmux_cmd", lambda *a: "")
        inject_status.inject_status()
        inject_status.inject_status(force_fast=True)
        assert waits[0] > 0
        assert waits[1] == 0


class TestDashboardRefreshLoopSmoke:
    """`Dashboard._refresh_loop` runs in a thread on every dashboard
    open. It has its own `except Exception: log_caught_exception`
    around `build_project_list`, so any NameError there would silent-
    fail. This test exercises one loop iteration with stubs."""

    def test_refresh_loop_one_iteration(self, monkeypatch):
        import dashboard
        # Speed up the loop's sleep waits.
        monkeypatch.setattr("dashboard_refresh.REFRESH_INTERVAL", 0.0)
        steps = []
        monkeypatch.setattr("dashboard_refresh.time.sleep",
                            lambda *_: steps.append("sleep"))

        # The loop's own `except Exception: log_caught_exception(...)`
        # would swallow exactly the NameError/AttributeError class of
        # bug this smoke test exists to catch — making the test pass
        # while its mission fails. Record every silent catch and
        # assert none happened.
        caught = []
        monkeypatch.setattr(
            "dashboard_refresh.log_caught_exception",
            lambda scope: caught.append(scope),
        )
        monkeypatch.setattr(
            "dashboard_render.log_caught_exception",
            lambda scope: caught.append(scope),
        )
        # The header notices the loop gathers ask tmux and read files.
        monkeypatch.setattr("dashboard_render.get_session", lambda: "main")
        for name in ("hooks_log_warning", "disable_all_hooks_warning",
                     "managed_hooks_only_warning", "spool_expired_warning"):
            monkeypatch.setattr(f"dashboard_render.{name}", lambda: None)
        for name in ("shell_cluster_warnings", "hook_silence_warnings"):
            monkeypatch.setattr(f"dashboard_render.{name}", lambda projects: [])

        # Construct without curses (avoid full render path). Every
        # attribute `_refresh_loop` touches must be initialised here;
        # when adding an attribute to Dashboard.__init__ that the
        # refresh loop reads, add it here too or this test will flag
        # the omission via the `caught` assertion below.
        d = dashboard.Dashboard.__new__(dashboard.Dashboard)
        import threading
        d.lock = threading.Lock()
        d.projects = []
        d.selected = 0
        d._display_order = []
        d._pushed_states = {}
        d.initial_load = True
        d.data_dirty = False
        d.running = True
        d.preview_enabled = False
        d.mode = "dashboard"
        d._last_preview_target = ""
        d.bg_visible = False
        d.bg_sessions = []

        # Exit after one body cycle: the data-source stub flips
        # `running` off so the next outer-loop check terminates.
        def stop_loop(*_a, **_kw):
            steps.append("build")
            d.running = False
            return []

        monkeypatch.setattr("dashboard_refresh.build_project_list", stop_loop)

        # The loop must complete without swallowing any exception.
        d._refresh_loop()
        # Detection starts at once: the first paint's rows wait for it.
        assert steps[0] == "build"
        assert caught == [], (
            f"_refresh_loop silently caught exception(s) in scope(s) "
            f"{caught} — the smoke test scaffold is missing an "
            f"attribute the loop now reads, or the loop body has a "
            f"real NameError-class bug."
        )


class TestTmuxBatchFailureLogging:
    """`tmux_batch` chains commands with `;` — when tmux rejects ANY
    command in the chain, it aborts the rest, so one bad value can
    silently drop every subsequent write. A non-zero exit must land
    in the silent-exception log so the errors-burst canary surfaces
    it within minutes."""

    def _read_log(self):
        import json
        if not os.path.exists(ccm_core.CCM_ERRORS_LOG):
            return []
        with open(ccm_core.CCM_ERRORS_LOG, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def test_nonzero_exit_is_logged(self, monkeypatch):
        fake = MagicMock()
        fake.returncode = 1
        fake.stderr = "unknown value: 6\n"
        with patch("ccm_core.subprocess.run", return_value=fake):
            ccm_core.tmux_batch(
                ("set", "-g", "status", "6"),
                ("set", "-g", "status-format[2]", "content"),
            )
        records = self._read_log()
        assert len(records) == 1
        assert records[0]["scope"] == "tmux_batch"
        assert "unknown value: 6" in records[0]["msg"]

    def test_zero_exit_logs_nothing(self, monkeypatch):
        fake = MagicMock()
        fake.returncode = 0
        fake.stderr = ""
        with patch("ccm_core.subprocess.run", return_value=fake):
            ccm_core.tmux_batch(("set", "-g", "status", "5"))
        assert self._read_log() == []


class TestAutosaveTriggerRetry:
    """A capture that saw the windows change is tried again before the
    failure is reported."""

    def _changed(self):
        return ccm_snapshot.store.CaptureChanged("changed")

    @patch("ccm_commands.time.sleep")
    @patch("ccm_core.ccm_warn")
    def test_changed_capture_is_retried_without_a_warning(self, mock_warn, mock_sleep):
        with patch("ccm_snapshot.cmd_snapshot_save",
                   side_effect=[self._changed(), True]) as mock_save:
            ccm_commands._autosave_trigger()
        assert mock_save.call_count == 2
        mock_sleep.assert_called_once_with(ccm_commands._AUTOSAVE_RETRY_SEC)
        mock_warn.assert_not_called()

    @patch("ccm_commands.time.sleep")
    @patch("ccm_core.ccm_warn")
    def test_third_attempt_that_saves_does_not_warn(self, mock_warn, mock_sleep):
        with patch("ccm_snapshot.cmd_snapshot_save",
                   side_effect=[self._changed(), self._changed(), True]) as mock_save:
            ccm_commands._autosave_trigger()
        assert mock_save.call_count == 3
        assert mock_sleep.call_count == 2
        mock_warn.assert_not_called()

    @patch("ccm_commands.time.sleep")
    @patch("ccm_core.ccm_warn")
    def test_capture_that_keeps_changing_warns_once(self, mock_warn, mock_sleep):
        with patch("ccm_snapshot.cmd_snapshot_save",
                   side_effect=[self._changed() for _ in range(3)]) as mock_save:
            ccm_commands._autosave_trigger()
        assert mock_save.call_count == 3
        assert mock_sleep.call_count == 2
        mock_warn.assert_called_once()
        assert "Autosave failed" in mock_warn.call_args.args[0]

    @patch("ccm_commands.time.sleep")
    @patch("ccm_core.ccm_warn")
    @patch("ccm_snapshot.cmd_snapshot_save", side_effect=OSError("disk full"))
    def test_other_failures_are_not_retried(self, mock_save, mock_warn, mock_sleep):
        ccm_commands._autosave_trigger()
        mock_save.assert_called_once()
        mock_sleep.assert_not_called()
        mock_warn.assert_called_once()
