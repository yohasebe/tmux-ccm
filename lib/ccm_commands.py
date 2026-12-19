"""Subcommand handlers for the ccm CLI.

Every public `cmd_*` function here corresponds to a `ccm <subcommand>`
invocation routed through the argparse dispatch in
`ccm_core.__main__`. Snapshot and `ccm send` handlers live in
`ccm_snapshot` / `ccm_send` because their bodies are large enough
to deserve their own modules; this file owns the lifecycle
commands (`add` / `open` / `register` / `unregister` / `rename` /
`remove` / `attach` / `list` / `capture` / `stop` / `reset_window`)
plus the diagnostic commands (`doctor` / `errors` / `debug trace`).

Cross-module discipline:
  - Immutable constants (`CLAUDE_CMD`, ANSI color strings) are
    pulled in via direct `from ccm_constants import …` /
    `from ccm_core import …`.
  - Mockable helpers (`tmux_cmd`, `get_session`, `find_window`,
    `build_project_list`, `hooks_configured`, …) and constants
    that tests mutate (`CCM_SNAPSHOT_DIR`) are accessed via
    `ccm_core.foo()` so that `unittest.mock.patch("ccm_core.foo")`
    and `monkeypatch.setattr(ccm_core, "foo", ...)` reach the
    callsites here. A direct from-import would freeze the binding
    at import time and bypass the mock.
"""

import json
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime

# `ccm_core` is imported for its (mockable) helpers AND for the runtime
# constants the test suite mutates. See module docstring.
import ccm_core  # late-bound for tmux_cmd / ccm_die / build_project_list / etc.
import ccm_window
import ccm_agentview
import ccm_canaries
import ccm_claude_home
import ccm_claude_md
import ccm_commands
import ccm_presentation
import ccm_detection
import ccm_jsonl
import ccm_pane_state
import ccm_runtime
import ccm_render
import ccm_spool
import ccm_rules
import ccm_signals
import ccm_snapshot
import ccm_roles
from ccm_constants import (CCM_VERSION, CLAUDE_CMD,
                           external_agent_name)
from ccm_core import _C_BOLD, _C_RESET


# ─── Session commands ───


_AUTOSAVE_RETRY_SEC = 0.5


def _autosave_trigger():
    """Save synchronously through the shared snapshot writer.

    Autosave is best-effort — its failure should not crash the
    caller. We do, however, surface the failure as a warning so
    the user is not left silently believing a snapshot exists.
    """
    # The command that asks for the save has often just changed a window
    # (a shell or Claude starting in it), so a capture that saw the
    # windows change is tried again.
    for last in (False, False, True):
        try:
            ccm_snapshot.cmd_snapshot_save("_autosave", quiet=True)
        except ccm_snapshot.store.CaptureChanged as exc:
            if not last:
                time.sleep(_AUTOSAVE_RETRY_SEC)
                continue
            ccm_core.ccm_warn(f"Autosave failed: {exc}")
        except Exception as exc:
            ccm_core.ccm_warn(f"Autosave failed: {exc}")
        return


def cmd_add(directory, name="", start_claude=True, _loading=False,
            create_dir=False):
    """Add a new ccm project window.

    When `create_dir=True` and the directory does not exist, ccm
    will `mkdir` it provided the immediate parent already exists
    — one-level creation only, never recursive `mkdir -p`. The
    rationale: a typo in the path is a much more common failure
    mode than "I really want the full parent tree", so refusing
    when the parent is missing forces the caller to spell the
    intent explicitly. Default False keeps every existing caller
    (notably `cmd_snapshot_load`) on the original strict
    behavior — a stale snapshot whose dir was deleted should
    skip with a warning, not silently re-create an empty
    directory the user no longer expects to be there.
    """
    if not directory:
        ccm_core.ccm_die("Directory is required")

    directory = os.path.expanduser(directory)
    if os.path.exists(directory):
        try:
            directory = os.path.realpath(directory)
        except OSError:
            pass
    else:
        # Don't realpath a non-existent path — that would silently
        # resolve through any symlinks in the parent chain BEFORE
        # we've validated the leaf. Normalize to absolute so the
        # mkdir target / error messages are stable.
        directory = os.path.abspath(directory)

    if not os.path.isdir(directory):
        if not create_dir:
            ccm_core.ccm_die(f"Directory does not exist: {directory}")
        # Refuse if a non-directory already sits at the path; the
        # mkdir would error out anyway, but a tailored message
        # makes the cause obvious.
        if os.path.exists(directory):
            ccm_core.ccm_die(
                f"Path exists but is not a directory: {directory}"
            )
        parent = os.path.dirname(directory) or "/"
        if not os.path.isdir(parent):
            ccm_core.ccm_die(
                f"Cannot create directory: parent does not exist: {parent}"
            )
        try:
            os.mkdir(directory)
        except FileExistsError:
            # Raced with another process; only proceed if what's
            # there is actually a directory now.
            if not os.path.isdir(directory):
                ccm_core.ccm_die(
                    f"Path exists but is not a directory: {directory}"
                )
        except PermissionError:
            ccm_core.ccm_die(
                f"Permission denied creating directory: {directory}"
            )
        except OSError as exc:
            ccm_core.ccm_die(
                f"Failed to create directory: {directory} ({exc})"
            )
        # Now that the leaf exists, resolve symlinks (in case the
        # parent chain included any) so the tagged @ccm_dir is the
        # canonical form — matches the realpath() path taken when
        # the directory existed at entry.
        try:
            directory = os.path.realpath(directory)
        except OSError:
            pass
        ccm_core.ccm_info(f"Created directory: {directory}")

    if not name:
        name = os.path.basename(directory)
    name = ccm_core.validate_name(name)
    if not name:
        ccm_core.ccm_die(
            "Invalid project name (alphanumerics / hyphens / underscores only; "
            "shell metachars and whitespace are stripped; digit-only names "
            "are not allowed — they collide with window-index addressing)"
        )

    session = ccm_core.require_session()

    if ccm_core.project_exists(session, name):
        ccm_core.ccm_die(f"Project window already exists: {name}")

    # Check for duplicate directory
    same = ccm_core.canonical_dir(directory)
    for _idx, _wn, _proj, existing_dir, _wid in ccm_core.list_windows_raw(session):
        if ccm_core.canonical_dir(existing_dir) == same:
            ccm_core.ccm_die(f"Directory already registered as project '{_proj}': {existing_dir}")

    # Create new window. `-c` expands tmux formats. Addressed by id from
    # here on, which keeps naming it if windows are renumbered meanwhile.
    window_id = ccm_core.tmux_cmd("new-window", "-P", "-F", "#{window_id}",
                                  "-t", f"{session}:", "-n", name,
                                  "-c", ccm_core.tmux_literal(directory))
    if not window_id:
        ccm_core.ccm_die("Failed to create tmux window — check `tmux info` for server status")

    win_target = f"{session}:{window_id}"

    # Tag the window with ccm metadata
    orig_name = ccm_core.tmux_cmd("display-message", "-t", win_target, "-p", "#{window_name}") or name
    ccm_core.tmux_batch(
        ("set-option", "-wt", win_target, "@ccm_orig_name", orig_name),
        ("set-option", "-wt", win_target, "@ccm_project", name),
        ("set-option", "-wt", win_target, "@ccm_dir", directory),
        ("set-option", "-wt", win_target, "automatic-rename", "off"),
    )

    if start_claude:
        ccm_core.tmux_cmd("send-keys", "-t", win_target,
                          ccm_window.launch_command(directory, session), "Enter")

    ccm_core.ccm_info(f"Added project: {name} ({directory})")

    if not ccm_core.hooks_configured():
        ccm_core.ccm_warn("Hooks not installed. Run 'ccm setup-hooks' for accurate state detection.")

    if not _loading:
        # Tests patch `ccm_commands._autosave_trigger` — go through the
        # module attribute so the mock is observed.
        ccm_commands._autosave_trigger()


def cmd_open(directory, name=""):
    """Start Claude in the current pane (for split-pane use)."""
    if not directory:
        ccm_core.ccm_die("Directory is required")

    directory = os.path.expanduser(directory)
    try:
        directory = os.path.realpath(directory)
    except OSError:
        pass

    if not os.path.isdir(directory):
        ccm_core.ccm_die(f"Directory does not exist: {directory}")

    if not name:
        name = os.path.basename(directory)

    # Always `--continue`: the command runs after a `cd` in the
    # caller's shell, and a directory-change hook there (chpwd,
    # direnv) can move the CLI's transcript location before the CLI
    # starts, so what ccm sees from here is not what the CLI will
    # see. See `ccm_window.launch_command`.
    ccm_core.tmux_cmd("send-keys",
                      f"cd {shlex.quote(directory)} && {CLAUDE_CMD}",
                      "Enter")


def cmd_register(source_target, new_name=""):
    """Register an existing tmux window as a ccm project."""
    if not source_target:
        ccm_core.ccm_die("Usage: ccm register <window_name|window_index> [name]")

    session = ccm_core.require_session()

    # Find window by index or name, then address it by id: the tags must
    # land on this window even if another one takes its number meanwhile.
    if source_target.isdigit():
        found = ccm_core.tmux_cmd("display-message", "-t", f"{session}:{source_target}",
                                  "-p", "#{window_id}\t#{window_name}")
        win_idx, _, win_name = found.partition("\t")
        if not ccm_core.is_window_id(win_idx) or not win_name:
            ccm_core.ccm_die(f"Window not found at index: {source_target}")
    else:
        raw = ccm_core.tmux_cmd("list-windows", "-t", session, "-F",
                                "#{window_id}\t#{window_name}")
        win_idx = None
        win_name = source_target
        if raw:
            for line in raw.split("\n"):
                parts = line.split("\t")
                if (len(parts) >= 2 and parts[1] == source_target
                        and ccm_core.is_window_id(parts[0])):
                    win_idx = parts[0]
                    break
        if win_idx is None:
            ccm_core.ccm_die(f"Window not found: {source_target}")

    win_target = f"{session}:{win_idx}"

    # Check if already tagged
    existing = ccm_core.tmux_cmd("show-option", "-wt", win_target, "-qv", "@ccm_project")
    if existing:
        ccm_core.ccm_die(f"Already a ccm project: {existing}")

    name = new_name or win_name
    name = ccm_core.validate_name(name)
    if not name:
        ccm_core.ccm_die(
            "Invalid project name (alphanumerics / hyphens / underscores only; "
            "digit-only names are not allowed — they collide with "
            "window-index addressing)"
        )

    if ccm_core.project_exists(session, name):
        ccm_core.ccm_die(f"Project name already in use: {name}")

    # Get directory from pane
    pane_dir = ccm_core.tmux_cmd("display-message", "-t", win_target, "-p", "#{pane_current_path}")

    ccm_core.tmux_batch(
        ("set-option", "-wt", win_target, "@ccm_orig_name", win_name),
        ("set-option", "-wt", win_target, "@ccm_project", name),
        ("set-option", "-wt", win_target, "@ccm_dir", pane_dir or ""),
        ("set-option", "-wt", win_target, "automatic-rename", "off"),
        ("rename-window", "-t", win_target, name),
    )

    ccm_core.ccm_info(f"Registered: {win_name} → {name}")
    ccm_commands._autosave_trigger()


def _project_target(name, window):
    """`session:@id` of project `name`: `window` when the caller already
    holds it (the dashboard, from the row the user picked), else the
    window carrying `name` in the current session."""
    if not name:
        ccm_core.ccm_die("Project name is required")
    if window:
        return window
    session = ccm_core.get_session()
    idx = ccm_core.find_window(session, name)
    if idx is None:
        ccm_core.ccm_die(f"Project window not found: {name}")
    return f"{session}:{idx}"


def _window_session_id(window):
    """The Claude session id cached on `window` itself (`@ccm_session_id`),
    for cleaning that session's records; "" when it cannot be read."""
    return ccm_core.tmux_cmd("show-option", "-wt", window, "-qv", "@ccm_session_id")


def cmd_unregister(name, window=None):
    """Unregister window from ccm (keep window alive). `window`
    (`session:@id`) names the window instead of looking `name` up."""
    win_target = _project_target(name, window)

    # Capture @ccm_dir and the session id BEFORE we clear them — needed
    # for runtime-file cleanup below.
    proj_dir = ccm_core.tmux_cmd("show-option", "-wt", win_target, "-qv", "@ccm_dir")
    session_id = _window_session_id(win_target)

    # Restore original name
    orig_name = ccm_core.tmux_cmd("show-option", "-wt", win_target, "-qv", "@ccm_orig_name")
    if orig_name:
        ccm_core.tmux_cmd("rename-window", "-t", win_target, orig_name)

    # Remove all ccm tags.
    tags = ["automatic-rename", "@ccm_project", "@ccm_dir", "@ccm_orig_name",
            "@ccm_prev_state", "@ccm_completed_at", "@ccm_idle_since",
            "@ccm_state_icon", "@ccm_state_color",
            "@ccm_shell_history", "@ccm_permit_where", "@ccm_session_id",
            ccm_core.SIDEKICK_BADGE_OPTION]
    cmds = [("set-option", "-wt", win_target, "-u", tag) for tag in tags]
    ccm_core.tmux_batch(*cmds)

    ccm_signals.cleanup_project_runtime_files(
        proj_dir, session_id, win_target.rpartition(":")[2])

    ccm_core.ccm_info(f"Unregistered: {name} (window kept)")
    ccm_commands._autosave_trigger()


def cmd_rename(old_name, new_name):
    """Rename a ccm project."""
    if not old_name:
        ccm_core.ccm_die("Usage: ccm rename <current_name> <new_name>")
    if not new_name:
        ccm_core.ccm_die("New name is required")

    new_name = ccm_core.validate_name(new_name)
    if not new_name:
        ccm_core.ccm_die(
            "Invalid project name (alphanumerics / hyphens / underscores only; "
            "digit-only names are not allowed — they collide with "
            "window-index addressing)"
        )

    session = ccm_core.get_session()
    idx = ccm_core.find_window(session, old_name)
    if idx is None:
        ccm_core.ccm_die(f"Project not found: {old_name}")

    if ccm_core.project_exists(session, new_name):
        ccm_core.ccm_die(f"Project name already in use: {new_name}")

    win_target = f"{session}:{idx}"
    ccm_core.tmux_batch(
        ("set-option", "-wt", win_target, "@ccm_project", new_name),
        ("rename-window", "-t", win_target, new_name),
    )

    ccm_core.ccm_info(f"Renamed: {old_name} → {new_name}")
    ccm_commands._autosave_trigger()


def cmd_remove(name, window=None):
    """Remove a ccm project window (kill window). `window`
    (`session:@id`) names the window instead of looking `name` up."""
    win_target = _project_target(name, window)
    # Capture @ccm_dir and the session id BEFORE killing the window —
    # kill-window removes the tmux options along with it.
    proj_dir = ccm_core.tmux_cmd("show-option", "-wt", win_target, "-qv", "@ccm_dir")
    session_id = _window_session_id(win_target)

    if ccm_core.tmux_query("kill-window", "-t", win_target) is None:
        ccm_core.ccm_die(f"{name}: the window could not be closed; it may have moved — run the command again")
    ccm_signals.cleanup_project_runtime_files(
        proj_dir, session_id, win_target.rpartition(":")[2])

    ccm_core.ccm_info(f"Removed project: {name}")
    ccm_commands._autosave_trigger()


def cmd_list():
    """List all ccm-managed project windows."""
    session = ccm_core.get_session()
    if not session:
        print("No active projects.")
        return

    windows = ccm_core.list_windows_raw(session)
    if not windows:
        print("No active projects.")
        return

    print(f"{_C_BOLD}{'PROJECT':<20} {'DIRECTORY'}{_C_RESET}")
    print(f"{'-------':<20} {'---------'}")

    for _idx, _wn, project, proj_dir, _wid in windows:
        print(f"{ccm_render.pad_to_width(project, 20)} {proj_dir}")


def cmd_attach(target):
    """Switch to a ccm project window."""
    if not target:
        ccm_core.ccm_die("Project name or number is required")

    session = ccm_core.require_session()

    idx = None
    if target.isdigit():
        # By window index
        windows = ccm_core.list_windows_raw(session)
        for w_idx, _, _, _, wid in windows:
            if w_idx == target and ccm_core.is_window_id(wid):
                idx = wid
                break
        if idx is None:
            ccm_core.ccm_die(f"No ccm project at window index: {target}")
    else:
        idx = ccm_core.find_window(session, target)
        if idx is None:
            # Try by window name
            raw = ccm_core.tmux_cmd("list-windows", "-t", session, "-F",
                                    "#{window_id}\t#{window_name}")
            if raw:
                for line in raw.split("\n"):
                    parts = line.split("\t")
                    if (len(parts) >= 2 and parts[1] == target
                            and ccm_core.is_window_id(parts[0])):
                        idx = parts[0]
                        break
            if idx is None:
                ccm_core.ccm_die(f"Project not found: {target}")

    # Check if already on this window
    # `idx` is the window's id from here on, so the window stays the
    # one found even if windows are renumbered meanwhile.
    current = ccm_core.tmux_cmd("display-message", "-t", session, "-p", "#{window_id}")
    if current == idx:
        ccm_core.ccm_info("Already in this window")
        return

    win_target = f"{session}:{idx}"
    if ccm_roles.pending(win_target):
        ccm_core.ccm_die("Restore incomplete; retry the same snapshot before attaching")

    # Auto-start Claude unless a pane already hosts it. The check of
    # the window as it is now — every pane, from a fresh process
    # snapshot — lives in `launch_claude`, shared with the dashboard
    # and `ccm send --start`.
    result = ccm_window.auto_start_claude(win_target)
    if result.outcome == ccm_window.UNAVAILABLE:
        ccm_core.ccm_info(
            result.reason or "Claude not auto-started: no pane could be verified as a "
            "shell prompt. Start it by hand in the window."
        )
    if result.outcome == ccm_window.LAUNCHED and result.notice:
        ccm_core.ccm_warn(result.notice)

    ccm_window.reset_window_after_attach(win_target)
    if ccm_core.tmux_query("select-window", "-t", win_target) is None:
        ccm_core.ccm_die(f"{target}: the window has left this session; run the command again")


def _capture_pane_label(pane):
    """Human-readable role for a captured pane's section header.

    `pane_current_command` alone is not enough: a claude pane
    reports the versioned launcher name (e.g. `2_1_220`), which
    reads as noise. Resolve the role instead — claude first (via the
    process-tree walk `enumerate_window_panes` already did), then a
    known external agent CLI, then the raw foreground command."""
    if pane.claude_pid:
        role = "claude"
    elif external_agent_name(pane.current_command):
        role = pane.current_command
    else:
        role = pane.current_command or "?"
    marks = []
    if pane.active:
        marks.append("active")
    if pane.ignored:
        # Ignored panes ARE captured: `CCM_IGNORE` means "ccm does not
        # track or write to this pane", not "hide it from an explicit
        # read the user asked for" — the sidekick is often exactly
        # what the operator wants to inspect. Marked so the output
        # still says which pane ccm keeps its hands off.
        marks.append("ignored")
    suffix = f" ({', '.join(marks)})" if marks else ""
    return f"{pane.pane_id} [{role}]{suffix}"


def _capture_window_text(session, idx):
    """Visible text of a window, pane by pane.

    `capture-pane -t <window>` delivers only the window's ACTIVE
    pane, so a split window would show one pane, and which one would
    depend on focus. Enumerate the panes and capture each, labelled,
    so a split window is fully visible.

    A single-pane window is captured through the window target, with
    no headers. Enumeration failure falls back to the window target
    rather than returning nothing.

    The pane count is probed with a bare `list-panes` before the full
    enumeration so the common single-pane case never pays for a `ps`
    snapshot (`enumerate_window_panes` walks the process tree to
    resolve claude, which is only needed once there are labels to
    print)."""
    import ccm_pane_state

    win_target = f"{session}:{idx}"
    listed = ccm_core.tmux_cmd("list-panes", "-t", win_target, "-F", "#{pane_id}")
    pane_ids = [p for p in (listed or "").split("\n") if p.strip()]
    if len(pane_ids) <= 1:
        return ccm_core.tmux_cmd(
            "capture-pane", "-t", win_target, "-p", "-S", "-50") or ""

    ps_lines = ccm_core.ps_snapshot().strip().split("\n")
    panes = ccm_pane_state.enumerate_window_panes(win_target, ps_lines)
    if not panes:
        return ccm_core.tmux_cmd(
            "capture-pane", "-t", win_target, "-p", "-S", "-50") or ""

    sections = []
    for pane in panes:
        body = ccm_core.tmux_cmd(
            "capture-pane", "-t", pane.pane_id, "-p", "-S", "-50") or ""
        sections.append(f"--- pane {_capture_pane_label(pane)} ---\n{body}")
    return "\n".join(sections)


def cmd_capture(args):
    """Capture visible content of a project window."""
    if any(a in ("-h", "--help") for a in args):
        print("Usage: ccm capture [--copy|-c] <name|window_index>")
        return
    copy_mode = False
    target = ""
    for arg in args:
        if arg in ("--copy", "-c"):
            copy_mode = True
        else:
            target = arg

    if not target:
        ccm_core.ccm_die("Usage: ccm capture [--copy|-c] <name|window_index>")

    session = ccm_core.get_session()

    # Resolve target to window index
    if target.startswith("#"):
        num = target[1:]
    elif target.isdigit():
        num = target
    else:
        num = None

    if num is not None:
        windows = ccm_core.list_windows_raw(session)
        idx = None
        proj_name = None
        for w_idx, _, proj, _, wid in windows:
            if w_idx == num and ccm_core.is_window_id(wid):
                idx = wid
                proj_name = proj
                break
        if idx is None:
            ccm_core.ccm_die(f"No ccm project at window index: {num}")
    else:
        proj_name = target
        idx = ccm_core.find_window(session, target)
        if idx is None:
            ccm_core.ccm_die(f"Project not found: {target}")

    output = _capture_window_text(session, idx)

    if copy_mode:
        if ccm_core.clipboard_copy(output):
            ccm_core.ccm_info(f"Captured {proj_name} → clipboard")
        else:
            ccm_core.ccm_warn("No clipboard tool available (install pbcopy, xclip, or xsel)")
    else:
        print(f"=== ccm capture: {proj_name} ===")
        # A read that came back with nothing must not look like a
        # window that shows nothing. This output is what an agent
        # reads to decide whether a message landed or whether a peer
        # is still working, and a pane hosting a session is never
        # blank — so silence here means the read failed, and saying
        # so is the difference between "nothing happened" and "I
        # could not see".
        if output.strip():
            print(output)
        else:
            print("(nothing captured — the pane may have exited "
                  "or become unreadable)")
        print("=== end ===")


def cmd_exit(args):
    from ccm_exit import cmd_exit as exit_claude
    return exit_claude(args)


def cmd_stop(target):
    """Stop project window(s)."""
    if target == "--all":
        session = ccm_core.get_session()
        if not ccm_core.list_windows_raw(session):
            print("No active projects.")
            return

        # The windows close only while a snapshot holds them: one just
        # written, one that already held the same content, or the
        # checkpoint `ccm prepare-logout` sealed, when it still describes
        # them. A save that failed, or that was not taken, would leave
        # nothing to restore from. The windows closed are the ones the
        # snapshot was checked against, not a later listing, and the
        # snapshot lock keeps out other saves and v2 restores until they
        # are closed.
        ccm_core.init_dirs()
        closing = []

        def close(outcome, saved_windows):
            if outcome == "paused":
                ccm_core.ccm_die(
                    "Restore incomplete, so the windows cannot be saved. Nothing "
                    "was stopped; continue the restore or run `ccm finish-restore` first.")
            if outcome == "elsewhere":
                ccm_core.ccm_die(
                    "_autosave belongs to another tmux server (see `ccm doctor`), so the "
                    "windows cannot be saved. Nothing was stopped; `ccm stop <name>` "
                    "closes one window without saving first.")
            if outcome == "outdated":
                ccm_core.ccm_die(
                    "The protected checkpoint does not hold the windows as they are "
                    "now. Nothing was stopped; run `ccm prepare-logout` again to save them.")
            if outcome not in ("saved", "unchanged", "protected"):
                ccm_core.ccm_die("No project could be saved. Nothing was stopped.")
            closing.append(True)
            if outcome == "saved":
                ccm_core.ccm_info("Auto-saved snapshot: _autosave")
            else:
                ccm_core.ccm_info(f"Snapshot {outcome}: _autosave")
            # By id: closing one window can renumber the ones after it.
            for wid, project in saved_windows:
                if not ccm_core.is_window_id(wid):
                    ccm_core.ccm_warn(f"Not stopped: {project} (its window could not be identified)")
                    continue
                if ccm_core.tmux_query("kill-window", "-t", f"{session}:{wid}") is None:
                    ccm_core.ccm_warn(f"Not stopped: {project} (its window has left the session)")
                    continue
                ccm_core.ccm_info(f"Stopped: {project}")

        try:
            ccm_snapshot.autosave_and(close)
        except (ccm_snapshot.store.SnapshotError, OSError, ValueError) as exc:
            if closing:
                raise
            ccm_core.ccm_die(
                f"Autosave failed: {exc}. Nothing was stopped; "
                "`ccm stop <name>` closes one window without saving first.")
    elif target:
        cmd_remove(target)
    else:
        ccm_core.ccm_die("Usage: ccm stop <name>|--all")


def cmd_reset_window():
    """CLI handler for `ccm reset-window` — runs the post-attach reset
    on the current window. Internal plumbing used by the bash wrapper
    for attach paths that cannot call `reset_window_after_attach`
    directly; not user-facing."""
    # One read: two would let the window be renumbered in between.
    here = ccm_core.tmux_cmd("display-message", "-p", "#{session_name}\t#{window_id}")
    session_name, _, window_id = here.partition("\t")
    if session_name and ccm_core.is_window_id(window_id):
        ccm_window.reset_window_after_attach(f"{session_name}:{window_id}")


# Per-window tmux options that `ccm reset` unsets. Keep this list
# narrow: it must touch only ccm-owned ephemeral state, never
# `@ccm_project` / `@ccm_dir` (the source of truth that identifies
# the window as a ccm project) or anything tmux-built-in.
_RESET_WINDOW_OPTIONS = (
    "@ccm_prev_state",
    "@ccm_session_id",
    "@ccm_completed_at",
    "@ccm_idle_since",
    "@ccm_shell_history",
    "@ccm_bg_active",
    "@ccm_permit_where",
    ccm_core.SIDEKICK_BADGE_OPTION,
)


def cmd_reset(name):
    """`ccm reset <name>` — clear runtime state for a stuck project.

    Removes the project's ephemeral runtime artefacts:
      - hook signal / events / pending sentinel under `$HOOK_DIR/`
      - notify marker, git-branch and port caches under `$TMPDIR`
      - per-window tmux options that cache resolved state
        (`@ccm_prev_state`, `@ccm_session_id`, `@ccm_completed_at`,
        `@ccm_idle_since`, `@ccm_shell_history`, `@ccm_bg_active`)

    Does NOT touch:
      - the conversation JSONL (`~/.claude/projects/<slug>/...`)
      - Claude Code's session info (`~/.claude/sessions/<pid>.json`)
      - the running `claude` process
      - the tmux window itself (`@ccm_project`, `@ccm_dir`)
      - snapshots

    Intended as a recovery hatch for the rare cases where a stuck
    `(Nm)` suffix won't clear. For normal
    "Claude got stuck" situations, `/exit` inside the pane is still
    the right answer."""
    if not name:
        ccm_core.ccm_die("Usage: ccm reset <name>")
    session = ccm_core.get_session()
    win_idx = ccm_core.find_window(session, name)
    if not win_idx:
        ccm_core.ccm_die(f"Project not found: {name}")
    win_target = f"{session}:{win_idx}"

    # Resolve @ccm_dir and the session id BEFORE we wipe options, so we
    # can find the runtime files; each is used when it can be read.
    proj_dir = ccm_core.tmux_cmd(
        "show-option", "-w", "-t", win_target, "-qv", "@ccm_dir",
    )
    ccm_signals.cleanup_project_runtime_files(
        proj_dir, _window_session_id(win_target), win_idx)

    # Unset the cached state options. Use `-u` (unset) rather than
    # writing an empty string so detection treats the project as
    # "fresh" on the next scan.
    for opt in _RESET_WINDOW_OPTIONS:
        ccm_core.tmux_cmd("set-option", "-w", "-t", win_target, "-u", opt)

    ccm_core.ccm_info(f"Reset runtime state for: {name}")


# ─── ignore / unignore ───
# `CCM_IGNORE=1 claude` makes a session invisible to ccm from launch
# (handled by hooks/lib.sh). These commands do the same at runtime for
# an already-running session, and reverse it. Both markers are set:
#   - the `@ccm_ignore` tmux PANE option (detection reads it from the
#     bulk list-panes query and drops the pane from aggregation,
#     session tracking, `ccm send`, and idle auto-exit);
#   - a `$HOOK_DIR/<sessionId>.ignore` file so the session's hooks
#     early-exit (no signals, no events, no desktop notifications).
# Scope: no arg → the caller's pane ($TMUX_PANE); a project name →
# every claude-hosting pane in that project's window (hide the whole
# project).

_IGNORE_PANE_TITLE = "⊘ ccm-ignored"


def _resolve_ignore_targets(name, window=None):
    """Return the list of tmux pane ids to (un)ignore.

    No name → the cwd-verified pane from $TMUX_PANE.
    A project name → all panes of that project's window, or of
    `window` (`session:@id`) when given. Dies with a clear message when
    the target cannot be resolved."""
    if window:
        raw = ccm_core.tmux_cmd("list-panes", "-t", window, "-F", "#{pane_id}")
        panes = [ln.strip() for ln in (raw or "").split("\n") if ln.strip()]
        if not panes:
            ccm_core.ccm_die(f"No panes found for project: {name}")
        return panes
    if not name:
        _, pane = ccm_core.caller_context(resolve_project=False)
        if not pane:
            ccm_core.ccm_die(
                "ccm ignore: no verified pane context (run inside a matching project pane, "
                "or pass a project name)")
        return [pane]
    session = ccm_core.get_session()
    win_idx = ccm_core.find_window(session, name)
    if not win_idx:
        ccm_core.ccm_die(f"Project not found: {name}")
    raw = ccm_core.tmux_cmd(
        "list-panes", "-t", f"{session}:{win_idx}", "-F", "#{pane_id}")
    panes = [ln.strip() for ln in (raw or "").split("\n") if ln.strip()]
    if not panes:
        ccm_core.ccm_die(f"No panes found for project: {name}")
    return panes


def _pane_session_id(pane_id, ps_lines):
    """Resolve the claude session_id hosted in a pane, or None. Used to
    key the hook-suppression marker file on the session, matching how
    the hooks key their own artefacts."""
    import ccm_pane_state
    pane_pid = ccm_core.tmux_cmd(
        "display-message", "-p", "-t", pane_id, "#{pane_pid}")
    if not pane_pid:
        return None
    claude_pid = ccm_pane_state.find_claude_pid(pane_pid.strip(), ps_lines)
    if not claude_pid:
        return None
    info = ccm_jsonl.read_session_info(claude_pid, ps_lines)
    sid = info.get("sessionId") if info else None
    return sid if ccm_core.is_safe_session_id(sid) else None


def _ignore_marker_path(session_id):
    return os.path.join(ccm_core.CCM_HOOK_DIR, f"{session_id}.ignore")


def cmd_ignore(name="", window=None):
    """`ccm ignore [project]` — hide a pane (default: current) or a
    whole project's window from ccm."""
    targets = _resolve_ignore_targets(name, window)
    ps_lines = ccm_core.ps_snapshot().strip().split("\n")
    border_optin = (ccm_core.tmux_cmd(
        "show-option", "-gqv", "@ccm-ignore-pane-border") == "on")
    n_panes = 0
    n_sessions = 0
    for pane in targets:
        ccm_core.tmux_cmd("set-option", "-p", "-t", pane, "@ccm_ignore", "1")
        ccm_core.tmux_cmd("select-pane", "-t", pane, "-T", _IGNORE_PANE_TITLE)
        n_panes += 1
        sid = _pane_session_id(pane, ps_lines)
        if sid:
            try:
                with open(_ignore_marker_path(sid), "w", encoding="utf-8"):
                    pass
                n_sessions += 1
            except OSError:
                pass
    if border_optin:
        ccm_core.tmux_cmd("set-option", "-g", "pane-border-status", "top")
    label = name or "current pane"
    ccm_core.ccm_info(
        f"Ignoring {label} ({n_panes} pane(s), {n_sessions} claude "
        f"session(s) silenced). Undo with `ccm unignore"
        f"{' ' + name if name else ''}`.")


def cmd_unignore(name="", window=None):
    """`ccm unignore [project]` — restore a pane/project to ccm."""
    targets = _resolve_ignore_targets(name, window)
    ps_lines = ccm_core.ps_snapshot().strip().split("\n")
    for pane in targets:
        ccm_roles.unignore(pane)
        ccm_core.tmux_cmd("set-option", "-p", "-t", pane, "-u", "@ccm_ignore")
        ccm_core.tmux_cmd("select-pane", "-t", pane, "-T", "")
        sid = _pane_session_id(pane, ps_lines)
        if sid:
            try:
                os.unlink(_ignore_marker_path(sid))
            except OSError:
                pass
    # The global pane-border stays as the user left it — other ignored
    # panes may still rely on it, and it was an explicit opt-in.
    ccm_core.ccm_info(f"Restored {name or 'current pane'} to ccm.")


def cmd_doctor(verbose=False):
    """`ccm doctor` — single self-check command. Aggregates dependency
    versions, hook installation state, runtime canaries, project
    inventory, and a tail of the silent-exception log. Designed as
    "first thing to run when something feels wrong" and as a
    drop-in artefact for bug reports."""
    OK = f"{ccm_core._C_GREEN}✓{ccm_core._C_RESET}"
    WARN = f"{ccm_core._C_YELLOW}⚠{ccm_core._C_RESET}"
    FAIL = f"{ccm_core._C_RED}✗{ccm_core._C_RESET}"

    issues = 0

    def section(title):
        if verbose:
            print(f"\n{ccm_core._C_BOLD}{title}{ccm_core._C_RESET}")

    def row(mark, label, detail="", *, brief=None):
        nonlocal issues
        if mark != OK:
            issues += 1
        if verbose or mark != OK:
            if not verbose and brief is not None:
                detail = brief
            print(f"  {mark} {label}{('  ' + detail) if detail else ''}")

    def evidence_count(path, label):
        try:
            with open(path, encoding="utf-8") as stream:
                return sum(1 for line in stream if line.strip())
        except FileNotFoundError:
            return 0
        except (OSError, UnicodeError):
            row(WARN, label, f"could not read {path} — check file permissions and encoding",
                brief="could not read records — check `ccm doctor --verbose` for the file")
            return None

    def _probe(args):
        """Run a dependency probe, returning stdout or "" when the
        probe itself fails. doctor is the dependency-check command —
        a missing `which`/`tmux` binary must surface as a "not found"
        row, not crash the whole report with FileNotFoundError."""
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=5)
            return result.stdout.strip() if result.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            return ""

    section("Environment")
    # ccm itself — surfaces the running version up front so bug
    # reports include it without anyone having to remember to run
    # `ccm --version` separately.
    row(OK, "ccm", CCM_VERSION)
    # claude binary
    claude_path = _probe(["which", "claude"])
    if not claude_path:
        row(FAIL, "claude",
            "binary not found — install from https://docs.anthropic.com/en/docs/claude-code")
    else:
        version_out = _probe([claude_path, "--version"])
        row(OK if version_out else WARN, "claude",
            version_out or "version check failed — try `claude --version`")
    # tmux
    tmux_ver = _probe(["tmux", "-V"])
    row(OK if tmux_ver else FAIL, "tmux", tmux_ver or "not found")
    # jq, fzf
    for tool in ("jq", "fzf"):
        path = _probe(["which", tool])
        row(OK if path else WARN, tool, path or "not found (recommended)")
    # Claude Code asks tmux for focus-events at startup and says so in
    # its own banner. ccm is what put the session in tmux, so the
    # setting belongs in the same report as the rest of what the
    # session needs — the banner scrolls away, this does not.
    focus = (ccm_core.tmux_cmd("show-option", "-gqv", "focus-events") or "").strip()
    if focus == "on":
        row(OK, "focus-events", "on")
    else:
        row(WARN, "focus-events",
            f"{focus or 'could not read setting'} — Claude Code asks for it; "
            "add `set -g focus-events on` to ~/.tmux.conf")

    section("Setup")
    # Claude Code's configuration home, from the environment `ccm doctor`
    # runs in. An unusable CLAUDE_CONFIG_DIR is reported; the rows below
    # then read `~/.claude`.
    home_problem = ccm_claude_home.problem()
    if home_problem:
        row(WARN, "Claude Code home", home_problem)
    settings_label = ccm_core.shorten_home(ccm_claude_home.user_settings_file())
    # `hooks_configured` checks complete registrations, not ownership;
    # a ccm at a previous path satisfies it too. So an install
    # with none of the entries in this ccm's hooks directory is not
    # reported as installed. The two warnings below are independent of
    # both answers: each helper says whether it has something to report.
    if "user settings" in ccm_canaries.unreadable_settings():
        # Neither "installed" nor "not installed" can be read out of a
        # file that does not parse, and Claude Code cannot load hooks
        # from it either. `ccm setup-hooks` refuses to write over it.
        row(WARN, "Hooks",
            f"{settings_label} cannot be read as JSON, so Claude "
            "Code is loading no hooks from it; repair it (ccm keeps a "
            "copy at settings.json.bak when it writes)")
    elif not ccm_core.hooks_configured():
        row(WARN, "Hooks not installed",
            "run `ccm setup-hooks` for full state detection")
    elif (own_entries := ccm_core.own_hook_entry_count()) is None:
        row(WARN, "Hooks", "could not inspect hook ownership — check settings.json and retry")
    elif own_entries == 0:
        row(WARN, "Hooks not from this ccm",
            f"ccm's hook script names are in {settings_label}, but none "
            "is in this ccm's hooks directory — run `ccm setup-hooks`")
    else:
        row(OK, "Hooks installed")
    stale_timeout = ccm_core.hook_timeout_warning()
    if stale_timeout:
        row(WARN, "Hook timeout", stale_timeout)
    lookalikes = ccm_core.hook_lookalike_warning()
    if lookalikes:
        row(WARN, "Other hooks", lookalikes,
            brief="Hooks from another installation were left unchanged. "
                  "See `ccm doctor --verbose` before removing them.")
    claude_md = ccm_claude_home.user_claude_md()
    md_label = ccm_core.shorten_home(claude_md)
    md_state = ccm_claude_md.status(claude_md)
    if md_state == "current":
        row(OK, md_label, "ccm section present")
    elif md_state == "outdated":
        row(WARN, md_label,
            "ccm section differs from the bundled text — run "
            "`ccm setup-claude-md` to review the difference")
    elif md_state == "damaged":
        row(WARN, md_label,
            "ccm section markers are not one begin and one end — "
            "fix them by hand")
    elif md_state == "unreadable":
        row(WARN, md_label,
            "could not read — check file permissions and encoding")
    elif os.path.exists(claude_md):
        row(WARN, md_label,
            "ccm section absent — run `ccm setup-claude-md`")
    else:
        row(WARN, md_label, "missing — run `ccm setup-claude-md`")

    section("Runtime canaries")
    hooks_warn = ccm_canaries.hooks_log_warning()
    log_size = ccm_canaries.hooks_log_size()
    if hooks_warn:
        row(WARN, "hooks.log size", hooks_warn)
    elif log_size == -2:
        row(WARN, "hooks.log size", "could not read — check file permissions")
    elif log_size < 0:
        row(OK, "hooks.log size", "(absent)")
    else:
        row(OK, "hooks.log size", f"{log_size / (1024*1024):.1f} MB")
    try:
        projects = ccm_core.build_project_list(fast=False)
    except Exception:
        projects = []
        row(WARN, "Projects", "could not inspect projects — check tmux and retry")
    # Name the scope: a bare "not set" reads as a claim about
    # everywhere, and a session started with an explicit
    # `--permission-mode` is out of reach. The managed tier is named by
    # its FILE, not by the tier: MDM / OS policy and claude.ai-console
    # delivery leave no file to read, so a flag enforced either way is
    # invisible here and `/status` is the thing that knows.
    # A settings file that is there but cannot be read is not a file
    # with the flag unset: a tick over it would be a claim about
    # something this scan never saw.
    dah = ccm_canaries.disable_all_hooks_warning(projects)
    unread = ccm_canaries.unreadable_settings(projects)
    if dah:
        row(WARN, "disableAllHooks", dah)
    if unread:
        row(WARN, "disableAllHooks",
            f"unknown — could not read: {', '.join(unread)}")
    elif not dah:
        row(OK, "disableAllHooks",
            "not set (managed-settings.json, user and per-project settings; MDM / console policies: see /status)")
    # This one is read from the administrator's file alone, because
    # that is the only place Claude Code honours it. Saying otherwise
    # would claim a scope the check does not have — and this flag is
    # the likeliest of the two to arrive by MDM or from the console,
    # the two managed paths that leave nothing on disk.
    mho = ccm_canaries.managed_hooks_only_warning()
    unread_managed = ccm_canaries.unreadable_settings(managed_only=True)
    if mho:
        row(WARN, "allowManagedHooksOnly", mho)
    if unread_managed:
        row(WARN, "allowManagedHooksOnly",
            f"unknown — could not read: {', '.join(unread_managed)}")
    elif not mho:
        row(OK, "allowManagedHooksOnly",
            "not set (managed-settings.json; MDM / console policies: see /status)")

    cluster_msgs = ccm_canaries.shell_cluster_warnings(projects)
    if cluster_msgs:
        for msg in cluster_msgs:
            row(WARN, "cluster-SHELL transitions", msg)
    else:
        row(OK, "cluster-SHELL transitions",
            f"none in last {ccm_canaries.SHELL_CLUSTER_WINDOW // 60} min")

    # Hook-silence canary is opt-in. Report its state
    # so `ccm doctor` explains why it is or isn't watching, then list
    # any live suspects (empty unless opted in).
    if ccm_canaries.hook_silence_enabled():
        silence_msgs = ccm_canaries.hook_silence_warnings(projects)
        if silence_msgs:
            for msg in silence_msgs:
                row(WARN, "hook-silence", msg)
        else:
            row(OK, "hook-silence", "on — no silent sessions")
        # Each past firing is one JSON line in the log.
        fired = evidence_count(ccm_canaries.hook_silence_log_path(), "hook-silence log")
        if fired is None:
            pass
        elif fired:
            row(OK, "hook-silence log",
                f"{fired} firing(s) recorded — inspect "
                f"{ccm_canaries.hook_silence_log_path()}")
        else:
            row(OK, "hook-silence log", "no firings recorded")
    else:
        row(OK, "hook-silence",
            "off (opt in with `tmux set -g @ccm-hook-silence on`)")

    # Background hand-offs: a project whose newest transcript was
    # continued in a background session the daemon still lists.
    # `claude --continue` starts fresh there, which reads as a lost
    # conversation until someone names the cause.
    handoff_msgs = ccm_agentview.continue_blocker_warnings(projects)
    if handoff_msgs:
        for msg in handoff_msgs:
            row(WARN, "bg hand-off", msg)
    else:
        row(OK, "bg hand-off",
            "no blocking hand-off found in SHELL projects' newest transcripts")

    exited = evidence_count(ccm_runtime.auto_exit_log_path(), "auto-exit log")
    if exited is None:
        pass
    elif exited:
        row(OK, "auto-exit log",
            f"{exited} session(s) closed by ccm — inspect "
            f"{ccm_runtime.auto_exit_log_path()}")
    else:
        row(OK, "auto-exit log", "no sessions closed by ccm")
    declined = evidence_count(ccm_runtime.auto_exit_declined_log_path(), "auto-exit declined")
    if declined is None:
        pass
    elif declined:
        row(OK, "auto-exit declined",
            f"{declined} record(s) — a pane showing the agent view or "
            f"unreadable before `/exit`, or showing the agent view after "
            f"it (a detach, most likely); inspect "
            f"{ccm_runtime.auto_exit_declined_log_path()}")
    else:
        row(OK, "auto-exit declined", "no records")

    spool = ccm_spool.spool_summary()
    summary = ccm_presentation.record_summary(spool)
    try:
        elsewhere = ccm_spool.queued_elsewhere()
    except OSError as exc:
        elsewhere = 0
        summary = None
        row(WARN, "spool", f"the queues of this tmux server cannot be found: {exc}")
    unreadable = ccm_spool.unreadable_records()
    for name, directory in unreadable:
        row(WARN, "spool", f"records of {name} cannot be read: {directory}")
    if summary:
        row(WARN, "spool", summary + " — review: `ccm spool list`; dashboard: `u`")
    elif summary is not None and not unreadable:
        row(OK, "spool", "no queued messages")
    if elsewhere:
        row(OK, "spool", f"{elsewhere} message(s) wait in the queues of another tmux server")

    section("Snapshots")
    for warning, detail in ccm_snapshot.snapshot_diagnostics():
        row(WARN if warning else OK, detail)

    section("Codex sidekick notifications")
    import ccm_sidekick_notify
    for warning, detail in ccm_sidekick_notify.doctor_rows(projects):
        row(WARN if warning else OK, detail)

    section(f"Active projects ({len(projects)})")
    if not projects:
        row(WARN, "(none registered)", "run `ccm add <dir>` to start")
    # Map sessionId → Claude Code version from the per-session
    # JSON files Claude writes to ~/.claude/sessions. Surfaces
    # mixed-version setups (one window on an old `claude` binary,
    # another auto-updated mid-day) without an extra subprocess
    # per session.
    version_map = ccm_jsonl.read_session_versions()
    for p in projects:
        state_color = {
            "PERMIT": ccm_core._C_YELLOW,
            "BUSY": ccm_core._C_GREEN,
            "IDLE": ccm_core._C_DIM,
            "SHELL": ccm_core._C_DIM,
            "DOWN": ccm_core._C_RED,
        }.get(p.state, "")
        state_label = f"{state_color}{p.state:<6}{ccm_core._C_RESET}"
        sid = ccm_core.tmux_cmd(
            "show-option", "-w", "-t", p.window_ref,
            "-qv", "@ccm_session_id",
        ) or "(no session)"
        ver = version_map.get(sid, "")
        sid_label = f"{sid} v{ver}" if ver else sid
        row(WARN if p.state == "PERMIT" else OK, f"{p.name:<20}",
            f"{state_label}  {sid_label}",
            brief=f"Waiting for your response — open the project with `ccm attach {p.name}`")

    # Windows where more than one *visible* pane hosts claude. Two
    # readings are equally legitimate — Agent Teams teammates, or a
    # sidekick nobody hid — and they want opposite things, so this
    # states the fact and names both. It must not read as "hide one":
    # for the teammate reading that is advice which costs the reader a
    # PERMIT. For the same reason the dashboard carries no standing
    # hint; the `ccm send` refusal line names it only once the
    # ambiguity actually matters.
    #
    # Computed here rather than carried on `Project`: only doctor wants
    # it, and doctor is on-demand, whereas `build_project_list` runs on
    # the 2-second detection cycle.
    #
    # One bulk `list-panes -a` for every window, not
    # `enumerate_window_panes` per project — that helper forks once per
    # window, which is costly with many projects. Same trade
    # `_resolve_ignored_panes` already makes for the `⊘` count, and the
    # same reason: this is a whole-inventory question, so ask it once.
    multi_claude = []
    scan_failed = False
    try:
        # `"".split("\n")` is `[""]` — truthy. Filter so the guard
        # below means what it says instead of waving empty data through.
        doctor_ps = [ln for ln in ccm_core.ps_snapshot().split("\n") if ln.strip()]
        panes_cache = ccm_core._build_panes_cache()
    except Exception:
        doctor_ps, panes_cache, scan_failed = [], [], True
    for p in projects if (doctor_ps and panes_cache) else ():
        visible = sum(
            1 for pc in panes_cache
            if pc[0] == p.window_id
            and not ccm_core._pane_is_ignored(pc)
            and ccm_pane_state.find_claude_pid(pc[1], doctor_ps)
        )
        if visible >= 2:
            multi_claude.append(f"{p.name} ({visible})")
    if multi_claude:
        row(OK, "multi-claude windows",
            f"{', '.join(multi_claude)} — normal for Agent Teams, where "
            "each teammate's PERMIT has to stay visible. If one is a "
            "sidekick instead, `CCM_IGNORE=1` or the dashboard's `i` "
            "keeps it out of the window's state.")
    elif scan_failed:
        # A silently missing check reads as a passed check. doctor is
        # the command you run when something is already wrong, so say
        # which question went unanswered rather than dropping the row.
        row(WARN, "multi-claude windows",
            "not checked — reading panes or the process list failed")

    section("Silent-exception log")
    log_count = 0
    try:
        if os.path.exists(ccm_core.CCM_ERRORS_LOG):
            with open(ccm_core.CCM_ERRORS_LOG, encoding="utf-8") as f:
                log_count = sum(1 for _ in f)
    except (OSError, UnicodeError):
        log_count = None
    if log_count is None:
        row(WARN, "errors.log", "could not read — check file permissions; run `ccm errors`")
    elif log_count == 0:
        row(OK, "errors.log", "empty")
    else:
        # Past records alone are not a current problem; the burst check
        # below reports errors that are accumulating now.
        row(OK, "errors.log", f"{log_count} record(s) — view with `ccm errors`")
    burst = ccm_canaries.errors_log_burst_warning()
    if burst:
        row(WARN, "errors burst", burst)

    section("Configuration")
    for key in ("CCM_ROOT", "CCM_TMP_DIR", "CCM_DATA_DIR", "CCM_HOOK_DIR"):
        val = getattr(ccm_core, key, None)
        if val and verbose:
            print(f"  {key:<20} {val}")
    if verbose:
        print()
    elif not issues:
        print("No issues found in the checks completed. For details, run ccm doctor --verbose.")


def cmd_errors(args):
    """`ccm errors [--clear]` — show or clear the silent-exception log.

    Reads `$TMPDIR/ccm-$UID/errors.log` (and `errors.log.1` if a
    rotation occurred), prints one human-readable line per record
    plus the traceback. With `--clear`, deletes both files.

    The log itself is written by `ccm_core.log_caught_exception`
    every time an inject_status / dashboard / build_project_list
    silent-catch barrier fires. An empty log means detection has
    been running cleanly.
    """
    if args and args[0] in ("-h", "--help"):
        print("Usage: ccm errors [--clear]")
        return
    if args and args[0] == "--clear":
        cleared = 0
        for path in (ccm_core.CCM_ERRORS_LOG, ccm_core.CCM_ERRORS_LOG_PREV):
            try:
                os.unlink(path)
                cleared += 1
            except FileNotFoundError:
                pass
            except OSError as e:
                ccm_core.ccm_warn(f"Failed to remove {path}: {e}")
        ccm_core.ccm_info(
            f"Errors log cleared ({cleared} file(s) removed)"
        )
        return

    # Read previous epoch first, then current — chronological order.
    paths = [ccm_core.CCM_ERRORS_LOG_PREV, ccm_core.CCM_ERRORS_LOG]
    found_any = False
    for path in paths:
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                lines = f.readlines()
        except OSError as e:
            ccm_core.ccm_warn(f"Failed to read {path}: {e}")
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue  # malformed line; skip
            found_any = True
            ts = rec.get("ts", 0)
            try:
                when = (datetime.fromtimestamp(ts).isoformat(timespec="seconds")
                        if ts else "?")
            except (ValueError, OSError):
                when = "?"
            print(f"{when}  [{rec.get('scope', '?')}]  "
                  f"{rec.get('type', '')}: {rec.get('msg', '')}")
            tb = rec.get("traceback", "")
            for tb_line in tb.splitlines():
                print(f"    {tb_line}")
    if not found_any:
        print("No silent-caught errors logged.")


def _resolve_trace_target(target):
    """Resolve a `debug trace` argument to (win_target, label, dir).

    Two resolution passes, in this order:

    1. **Registered ccm project** — exact `@ccm_project` match, then
       substring against project name or `@ccm_dir` basename. The
       directory comes from `@ccm_dir`.
    2. **Raw tmux target** — any pane (`%42`), window (`@7`), or
       `session:index` tmux itself accepts. The directory comes from
       `#{pane_current_path}`, which is the cwd Claude Code keys its
       JSONL transcript on.

    Pass 2 exists because probe sessions launched for an experiment
    are not ccm projects, so the pass-1 lookup misses them. A glob
    over `$HOOK_DIR/*.events.jsonl` would aggregate every session's
    events and re-introduce the cross-session contamination the
    session_id keying removes; tracing an unregistered pane directly
    keeps the observation scoped to the one session under test.

    Project matching stays first so an existing project name never
    changes meaning. Returns None when neither pass resolves.
    """
    # An empty needle is a substring of every project name, so without
    # this the pass-1 substring loop returns whichever project happens
    # to be listed first and the trace silently follows a window the
    # caller never named.
    if not target or not target.strip():
        return None

    # Windows as `session:@id`: the trace follows the window it found,
    # even if it is renumbered before the next question to tmux.
    raw = ccm_core.tmux_cmd(
        "list-windows", "-a", "-F",
        "#{session_name}:#{window_id}\t#{@ccm_project}\t#{@ccm_dir}",
    )
    if raw:
        rows = []
        for line in raw.split("\n"):
            parts = line.split("\t")
            if (len(parts) >= 3 and parts[1]
                    and ccm_core.is_window_id(parts[0].partition(":")[2])):
                rows.append((parts[0], parts[1], parts[2]))
        # Exact match on name first
        for wt, name, d in rows:
            if name == target:
                return wt, name, d
        # Substring match on name or dir basename
        needle = target.lower()
        for wt, name, d in rows:
            basename = os.path.basename(d) if d else ""
            if needle in name.lower() or needle in basename.lower():
                return wt, name, d

    # Pass 2: hand the string to tmux and see whether it names a live
    # pane / window.
    #
    # A non-empty reply is NOT the existence check: `display-message`
    # exits 0 for an unknown target and substitutes empty fields, so
    # `%9999` comes back as the bare separator ":" (measured). Requiring
    # both halves to be populated is what distinguishes a real target
    # from that empty shell — without it, any typo resolves to a
    # phantom window and the trace prints rows for nothing.
    resolved = ccm_core.tmux_cmd(
        "display-message", "-p", "-t", target,
        "#{session_name}:#{window_id}\t#{pane_current_path}",
    )
    if resolved:
        parts = resolved.split("\t")
        sess, _, window_id = parts[0].partition(":")
        if sess and ccm_core.is_window_id(window_id):
            pane_dir = parts[1] if len(parts) >= 2 else ""
            return parts[0], f"{target} (unregistered)", pane_dir
    return None


# A trace is an endless loop, so one started in the background by a
# script outlives the script. It stops on its own when the window it
# watches has been gone this long (a short grace, so one failed tmux
# call does not end it), and after TRACE_MAX_TIME_DEFAULT seconds
# unless the caller chooses otherwise.
TRACE_TARGET_GONE_GRACE = 5.0
TRACE_MAX_TIME_DEFAULT = 12 * 3600


def _trace_window(target):
    """Return (session:index, window_id, server_pid) for a tmux target,
    or None.

    `display-message` exits 0 for a window that no longer exists and
    fills the fields with nothing (measured), and fails outright once
    the server is gone; both come back as None. The window id is what
    the trace follows, because a session:index can be renumbered or
    reused by a different window. Window ids restart with the server,
    so the server pid comes along to tell a restarted server's window
    from the one being traced.
    """
    reply = ccm_core.tmux_cmd(
        "display-message", "-p", "-t", target,
        "#{session_name}:#{window_index}\t#{window_id}\t#{pid}",
    )
    fields = (reply or "").split("\t")
    if len(fields) != 3:
        return None
    where, window_id, server_pid = fields
    sess, _, index = where.partition(":")
    if not (sess and index and window_id.startswith("@") and server_pid):
        return None
    return where, window_id, server_pid


def _format_duration(seconds):
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def cmd_debug_trace(target_match, interval=0.3,
                    max_time=TRACE_MAX_TIME_DEFAULT):
    """Print one line per scan showing every DetectionContext input,
    the rule that would match, and the resolved state. Read-only — this
    does NOT mutate @ccm_prev_state or any runtime file, so it can be
    run alongside the live ccm dashboard without interfering.

    Useful for answering "why did this project flicker to BUSY for 10
    seconds after attach?" by correlating the rule-firing sequence
    with the user's observed event timeline.

    target_match: a ccm project name / substring, or any tmux target
    (pane `%42`, window `@7`, `session:index`) for sessions that are
    not ccm projects. See `_resolve_trace_target`.

    interval: seconds between scans. Smaller values catch faster
    transients but cost more CPU; 0.3 s is enough to observe the
    sub-second ordering that matters for detection bugs.

    max_time: whole seconds before the trace stops by itself; 0 means
    no limit. It also stops once the traced window has been gone for
    TRACE_TARGET_GONE_GRACE seconds.
    """
    import signal as _signal
    import time as _time

    session = ccm_core.get_session()
    if not session:
        ccm_core.ccm_die("No tmux session detected — run inside tmux")

    resolved = _resolve_trace_target(target_match)
    if resolved is None:
        ccm_core.ccm_die(
            f"No ccm project or tmux target matches: {target_match!r}\n"
            "  Pass a project name, or a tmux pane / window "
            "(e.g. %42, @7, probe:0) to trace a session ccm does not manage."
        )
    win_target, proj_name, proj_dir = resolved
    located = _trace_window(win_target)
    if located is None:
        ccm_core.ccm_die(f"Could not identify the tmux window for {win_target}")
    win_target, window_id, server_pid = located

    # Graceful Ctrl-C.
    stop = {"flag": False}
    def _sigint(_sig, _frame):
        stop["flag"] = True
    _signal.signal(_signal.SIGINT, _sigint)

    sys.stderr.write(
        f"# ccm debug trace: {proj_name} ({win_target}) — {proj_dir}\n"
        f"# interval={interval}s  Ctrl-C to stop; stops by itself when the window closes"
        f"{f' or after {_format_duration(max_time)}' if max_time else ''}\n"
        "# read-only: unresolved idle history advances only when detection commits; "
        "idle_credit shows stored->candidate seconds, gap is the allowed interval\n"
        f"# columns: time  raw  prev  hook(state,age)  pid_age  jsonl(age,stop)  ev(derive)  rule[phase]  →  state[action]"
        "  [int=interrupt age] [queue=operation,age]  cli=status/identity@pane,ms → candidate:reason\n"
    )
    sys.stderr.flush()

    started = _time.monotonic()
    missing_since = None
    while not stop["flag"]:
        t0 = _time.monotonic()
        if max_time and t0 - started >= max_time:
            sys.stderr.write(
                f"# trace stopped: reached the {_format_duration(max_time)} limit\n")
            return
        located = _trace_window(window_id)
        if located is not None and located[2] != server_pid:
            sys.stderr.write(
                f"# trace stopped: the tmux server restarted, so window "
                f"{window_id} is no longer the one traced\n")
            return
        if located is None:
            if missing_since is None:
                missing_since = t0
            if t0 - missing_since >= TRACE_TARGET_GONE_GRACE:
                sys.stderr.write(
                    f"# trace stopped: window {window_id} is gone\n")
                return
            _time.sleep(interval)
            continue
        missing_since = None

        # Fresh ps + pane snapshots each tick. No caching — we want to
        # observe real kernel/tmux state, not anything ccm has
        # memoized.
        ps_lines = ccm_core.ps_snapshot().strip().split("\n")
        # The same pane rows build_project_list uses (ignore marks and
        # all), so detect_window_raw and the session lookup see what
        # production sees. Different rows would silently observe a
        # different detection path, defeating the trace tool.
        panes_cache = ccm_core._build_panes_cache()
        own_pgid = str(os.getpgrp())

        # By id, like the context below: the window may have been
        # renumbered since it was located.
        prev_state = ccm_core.tmux_cmd(
            "show-option", "-wqv", "-t", window_id, "@ccm_prev_state",
        ) or ""
        prev_bg_active = ccm_core.bg_flag_set(ccm_core.tmux_cmd(
            "show-option", "-wqv", "-t", window_id, "@ccm_bg_active",
        ))

        # Invalidate the JSONL activity cache so each tick is a fresh
        # read — without this, trace would show stale ages across
        # successive ticks while the JSONL file actually changes.
        ccm_jsonl._jsonl_activity_cache.clear()

        ctx = ccm_detection.build_detection_context(
            window_id, proj_dir, prev_state,
            panes_cache, ps_lines, own_pgid,
            prev_bg_active=prev_bg_active,
            write_session_cache=False,
        )
        # Use the REAL two-path merge (event-log derive primary,
        # legacy fallback), not evaluate_rules alone, so the trace
        # shows what the live pipeline decides. Still
        # read-only: resolve_state_from_context has no side effects
        # (apply_actions is what writes, and we don't call it).
        events = []
        state, rule, event_log_state = (
            ccm_detection.resolve_state_from_context(
                ctx, proj_dir, events_out=events))

        hook_str = f"{ctx.hook_state or '-'},{ctx.hook_age if ctx.hook_age >= 0 else '-'}"
        pid_age = ctx.claude_pid_age if ctx.claude_pid_age >= 0 else "-"
        jsonl_str = f"{ctx.jsonl_age if ctx.jsonl_age >= 0 else '-'},{ctx.jsonl_last_stop_reason or '-'}"
        action_short = "WRITE" if rule.action == ccm_rules.Action.DEFAULT else "HOLD"
        # The phase is metadata only; show it next to the rule name so
        # "why fired?" questions include the rule's session-lifecycle
        # scope.
        rule_label = f"{rule.name}[{rule.phase or '-'}]"

        idle_label = ""
        if ctx.session_unresolved:
            try:
                stored_credit = json.loads(ctx.prev_unresolved_idle_record)["idle_seconds"]
            except (ValueError, TypeError, KeyError):
                stored_credit = "-"
            idle_label = (f" idle_credit={stored_credit}->{ctx.unresolved_idle_seconds}s"
                          f" gap={ctx.unresolved_idle_max_gap}s")

        # What Claude Code publishes for this session, and what the
        # state would become if it were used. Observed only.
        transcript_label = ""
        if ctx.jsonl_interrupt_age >= 0:
            transcript_label += f"  int={ctx.jsonl_interrupt_age}"
        if ctx.jsonl_queue_op:
            queue_age = ctx.now - ctx.jsonl_queue_ts if ctx.jsonl_queue_ts else "?"
            transcript_label += f"  queue={ctx.jsonl_queue_op},{queue_age}"
        shown = state + ("(bg)" if ccm_detection.bg_flag_after(rule, state, ctx) else "")
        cli = ccm_detection.cli_trace_fields(ctx, state, events)
        cli_label = (f"  cli={ctx.cli_status or '-'}/{ctx.cli_identity}"
                     f"@{ctx.cli_pane or '-'},{ctx.cli_status_ms or '-'}"
                     f" → {cli['cli_candidate']}:{cli['cli_reason']}")

        sys.stdout.write(
            f"{_time.strftime('%H:%M:%S')}  "
            f"raw={ctx.raw:5}  prev={prev_state or '-':5}  "
            f"hook={hook_str:10}  pid_age={str(pid_age):4}  "
            f"jsonl={jsonl_str:20}  "
            f"ev={event_log_state or '-':5}  "
            f"{rule_label:42} → {shown:5} [{action_short}]{idle_label}"
            f"{transcript_label}{cli_label}\n"
        )
        sys.stdout.flush()

        # Sleep the remaining budget so the loop runs at a steady
        # cadence even when a scan takes varying time.
        elapsed = _time.monotonic() - t0
        remaining = interval - elapsed
        if remaining > 0:
            _time.sleep(remaining)


# ─── Sidekick attention hooks (per-CLI adapters) ───

# Registry of sidekick CLIs whose own hook system can run ccm's
# attention adapter. Each entry knows where the CLI's hook config
# lives and how to render the managed block. Only measured
# integrations belong here: Kimi Code's is verified (0.31.1,
# — PermissionRequest/PermissionResult fire, $TMUX_PANE is
# inherited, config loads at session start). Grok Build is verified
# too, through its Notification event. Gemini has a hook system but
# its permission-wait event is unverified. Codex uses a separate
# payload-cwd adapter because its hook environment is shared.
_SIDEKICK_BLOCK_BEGIN = "# ccm:sidekick-attention begin (managed by ccm)"
_SIDEKICK_BLOCK_END = "# ccm:sidekick-attention end"

# Events that open a wait vs. events that end one — the adapter
# script dispatches on the payload's hook_event_name, so every event
# routes to the same command line.
_KIMI_ATTENTION_EVENTS = (
    "PermissionRequest", "PermissionResult", "Interrupt",
    "Stop", "StopFailure", "SessionEnd",
)


def _kimi_config_path():
    return os.environ.get(
        "CCM_KIMI_CONFIG",
        os.path.expanduser("~/.kimi-code/config.toml"))


def _kimi_attention_block():
    """The managed `[[hooks]]` block for Kimi's config.toml.

    Kimi's TOML hook parser is strict — an unknown field inside a
    `[[hooks]]` entry fails the WHOLE config load (measured constraint)
    — so entries carry exactly `event` / `command` / `timeout` and
    nothing else. The script path is single-quoted inside the TOML
    string so a plugin directory containing spaces survives the shell."""
    script = os.path.join(ccm_core.CCM_ROOT, "hooks", "sidekick-attention.sh")
    lines = [_SIDEKICK_BLOCK_BEGIN]
    for event in _KIMI_ATTENTION_EVENTS:
        lines += [
            "[[hooks]]",
            f'event = "{event}"',
            f"command = \"'{script}' kimi\"",
            "timeout = 5",
        ]
    lines.append(_SIDEKICK_BLOCK_END)
    return "\n".join(lines) + "\n"


def _strip_sidekick_block(text):
    """Remove a previously-installed managed block (idempotency)."""
    out, skipping = [], False
    for line in text.split("\n"):
        if line.strip() == _SIDEKICK_BLOCK_BEGIN:
            skipping = True
            continue
        if line.strip() == _SIDEKICK_BLOCK_END:
            skipping = False
            continue
        if not skipping:
            out.append(line)
    # Collapse the blank-line seam the removal leaves behind.
    text = "\n".join(out)
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text


def _grok_hook_path():
    return os.path.join(
        os.environ.get("CCM_GROK_HOME", os.path.expanduser("~/.grok")),
        "hooks", "ccm-sidekick-attention.json")


# Grok Build's permission-wait signal (measured, grok
# 0.2.118): it has no PermissionRequest event — the wait arrives as
# `Notification` with `notificationType: "permission_prompt"`. There
# is no resolution event either, so the next activity event closes
# the wait, exactly as for a Claude sidekick.
_GROK_ATTENTION_EVENTS = (
    "Notification", "PostToolUse", "PostToolUseFailure",
    "PreToolUse", "Stop", "StopFailure", "SessionEnd",
    "PermissionDenied",
)


def _grok_attention_hooks():
    script = os.path.join(ccm_core.CCM_ROOT, "hooks", "sidekick-attention.sh")
    command = f"{shlex.quote(script)} grok"
    return {
        "hooks": {
            event: [{"hooks": [{"type": "command",
                                "command": command,
                                "timeout": 5}]}]
            for event in _GROK_ATTENTION_EVENTS
        }
    }


def _setup_grok_hooks():
    """Grok Build reads `~/.grok/hooks/*.json`, so ccm ships a file of
    its own instead of editing the user's config — nothing of theirs
    to back up, break, or merge with, and removal is an unlink."""
    path = _grok_hook_path()
    if not os.path.isdir(os.path.dirname(os.path.dirname(path))):
        ccm_core.ccm_die(
            f"{os.path.dirname(os.path.dirname(path))} not found — is "
            "Grok Build installed?")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(_grok_attention_hooks(), f, indent=2)
        f.write("\n")
    ccm_core.ccm_info(f"attention hooks installed at {path}")
    print("  Takes effect in NEW Grok sessions. Grok has no permission-"
          "resolution event, so\n  a wait is cleared by the next activity "
          "event (or its TTL after an Esc).")


def cmd_setup_sidekick_hooks(agent):
    """`ccm setup-sidekick-hooks <agent>` — install ccm's attention
    adapter into the sidekick CLI's own hook config, so the sidekick
    self-reports "waiting on a decision" without ccm parsing its
    screen."""
    if agent == "codex":
        import ccm_sidekick_notify
        ccm_sidekick_notify.configure(remove=False)
        return
    if agent == "grok":
        _setup_grok_hooks()
        return
    if agent != "kimi":
        ccm_core.ccm_die(
            f"unsupported sidekick agent: {agent!r}. Supported: codex, kimi, grok.\n"
            "  Antigravity CLI needs none: ccm reads its screen.")
    config = _kimi_config_path()
    if not os.path.isdir(os.path.dirname(config)):
        ccm_core.ccm_die(
            f"{os.path.dirname(config)} not found — is Kimi Code "
            "installed? (Its installer creates the directory.)")
    text = ""
    if os.path.exists(config):
        with open(config, encoding="utf-8") as f:
            text = f.read()
        with open(config + ".ccm-bak", "w", encoding="utf-8") as f:
            f.write(text)
    text = _strip_sidekick_block(text)
    if text and not text.endswith("\n"):
        text += "\n"
    if text.strip():
        text += "\n"
    text += _kimi_attention_block()
    with open(config, "w", encoding="utf-8") as f:
        f.write(text)
    ccm_core.ccm_info(f"attention hooks installed into {config}")
    print("  Takes effect in NEW Kimi sessions only — the config is "
          "loaded at session start,\n  so restart the sidekick pane's "
          "kimi to activate. Backup: config.toml.ccm-bak")


def cmd_remove_sidekick_hooks(agent):
    """`ccm remove-sidekick-hooks <agent>` — uninstall the adapter."""
    if agent == "codex":
        import ccm_sidekick_notify
        ccm_sidekick_notify.configure(remove=True)
        return
    if agent == "grok":
        path = _grok_hook_path()
        if not os.path.exists(path):
            ccm_core.ccm_info("nothing to remove (no ccm hook file found)")
            return
        os.unlink(path)
        ccm_core.ccm_info(f"attention hooks removed: {path}")
        return
    if agent != "kimi":
        ccm_core.ccm_die(
            f"unsupported sidekick agent: {agent!r}. Supported: codex, kimi, grok.")
    config = _kimi_config_path()
    if not os.path.exists(config):
        ccm_core.ccm_info("nothing to remove (no Kimi config found)")
        return
    with open(config, encoding="utf-8") as f:
        text = f.read()
    if _SIDEKICK_BLOCK_BEGIN not in text:
        ccm_core.ccm_info("nothing to remove (no ccm block in config)")
        return
    with open(config + ".ccm-bak", "w", encoding="utf-8") as f:
        f.write(text)
    with open(config, "w", encoding="utf-8") as f:
        f.write(_strip_sidekick_block(text))
    ccm_core.ccm_info(f"attention hooks removed from {config}")
    print("  Takes effect in NEW Kimi sessions (running ones loaded "
          "the old config).")
