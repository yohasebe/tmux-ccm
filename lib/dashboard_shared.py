"""Definitions the dashboard's modules share: curses colour pair ids,
showing a window on attach, and the message an attach shows when it
could not start Claude."""

import ccm_window
from ccm_core import get_session, is_window_id, tmux_cmd, tmux_literal, tmux_query


# Color pair IDs (curses-specific, dashboard only)
C_PERMIT = 1
C_BUSY = 2
C_COMPLETED = 3
C_IDLE = 4
C_SHELL = 5
C_DIM = 6
C_CYAN = 7
C_YELLOW = 8
C_SYNCING = 9
# The ccm logo cells (rose / amber / sage, black letters) drawn at the top
# of a docked dashboard, which has no popup title to carry the logo.
C_LOGO_C1 = 10
C_LOGO_C2 = 11
C_LOGO_M = 12
C_DOCK_EDGE = 13
LOGO_CELLS = ((" c ", C_LOGO_C1), (" c ", C_LOGO_C2), (" m ", C_LOGO_M))

STATE_COLOR_PAIR = {
    "PERMIT": C_PERMIT, "BUSY": C_BUSY,
    "IDLE": C_IDLE, "SHELL": C_SHELL, "DOWN": C_SHELL,
}


def attach_target(project):
    """`project`'s window as `session:@id`: that window in that session,
    whatever its number is by now. None when its id is not known: the
    number it was listed under may belong to another window by now."""
    if not is_window_id(project.window_id or ""):
        return None
    return f"{project.win_target.partition(':')[0]}:{project.window_id}"


#: Said when the row's window id is not known.
UNIDENTIFIED_MESSAGE = "The window could not be identified; refresh and try again"


def window_still_there(target):
    """True while the session in `target` (`session:@id`) still has
    that window. A window moved to another session meanwhile has not,
    and an attach to it would show the session's current window
    instead."""
    session, _, window = target.partition(":")
    listed = tmux_query("list-windows", "-t", session, "-F",
                        "#{window_id}\t#{window_index}")
    return listed is not None and any(
        window in line.split("\t") for line in listed.split("\n"))


def switch_to(target):
    """Show window `target` (`session:@id`): select the window in its
    session, then switch the client there. True when both took. The
    select goes first, so a window that has left the session since it
    was checked fails before the client is moved anywhere."""
    session = target.partition(":")[0]
    if tmux_query("select-window", "-t", target) is None:
        return False
    if session != get_session():
        return tmux_query("switch-client", "-t", session) is not None
    return True


#: Said when the window to attach to has left its session.
MOVED_MESSAGE = "The window has moved; select it again"


def _announce_unlaunched(result):
    """After an attach that meant to start Claude: when nothing could
    be started, say so on the tmux message line — the dashboard is
    the main attach path and the popup is gone by the time the user
    would otherwise notice an empty shell. Silent for the outcomes
    that need no action (launched, already running, auto-start off)."""
    if result is not None and result.outcome == ccm_window.UNAVAILABLE:
        tmux_cmd("display-message", "-d", "8000",
                 "ccm: " + tmux_literal(result.reason or "Claude not auto-started — no pane "
                 "could be verified as a shell prompt. Start it by hand."))
