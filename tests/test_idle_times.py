"""The window times an IDLE spell leaves, written and judged by tmux."""
import os
import subprocess
import tempfile
import uuid

import pytest

import ccm_core
import ccm_detection
import ccm_runtime


@pytest.fixture
def server(monkeypatch, tmp_path):
    """An isolated tmux server; `ccm_core.tmux_cmd` talks to it. The
    sockets sit in a short directory: socket paths are length-limited."""
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="ccm-idle.") as sockets:
        name = f"ccm-idle-{uuid.uuid4().hex[:8]}"
        env = dict(os.environ, TMUX_TMPDIR=sockets, HOME=str(tmp_path))
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)

        def run(*args):
            return subprocess.run(["tmux", "-L", name, "-f", "/dev/null", *args],
                                  env=env, capture_output=True, text=True, timeout=5)

        def tmux(*args):
            done = run(*args)
            return done.stdout.strip() if done.returncode == 0 else ""

        try:
            started = run("new-session", "-d", "-P", "-F", "#{window_id}", "/bin/sh")
            assert started.returncode == 0, started.stderr
            window = started.stdout.strip()
            monkeypatch.setattr(ccm_core, "tmux_cmd", lambda *a, **k: tmux(*a))
            yield tmux, window
        finally:
            run("kill-server")


def options(tmux, window):
    return {name: tmux("show-options", "-wqv", "-t", window, name)
            for name in ("@ccm_prev_state", *ccm_detection.IDLE_TIMES)}


@pytest.mark.live_subprocess
@pytest.mark.parametrize("state", ["BUSY", "PERMIT", "SHELL"])
def test_any_state_but_idle_drops_the_idle_times(server, state):
    tmux, window = server
    for option in ccm_detection.IDLE_TIMES:
        tmux("set-option", "-wt", window, option, "100")
    ccm_detection._set_win_state(window, state)
    assert options(tmux, window) == {
        "@ccm_prev_state": state, "@ccm_completed_at": "", "@ccm_idle_since": ""}


@pytest.mark.live_subprocess
def test_idle_keeps_the_idle_times(server):
    tmux, window = server
    for option in ccm_detection.IDLE_TIMES:
        tmux("set-option", "-wt", window, option, "100")
    ccm_detection._set_win_state(window, "IDLE")
    assert options(tmux, window) == {
        "@ccm_prev_state": "IDLE", "@ccm_completed_at": "100", "@ccm_idle_since": "100"}


@pytest.mark.live_subprocess
def test_idle_with_a_finished_turn_records_it_with_the_state(server):
    tmux, window = server
    tmux("set-option", "-wt", window, "@ccm_prev_state", "BUSY")
    ccm_detection._set_win_state(window, "IDLE", completed_at=300)
    assert options(tmux, window) == {
        "@ccm_prev_state": "IDLE", "@ccm_completed_at": "300", "@ccm_idle_since": ""}


@pytest.mark.live_subprocess
@pytest.mark.parametrize("value, unknown", [("", "1"), ("0", "1"), ("5", "0")])
def test_a_time_is_unknown_when_empty_or_zero(server, value, unknown):
    tmux, window = server
    if value:
        tmux("set-option", "-wt", window, "@ccm_completed_at", value)
    fmt = ccm_runtime._unknown("#{@ccm_completed_at}")
    assert tmux("display-message", "-p", "-t", window, fmt) == unknown


def start_clock(tmux, window, now):
    tmux("if-shell", "-F", "-t", window, ccm_runtime._START_IDLE_CLOCK,
         f"set-option -wt {window} @ccm_idle_since {now}")


@pytest.mark.live_subprocess
@pytest.mark.parametrize("state, option", [
    ("SHELL", None),                    # the session ended meanwhile
    ("IDLE", None),                     # the window shows activity
    ("IDLE", "@ccm_completed_at"),      # a turn completed meanwhile
    ("IDLE", "@ccm_idle_since"),        # a clock already runs
])
def test_the_clock_does_not_start_when_a_time_is_known(server, state, option):
    tmux, window = server
    assert tmux("display-message", "-p", "-t", window, "#{window_activity}") not in ("", "0")
    tmux("set-option", "-wt", window, "@ccm_prev_state", state)
    if option:
        tmux("set-option", "-wt", window, option, "100")
    start_clock(tmux, window, 200)
    assert options(tmux, window)["@ccm_idle_since"] == ("100" if option == "@ccm_idle_since" else "")


def clock_condition(tmux, window):
    """The start condition with its activity term made unknown: tmux
    always knows a live window's activity."""
    fmt = ccm_runtime._START_IDLE_CLOCK.replace("#{window_activity}", "")
    return tmux("display-message", "-p", "-t", window, fmt)


@pytest.mark.live_subprocess
def test_the_clock_condition_holds_with_every_time_unknown(server):
    tmux, window = server
    tmux("set-option", "-wt", window, "@ccm_prev_state", "IDLE")
    tmux("set-option", "-wt", window, "@ccm_completed_at", "0")
    assert clock_condition(tmux, window) == "1"
    # The real condition sees the window's activity.
    assert tmux("display-message", "-p", "-t", window, ccm_runtime._START_IDLE_CLOCK) == "0"


@pytest.mark.live_subprocess
@pytest.mark.parametrize("state, option", [
    ("SHELL", None),
    ("IDLE", "@ccm_completed_at"),
    ("IDLE", "@ccm_idle_since"),
])
def test_each_known_time_or_state_alone_fails_the_condition(server, state, option):
    tmux, window = server
    tmux("set-option", "-wt", window, "@ccm_prev_state", state)
    if option:
        tmux("set-option", "-wt", window, option, "100")
    assert clock_condition(tmux, window) == "0"
