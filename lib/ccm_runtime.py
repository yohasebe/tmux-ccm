"""ccm runtime maintenance helpers.

Side-effecting utilities run by the polling loop (`inject_status`)
once per refresh cycle, after the per-window detection pipeline has
finished:

  - `update_window_names` rewrites tmux window names so the icon
    matches the freshly-resolved state. Cheap; runs every cycle.
  - `auto_exit_idle` walks all ccm windows, finds projects that
    have been IDLE longer than `@ccm-idle-timeout` (or the default
    `IDLE_EXIT_TIMEOUT`), and sends `/exit` to free the Claude
    process. Skipped for the currently focused window so the user
    is never logged out from under their cursor.
  - `_force_autosave` / `periodic_autosave` write the `_autosave`
    snapshot. The first is called synchronously after auto-exit so
    a vanished project is preserved for the next `ccm start`; the
    second runs every cycle but rate-limits itself to one save per
    2 minutes via a marker file of this tmux server.

Helpers late-bind to `ccm_core` for shared utilities (`tmux_cmd`,
`log_caught_exception`, `STATE_ICONS`, `IDLE_EXIT_TIMEOUT`,
`CCM_TMP_DIR`) so test mocks routed via `ccm_core.X` reach this
module unchanged. `ccm_detection._set_win_state` and
`ccm_snapshot.cmd_snapshot_save` are imported from their owning
modules directly.
"""

import json
import os
import time

import ccm_constants
import ccm_roles
import ccm_core
import ccm_detection
import ccm_notify
import ccm_pane_state
import ccm_signals
import ccm_snapshot
import ccm_spool


# ─── Window name update ───

def update_window_names(projects):
    """Rewrite tmux window names so each carries the current state
    icon. No-op for any window whose name already matches. Windows
    are matched to `projects` and renamed by id, so a window renumbered
    since the projects were built gets its own state."""
    all_windows = ccm_core.tmux_cmd(
        "list-windows", "-a", "-F",
        "#{window_id}\t#{@ccm_project}\t#{window_name}\t#{@ccm_dir}"
    )
    if not all_windows:
        return

    project_states = {p.window_id: p.state for p in projects if p.window_id}
    # build_project_list drops every window after the first that
    # shares a canonical directory (seen_dirs dedup), so a second
    # same-dir window never appears in `projects`. Without the dir
    # fallback below, project_states.get() missed it and the "IDLE"
    # default rewrote its name to the idle icon every poll cycle —
    # hiding the window's real state behind a stale lie. Map
    # canonical directory → state from the tracked (first) window so
    # the duplicate mirrors its sibling instead. Canonicalization
    # MUST match build_project_list's dedup key (ccm_core.canonical_dir).
    # Order-dependent limit: seen_dirs keeps the FIRST window per
    # directory, so when window 1 is SHELL and window 2 hosts the
    # running claude, window 2 inherits SHELL and gets the SHELL icon.
    dir_states = {}
    for p in projects:
        if p.dir:
            dir_states.setdefault(ccm_core.canonical_dir(p.dir), p.state)

    for line in all_windows.split("\n"):
        parts = line.split("\t")
        if len(parts) < 3 or not parts[0] or not parts[1]:
            continue
        window_id, project, current_name = parts[0], parts[1], parts[2]
        win_dir = parts[3] if len(parts) >= 4 else ""
        state = project_states.get(window_id)
        if state is None and win_dir:
            state = dir_states.get(ccm_core.canonical_dir(win_dir))
        if state is None:
            # Tagged window absent from the project list with no
            # same-dir sibling to inherit from (e.g. tagged mid-cycle,
            # after build_project_list ran). Skip rather than stamp a
            # wrong "IDLE" icon — the next cycle picks it up once the
            # project list sees it.
            continue
        icon = ccm_core.STATE_ICONS.get(state, "●")
        new_name = f"{icon} {project}"
        if current_name != new_name:
            ccm_core.tmux_cmd("rename-window", "-t", window_id, new_name)


# ─── Auto-exit idle sessions ───

def _has_shell_child(claude_pid, ps_lines):
    """True when the Claude process has a live shell child (a Bash tool
    job)."""
    for line in ps_lines:
        p = line.split()
        if (len(p) >= 4 and p[1] == str(claude_pid)
                and p[3] in ccm_constants.SHELL_FOREGROUND_COMMANDS):
            return True
    return False


def _window_has_background_work(panes_raw, ps_lines):
    """True when any pane in the window shows live background work,
    meaning auto-exit must leave the window alone.

    Two disjoint signals, either sufficient:

      1. A NON-Claude pane whose foreground command is not a shell
         and not a parked interactive tool — a batch job, dev
         server, `tail -f`, anything autonomous the user left
         running in a split. The window IS the project; work running
         anywhere in it means the project is active even if the
         Claude conversation has been idle for hours.

         Editors and pagers (`PARKED_FOREGROUND_COMMANDS`) are
         exempt: a parked nvim is ambient tooling, not evidence of
         activity. Active use of an editor refreshes
         `window_activity` (screen output) and resets the idle timer
         on its own, and exiting Claude leaves the sibling pane
         untouched — so the exemption cannot interrupt anything.
         Without it, a split-editor workflow silently disables
         auto-exit for every window that keeps an editor in a
         second pane.

      2. The Claude pane's process has a live SHELL child. Claude
         spawns a shell per Bash tool invocation, and that shell
         survives exactly as long as the job it runs — foreground OR
         `run_in_background`. MCP servers / LSP workers are direct
         children too but are never bare shells, so this does not
         false-positive on the standing worker set. A live shell
         child therefore means a tool job (possibly a background
         task whose completion will re-invoke Claude) is still
         running, and exiting Claude would orphan it.

    Deliberately conservative: false-keep costs one idle Claude
    process, false-exit interrupts real work — so anything that
    LOOKS like work counts as work. A window with a permanently
    running dev server or a parked editor will effectively never
    auto-exit; that is the intended trade-off, not a leak.

    Pane detection notes: `pane_current_command` cannot identify the
    Claude pane (the versioned-install symlink makes it report e.g.
    "2.1.207"), so Claude panes are identified by the same
    `find_claude_pid` process-tree walk detection uses, and the
    foreground-command check applies only to the remaining panes.
    Login-shell names carry a leading dash ("-zsh"); strip it before
    the shell-set membership test.
    """
    for line in (panes_raw or "").split("\n"):
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        # CCM_IGNORE'd panes are invisible to ccm — a hidden sidekick's
        # editor or Bash job must neither block auto-exit nor count as
        # the window's work.
        if len(parts) >= 4 and parts[3] and parts[3] != "0":
            continue
        pane_pid = parts[1]
        pane_cmd = parts[2] if len(parts) >= 3 else ""
        claude_pid = ccm_pane_state.find_claude_pid(pane_pid, ps_lines)
        if claude_pid:
            if _has_shell_child(claude_pid, ps_lines):
                return True
        else:
            cmd = pane_cmd.lstrip("-") if pane_cmd else ""
            if (cmd
                    and cmd not in ccm_constants.SHELL_FOREGROUND_COMMANDS
                    and cmd not in ccm_constants.PARKED_FOREGROUND_COMMANDS):
                return True
    return False


AUTO_EXIT_LOG_MAX_BYTES = int(
    os.environ.get("CCM_AUTO_EXIT_LOG_MAX_BYTES", str(1024 * 1024))
)


def auto_exit_log_path() -> str:
    """Where auto-exit records go. Resolved at call time so tests (and
    users) can redirect it without reload tricks."""
    return os.environ.get(
        "CCM_AUTO_EXIT_LOG",
        os.path.join(ccm_core.CCM_DATA_DIR, "state", "auto-exit.log"),
    )


def _log_auto_exit(project_name, session_id, idle_timeout, now) -> None:
    """Record that ccm, not the user, ended this session.

    Claude Code reports an auto-exit as `SessionEnd` with reason
    `prompt_input_exit` — the same value a user typing `/exit`
    produces — so this log is the only thing that tells them apart
    afterwards. The session id makes the record joinable with whatever
    else observed the session ending.

    Best-effort: failing to write must not turn a clean exit into an
    error. Rotates at the size cap like the other evidence logs.
    """
    try:
        path = auto_exit_log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            if os.path.getsize(path) >= AUTO_EXIT_LOG_MAX_BYTES:
                os.replace(path, path + ".1")
        except OSError:
            pass  # no log yet, or nothing to rotate
        record = {
            "ts": int(now),
            "project": project_name,
            "session": session_id or "",
            "idle": int(idle_timeout),
        }
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except Exception:
        pass


#: Where auto-exit records the exits it declined or could not confirm
#: as clean. Separate from `auto-exit.log`, whose count answers "has
#: ccm been closing my sessions?" and must not absorb non-exits.
AUTO_EXIT_DECLINED_LOG_INTERVAL = int(
    os.environ.get("CCM_AUTO_EXIT_DECLINED_LOG_INTERVAL", "600")
)

#: Outcomes recorded in the declined log.
DECLINED_AGENTS_VIEW = "agents_view"            # pane shows the agent view; nothing typed
DECLINED_CAPTURE_UNREADABLE = "capture_unreadable"  # pane could not be read; nothing typed
DECLINED_AGENTS_VIEW_AFTER = "agents_view_after_exit"  # `/exit` was typed; the pane shows the agent view after


def auto_exit_declined_log_path() -> str:
    return os.environ.get(
        "CCM_AUTO_EXIT_DECLINED_LOG",
        os.path.join(ccm_core.CCM_DATA_DIR, "state", "auto-exit-declined.log"),
    )


def _log_auto_exit_declined(project_name, session_id, outcome, now) -> None:
    """Record an auto-exit that did not happen, or did not end in a
    shell — rate-limited per project and outcome so a window that
    stays in the same state is recorded once per interval, not once
    per poll. Best-effort like the exit log; never raises. Records
    carry the outcome and identifiers only, never pane content."""
    try:
        path = auto_exit_declined_log_path()
        marker_dir = path + ".markers"
        os.makedirs(marker_dir, exist_ok=True)
        marker = os.path.join(
            marker_dir, ccm_core.md5_hash(f"{project_name}\n{outcome}"))
        try:
            if now - os.path.getmtime(marker) < AUTO_EXIT_DECLINED_LOG_INTERVAL:
                return
        except OSError:
            pass
        try:
            if os.path.getsize(path) >= AUTO_EXIT_LOG_MAX_BYTES:
                os.replace(path, path + ".1")
        except OSError:
            pass
        record = {
            "ts": int(now),
            "project": project_name,
            "session": session_id or "",
            "outcome": outcome,
        }
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        with open(marker, "w", encoding="utf-8") as f:
            f.write(str(int(now)))
    except Exception:
        pass


def auto_exit_declined_log_count() -> int:
    """Records in the active declined log. Returns 0 when absent."""
    try:
        with open(auto_exit_declined_log_path(), encoding="utf-8") as f:
            return sum(1 for line in f if line.strip())
    except OSError:
        return 0


def _pane_tail(pane) -> str:
    """The last lines of the pane, or "" when they cannot be read."""
    tail = ccm_core.tmux_cmd("capture-pane", "-t", pane, "-p", "-S", "-10")
    return tail if isinstance(tail, str) else ""


def auto_exit_log_count() -> int:
    """Records in the active log (rotated `.1` not counted). `ccm
    doctor` shows this so "has ccm been closing my sessions?" is one
    command away. Returns 0 when the log is absent or unreadable."""
    try:
        with open(auto_exit_log_path(), encoding="utf-8") as f:
            return sum(1 for line in f if line.strip())
    except OSError:
        return 0


def _unknown(fmt):
    """A tmux condition: `fmt` expands to nothing or 0."""
    return f"#{{||:#{{==:{fmt},}},#{{==:{fmt},0}}}}"


# The window is still IDLE, and its completion, its activity and its own
# clock are all unknown: what the caller read before asking.
_START_IDLE_CLOCK = (
    "#{&&:#{==:#{@ccm_prev_state},IDLE},"
    f"#{{&&:{_unknown('#{@ccm_completed_at}')},"
    f"#{{&&:{_unknown('#{window_activity}')},{_unknown('#{@ccm_idle_since}')}}}}}}}")


def _idle_times(completed_at_str, win_activity_str, idle_since_str):
    """(the later of the completion and the window's activity, the
    idle clock of its own), each 0 when unknown: what a window's idle
    time is counted from, the first when it is known."""
    times = []
    for value in (completed_at_str, win_activity_str, idle_since_str):
        try:
            times.append(int(value or 0))
        except ValueError:
            times.append(0)
    return max(times[0], times[1]), times[2]


# What the window stores now, for the last check before an exit.
_EXIT_RECHECK_FORMAT = (
    "#{@ccm_prev_state}\t#{@ccm_completed_at}\t#{window_activity}"
    "\t#{@ccm_idle_since}\t#{@ccm_bg_active}")


def _idle_confirmed(window_id, proj_dir, pane_id, pane_pid, ps_lines,
                    idle_timeout, now):
    """Whether pane `pane_id` of window `window_id` can be exited now:
    still that window's pane, with the window and the pane, each
    detected on its own, IDLE with no background work, and still past
    the timeout. The
    listing `auto_exit_idle` starts from holds what the last pass
    stored, and that pass detects one window per directory: for another
    window of the directory, a request waiting in an approval tool, or
    work begun since, can be missing from the stored state. The
    detection updates nothing the window stores, so a window held back
    here is detected again on the next pass, and what held it is seen
    to end."""
    if not proj_dir:
        return False
    try:
        # The pane chosen from the pass's listing, in a listing taken
        # now: moved to another window or ignored since, it is not this
        # window's to exit.
        panes = ccm_core._build_panes_cache()
        chosen = [row for row in panes
                  if row[0] == window_id and row[2] == pane_id
                  and str(row[1]) == str(pane_pid)
                  and not ccm_core._pane_is_ignored(row)]
        if not chosen:
            return False
        # A failed read is not "no approval tool".
        approval_dir = ccm_signals.approval_dir_checked()
        if approval_dir is None:
            return False
        own_pgid = str(os.getpgrp())
        ctx = ccm_detection.build_detection_context(
            window_id, proj_dir, "IDLE", panes, ps_lines, own_pgid,
            write_session_cache=False, approval_dir=approval_dir)
        state, rule, _ = ccm_detection.resolve_state_from_context(ctx, proj_dir)
        # A rule that holds the stored state has not found the window
        # idle (a Claude still starting); the next pass looks again.
        if (state != "IDLE" or ccm_detection._rule_holds(rule, state, ctx)
                or ccm_detection.shows_bg(state, ctx)):
            return False
        # The window's state is the most urgent of its panes', and
        # leaves a short pane out: the pane that takes the keys is
        # read on its own. A dialog on it, or a shell in front of its
        # Claude, is not an idle Claude to exit; neither is a screen
        # that could not be read, which shows no dialog either way.
        rows = ccm_pane_state.capture_pane_rows(pane_id)
        if not rows or ccm_pane_state.detect_pane_state(
                chosen[0][1], pane_id, ps_lines, own_pgid,
                current_command=chosen[0][3], rows=rows) != "IDLE":
            return False
        # A turn that ended, or output that arrived, since the listing
        # starts the wait again.
        stored = ccm_core.tmux_cmd(
            "display-message", "-t", window_id, "-p", _EXIT_RECHECK_FORMAT,
            strip=False).split("\t")
        if (len(stored) != 5 or stored[0] != "IDLE"
                or ccm_core.bg_flag_set(stored[4])):
            return False
        known, own = _idle_times(stored[1], stored[2], stored[3])
        idle_since = known or own
        return bool(idle_since) and now - idle_since >= idle_timeout
    except Exception:
        ccm_core.log_caught_exception("auto_exit_idle._idle_confirmed")
        return False


def auto_exit_idle(projects):
    """Send `/exit` to ccm windows that have been IDLE longer than the
    configured timeout (`@ccm-idle-timeout` minutes; default
    `IDLE_EXIT_TIMEOUT` seconds). The currently focused window is
    always skipped — exiting the user's active pane would be
    surprising and destructive.

    Idle age is the maximum of `@ccm_completed_at` (set when the
    window most recently transitioned to IDLE) and `window_activity`
    (tmux's own touch on send-keys / resize / focus). The wider
    signal protects against false reset on a window the user
    interacted with but which never re-entered BUSY. When neither is
    known, the clock starts in `@ccm_idle_since`, dropped again once
    either is."""
    idle_timeout_str = ccm_core.tmux_cmd(
        "show-option", "-gqv", "@ccm-idle-timeout"
    )
    if idle_timeout_str:
        try:
            idle_timeout = int(idle_timeout_str) * 60
        except ValueError:
            idle_timeout = ccm_core.IDLE_EXIT_TIMEOUT
    else:
        idle_timeout = ccm_core.IDLE_EXIT_TIMEOUT

    if idle_timeout <= 0:
        return

    now = int(time.time())

    # The focused window is never auto-exited (logging the user out
    # from under their cursor would be hostile). That protection hinges
    # on identifying the focused window — if the query came back empty
    # (display-message failed / ran without a client context), it would
    # match no real window, silently removing the protection and letting
    # the focused Claude be exited. Bail this cycle instead; the next
    # poll retries. Compared by id, so the window stays protected under
    # every session it is linked into.
    current_window = ccm_core.tmux_cmd("display-message", "-p", "#{window_id}")
    if not current_window:
        return

    # Windows and panes are matched, and acted on, by id: a window
    # renumbered between the two listings keeps its own panes, and no
    # write lands on a window that took over its number.
    activity_raw = ccm_core.tmux_cmd(
        "list-windows", "-a", "-F",
        "#{session_name}:#{window_index}\t#{@ccm_project}\t#{@ccm_prev_state}\t#{@ccm_completed_at}\t#{window_activity}\t#{@ccm_session_id}"
        f"\t#{{{ccm_roles.PENDING_OPTION}}}\t#{{@ccm_bg_active}}\t#{{window_id}}"
        "\t#{@ccm_idle_since}\t#{@ccm_dir}"
    )
    if not activity_raw:
        return

    # A window past the timeout whose Claude stays (a guard holds it) is
    # looked at again every poll. What it needs from tmux and ps is read
    # once and shared while windows are only looked at, not once per
    # window: ps alone costs tens of milliseconds. Acting on a window
    # (the exit waits, and other Claudes may end meanwhile) discards
    # them, so no later decision rests on a list taken before it.
    shared = {}
    # Panes acted on in this pass, by pane pid, and windows looked at,
    # by id: a linked window is listed under each of its names, and is
    # one window, from which at most one Claude is exited.
    acted = set()
    looked_at = set()

    def ps_lines_once():
        if "ps" not in shared:
            shared["ps"] = ccm_core.ps_snapshot().strip().split("\n")
        return shared["ps"]

    def panes_of(window_id):
        if "panes" not in shared:
            listing = ccm_core.tmux_cmd(
                "list-panes", "-a",
                "-F", "#{window_id}\t#{pane_id}\t#{pane_pid}"
                "\t#{pane_current_command}\t#{@ccm_ignore}\t#{@ccm_dock}"
            ) or ""
            grouped = {}
            for row in listing.split("\n"):
                if row:
                    owner, _, rest = row.partition("\t")
                    grouped.setdefault(owner, []).append(rest)
            shared["panes"] = grouped
        return "\n".join(shared["panes"].get(window_id, []))

    for line in activity_raw.split("\n"):
        parts = line.split("\t")
        while len(parts) < 11:
            parts.append("")
        (_, project, prev_state, completed_at_str, win_activity_str,
         session_id, restore_pending, bg_active, window_id,
         idle_since_str, proj_dir) = parts[:11]

        if (not project or prev_state != "IDLE" or not window_id
                or window_id in looked_at):
            continue
        looked_at.add(window_id)
        # IDLE (bg): the conversation waits for the user, but work it
        # started goes on (a background agent, a process it spawned).
        # Exiting would end that work.
        if ccm_core.bg_flag_set(bg_active):
            continue
        if window_id == current_window:
            continue

        idle_since, own_clock = _idle_times(
            completed_at_str, win_activity_str, idle_since_str)

        # Neither time is known: start the idle clock in an option of
        # its own. `@ccm_completed_at` says a turn finished, and the
        # dashboard shows it as such.
        if idle_since == 0:
            idle_since = own_clock
            if idle_since == 0:
                # Decided by the server when it writes: the listing
                # above may be stale by now (a hook that ended the
                # session, a turn that completed).
                ccm_core.tmux_cmd(
                    "if-shell", "-F", "-t", window_id, _START_IDLE_CLOCK,
                    f"set-option -wt {window_id} @ccm_idle_since {now}")
                continue
        elif idle_since_str:
            ccm_core.tmux_cmd("set-option", "-wut", window_id, "@ccm_idle_since")

        idle_duration = now - idle_since
        if idle_duration >= idle_timeout:
            if restore_pending == "1":
                continue
            # Target the Claude pane specifically, NOT the window
            # (which routes send-keys to the window's currently
            # active pane). If the user split off a shell pane and
            # left focus on it, send-keys to the window would land
            # the Escape + `/exit` + Enter sequence in the shell:
            # in emacs mode Esc becomes the meta prefix, Esc + `/`
            # is the no-op `complete` widget on an empty prompt, the
            # literal `exit` characters then fill the buffer, and
            # the trailing Enter submits `exit` to the shell —
            # silently killing the user's pane some indeterminate
            # time after they last touched it.
            #
            # The Claude pane is identified by walking each pane's
            # process tree (the same `find_claude_pid` lookup the
            # rest of state detection uses), NOT by string-matching
            # `#{pane_current_command}`. On a standard claude.ai
            # install the binary lives at .../versions/<X.Y.Z>/
            # with `claude` as a symlink; macOS's `proc_pidinfo`
            # then reports `pane_current_command` as the version
            # string (e.g. "2.1.167") instead of "claude". `ps`'s
            # `comm` field is "claude" though (Claude Code sets
            # `p_comm` explicitly), so the process-tree path stays
            # correct across installs while string-matching the
            # foreground command would silently mis-fire.
            panes_raw = panes_of(window_id)
            # The docked dashboard's python is not the project's work.
            panes_raw = "\n".join(
                line for line in (panes_raw or "").split("\n")
                if not ccm_core.is_dock_field(line.split("\t"), 4))
            # `ps_snapshot()` returns the raw stdout string; the
            # process-tree helpers iterate over lines, so split here.
            # Without this `find_claude_pid` walks one character at a
            # time and never matches anything.
            ps_lines = ps_lines_once()

            # Background-work guard: a window that still hosts live
            # work must not have its Claude exited, no matter how
            # long the CONVERSATION has been idle. The cost asymmetry
            # decides this: wrongly exiting interrupts running work
            # and surprises the user, while wrongly keeping costs one idle Claude process.
            # Checked only here — inside the already-rare timeout
            # branch — so the steady-state poll cycle pays nothing.
            if _window_has_background_work(panes_raw, ps_lines):
                continue

            # Multi-Claude windows (Agent Teams split panes) resolve to
            # the FIRST pane hosting a Claude, in pane-index order. Only
            # that one is exited; a teammate in another pane keeps
            # running. This is acceptable: auto-exit's whole reason to
            # exist is reclaiming idle resources, and a window idle long
            # enough to trip the timeout has all its teammates idle too.
            # The shell-foreground gate below means the window is only
            # marked SHELL once the targeted Claude has actually exited.
            role_panes = []
            for line in (panes_raw or "").split("\n"):
                fields = line.split("\t")
                if len(fields) < 2:
                    continue
                role_panes.append(ccm_pane_state.PaneInfo(
                    fields[0], fields[1], False,
                    fields[2] if len(fields) > 2 else "",
                    bool(len(fields) > 3 and fields[3] and fields[3] != "0"), None))
            choice = ccm_roles.selection(window_id, role_panes)
            if choice.state == ccm_roles.SelectionState.BLOCKED:
                continue
            allowed = choice.eligible
            if choice.state == ccm_roles.SelectionState.PRIMARY:
                allowed = allowed & {choice.primary}
            claude_pane = None
            for line in (panes_raw or "").split("\n"):
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                # Never target a CCM_IGNORE'd pane for exit — the whole
                # point of ignore is that ccm keeps its hands off it.
                if len(parts) >= 4 and parts[3] and parts[3] != "0":
                    continue
                if parts[0] not in allowed:
                    continue
                claude_pid = ccm_pane_state.find_claude_pid(
                    parts[1], ps_lines)
                if not claude_pid:
                    continue
                # Never target a pane whose OWN process is Claude —
                # the shape `tmux new-window "claude …"` produces,
                # with no shell underneath. Exiting Claude there ends
                # the pane's only process, so the pane closes and the
                # window's layout changes; a ccm-launched pane keeps
                # its shell and simply reads SHELL afterwards. Auto-exit
                # exists to reclaim an idle process, not to close panes,
                # and the difference is invisible from the state model,
                # so the shape has to be excluded here.
                if str(claude_pid) == str(parts[1]):
                    continue
                claude_pane = parts[0]
                claude_pane_pid = parts[1]
                break
            if not claude_pane:
                # No pane currently hosts a Claude process — the
                # window may be transitioning, Claude was already
                # backgrounded, or the user manually exited.
                # Defensive skip; the next polling cycle re-evaluates.
                continue

            if claude_pane_pid in acted:
                continue
            # The last check before any key, and only for a window
            # every guard above let through.
            if not _idle_confirmed(window_id, proj_dir, claude_pane,
                                   claude_pane_pid, ps_lines, idle_timeout, now):
                continue
            # Asked after the detection above, which takes long enough
            # for a message to be queued meanwhile.
            if ccm_spool.may_have_waiting(project):
                continue
            acted.add(claude_pane_pid)
            from ccm_exit import exit_pane
            try:
                outcome = exit_pane(claude_pane, capture=_pane_tail, sleep=time.sleep)
            finally:
                shared.clear()
            if outcome in (DECLINED_CAPTURE_UNREADABLE, DECLINED_AGENTS_VIEW):
                _log_auto_exit_declined(project, session_id, outcome, now)
                continue
            if outcome == 'exited':
                ccm_core.tmux_cmd("send-keys", "-t", claude_pane, "clear", "Enter")
                ccm_detection._set_win_state(window_id, "SHELL")
                # Force autosave after auto-exit to preserve project in snapshot.
                _force_autosave()
                # Tell the user WHAT happened and THAT nothing is
                # lost. An unannounced exit reads as a crash or a
                # mystery timeout and sends the user hunting for a
                # cause; one
                # notification removes the entire investigation.
                # Fired only here — after the shell-foreground gate
                # confirmed the exit actually landed — so it can
                # never announce an exit that didn't happen.
                ccm_notify.notify(
                    "AUTOEXIT", project,
                    detail=f"{idle_timeout // 60}m",
                )
                # Written after the same gate as the notification, so
                # the log can never claim an exit that did not land.
                _log_auto_exit(project, session_id, idle_timeout, now)
            elif outcome == DECLINED_AGENTS_VIEW_AFTER:
                # The pane shows the agent view after `/exit` — what
                # an attached background session does when told to
                # exit (it detaches; the worker keeps running), though
                # only the screen is observed here, not the cause. Not
                # an exit either way — no SHELL write, no autosave, no
                # success notification, and no further keys into that
                # view. Recorded so the silence has an explanation;
                # the pre-send check above keeps the next poll off it.
                _log_auto_exit_declined(
                    project, session_id, DECLINED_AGENTS_VIEW_AFTER, now)


# ─── Autosave ───

def _force_autosave():
    """Force an immediate autosave. Silent on failure to keep the
    auto-exit cleanup path non-blocking, but logged so a recurrent
    autosave outage (disk full, snapshot dir permission lost) is
    visible via `ccm errors` rather than a black hole."""
    try:
        ccm_snapshot.cmd_snapshot_save("_autosave", quiet=True)
    except Exception:
        ccm_core.log_caught_exception("_force_autosave")


def _autosave_marker():
    """When this tmux server last tried to autosave. One file per socket:
    servers share the directory, and one that may not save must not put
    off the one that does."""
    socket_path = ccm_core.tmux_socket()
    suffix = "-" + ccm_core.socket_tag(socket_path) if socket_path else ""
    return os.path.join(ccm_core.CCM_TMP_DIR, "autosave-time" + suffix)


def periodic_autosave():
    """Save the `_autosave` snapshot if at least 2 minutes have
    passed since the last try. No-op when no ccm projects exist
    (so a stale snapshot from a previous session is preserved)."""
    marker = _autosave_marker()
    now = int(time.time())
    last_save = 0
    try:
        if os.path.exists(marker):
            with open(marker, encoding="utf-8") as f:
                last_save = int(f.read().strip())
    except (OSError, ValueError):
        pass

    if now - last_save < 120:
        return

    check = ccm_core.tmux_cmd("list-windows", "-a", "-F", "#{@ccm_project}")
    has_projects = any(line.strip() for line in check.split("\n") if line.strip())
    if not has_projects:
        return

    try:
        ccm_snapshot.save_outcome("_autosave")
        with open(marker, "w", encoding="utf-8") as f:
            f.write(str(now))
    except Exception:
        # Periodic autosave is best-effort but a recurring failure
        # (e.g. disk full) is exactly the kind of silent issue that
        # `ccm errors` was designed to surface.
        ccm_core.log_caught_exception("periodic_autosave")
