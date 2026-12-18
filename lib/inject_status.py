#!/usr/bin/env python3
"""ccm inject-status — status bar updater (called periodically by tmux)."""

import fcntl
import os
import re
import shlex
import sys
import time
import unicodedata

# Add lib dir to path for ccm_core import
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ccm_constants import (
    CCM_ROOT,
    CCM_SNAPSHOT_DIR,
    CCM_TMP_DIR,
    COMPLETED_AT_TIMEOUT,
    STATE_ICONS,
    STATE_PRIORITY,
)
import ccm_core  # noqa: E402
from ccm_core import (
    build_project_list,
    tmux_batch,
    tmux_cmd,
    tmux_literal,
)
import ccm_dir_info
import ccm_spool
from ccm_notify import notify
from ccm_render import (ambiguous_width_declared, display_width,
                        EXTERNAL_AGENT_MARK, external_agent_badge,
                        external_agent_segments,
                        signal_age_suffix)
from ccm_runtime import (
    auto_exit_idle,
    periodic_autosave,
    update_window_names,
)
from ccm_signals import (
    read_hook_signal,
    read_project_notify_marker,
)

# tmux status bar color map
TMUX_COLORS = {
    "PERMIT": "yellow",
    "BUSY": "#e8967d",
    "IDLE": "#5f87af",
    "SHELL": "#8a8a8a",
    "DOWN": "#8a8a8a",
    "IGNORED": "#8a8a8a",
}


_SHOWN_TEXT = re.compile(r"##|#\[[^\]]*\]")


def shown_text(entry):
    """What a status entry draws: styles removed and `##` read as the
    one `#` tmux shows, scanned left to right as tmux does."""
    return _SHOWN_TEXT.sub(lambda m: "#" if m.group() == "##" else "", entry)


def strip_tmux_formats(s):
    """Strip tmux format codes (#[...] and #{...} including nested braces) for visible width estimation."""
    # First strip #[...] (style codes, no nesting)
    s = re.sub(r'#\[[^\]]*\]', '', s)
    # Then strip #{...} with nested braces (conditionals like #{?#{pane_in_mode},M,})
    result = []
    i = 0
    while i < len(s):
        if s[i:i+2] == '#{':
            # Find matching closing brace, accounting for nesting
            depth = 1
            j = i + 2
            while j < len(s) and depth > 0:
                if s[j] == '{':
                    depth += 1
                elif s[j] == '}':
                    depth -= 1
                j += 1
            i = j  # skip past the closing brace
        else:
            result.append(s[i])
            i += 1
    return ''.join(result)


def acquire_lockfile(wait=0.0):
    """Prevent concurrent inject-status execution using flock. None when
    another instance still holds it after `wait` seconds."""
    lockfile = os.path.join(CCM_TMP_DIR, "inject.lock")
    if not ccm_core.secure_tmp_root(CCM_TMP_DIR):
        sys.exit(0)

    fd = open(lockfile, "w", encoding="utf-8")
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        # The pid note is diagnostic only (lets a human inspect who
        # holds the lock); a write failure (disk full, …) must not
        # leak the fd — without the close the flock would stay held
        # for the process lifetime and every later poll cycle would
        # silently skip its status update.
        fd.write(str(os.getpid()))
        fd.flush()
        return fd  # Keep fd open to hold the lock
    except (IOError, OSError):
        fd.close()
        return None  # Another instance holds the lock (or write failed)


def detect_external_status_change():
    """Detect if status-right was changed externally (by theme plugins)."""
    current_sr = tmux_cmd("show-option", "-gv", "status-right")
    if "inject-status" not in current_sr and "inject_status" not in current_sr:
        orig_len = tmux_cmd("show-option", "-gv", "status-right-length")
        tmux_batch(
            ("set", "-g", "@ccm-orig-status-right", current_sr),
            ("set", "-g", "@ccm-orig-sr-length", orig_len),
        )
        # Clear cache to force re-injection
        cache_file = os.path.join(CCM_TMP_DIR, "status-cache")
        try:
            os.unlink(cache_file)
        except OSError:
            pass


def sanitize_orig_status():
    """Remove any inject-status fragments from saved original status."""
    orig = tmux_cmd("show-option", "-gqv", "@ccm-orig-status-right")
    if orig and ("inject-status" in orig or "inject_status" in orig):
        try:
            cleaned = re.sub(r'#\([^)]*inject.status[^)]*\)', '', orig)
            cleaned = re.sub(r'#\[fg=[^]]*bg=#3a3a3a[^]]*\][^#]*#\[default\]', '', cleaned)
            tmux_cmd("set", "-g", "@ccm-orig-status-right", cleaned)
        except Exception:
            pass


def priority_color(projects):
    """Determine highest priority color from project states."""
    has_permit = has_busy = False
    for p in projects:
        if p.state == "PERMIT":
            has_permit = True
        elif p.state == "BUSY":
            has_busy = True

    if has_permit:
        return TMUX_COLORS["PERMIT"]
    elif has_busy:
        return TMUX_COLORS["BUSY"]
    return TMUX_COLORS["IDLE"]


def priority_icon(projects):
    """Determine highest priority icon with window indices."""
    permit_wins = []
    busy_wins = []
    for p in projects:
        if p.state == "PERMIT":
            permit_wins.append(p.win_idx)
        elif p.state == "BUSY":
            busy_wins.append(p.win_idx)

    if permit_wins:
        return f"{','.join(permit_wins)}: PERMIT ⚠"
    elif busy_wins:
        return f"{','.join(busy_wins)}: BUSY ◉"
    return "≡"


# The project in the window you are looking at is drawn on its own
# background across its whole cell, separator spaces included, so it
# reads at a glance which one that is. A neutral grey that every state
# colour stays legible on; `@ccm-status-current-bg` overrides it.
CURRENT_PILL_BG = "#505050"
# The dim greys the entries use would sink into that background; on it
# they are drawn lighter.
_LIFTED_ON_PILL = {"#666666": "#a8a8a8", "#888888": "#b8b8b8"}


def _as_current_pill(entry, pill_bg):
    """Put an entry on the current-project background. The background is
    named in every style change inside it, so nothing can drop it
    halfway; the block's colours come back in `_join_entries`, after
    the space that follows."""
    def restyle(m):
        style = m.group()[2:-1]
        for dim, lifted in _LIFTED_ON_PILL.items():
            style = style.replace(f"fg={dim}", f"fg={lifted}")
        return f"#[{style},bg={pill_bg}]"
    return f"#[bg={pill_bg}]" + _SHOWN_TEXT.sub(
        lambda m: m.group() if m.group() == "##" else restyle(m), entry)


def _is_current_pill(entry):
    return entry.startswith("#[bg=")


def _join_entries(entries, separators, pill_bg, block_bg, block_fg):
    """Interleave `entries` with `separators` (one more than the entries:
    the lead, those between, and the end). Each separator before an entry
    must end with a space and each after one must start with a space; the
    current entry's background takes in those two spaces, which are the
    cell it owns, and adds no columns."""
    if not entries:
        return "".join(separators)
    seps = list(separators)
    for i, entry in enumerate(entries):
        if _is_current_pill(entry):
            seps[i] = seps[i][:-1] + f"#[bg={pill_bg}] "
            seps[i + 1] = f" #[bg={block_bg},nobold,fg={block_fg}]" + seps[i + 1][1:]
    out = seps[0]
    for entry, sep in zip(entries, seps[1:]):
        out += entry + sep
    return out


def build_detail_entries(projects, with_extras=False, current_window="",
                         pill_bg=CURRENT_PILL_BG):
    """Build status bar entries for mode 1/2.
    current_window: the active window, as `Project.window_ref` names
    it (its id), so a window renumbered since the projects were built
    is still the one highlighted.
    """
    entries = []
    for p in projects:
        color = TMUX_COLORS.get(p.state, TMUX_COLORS["SHELL"])
        icon = STATE_ICONS.get(p.state, "○")
        is_current = (p.window_ref == current_window)
        # The entry is a status format: the name and branch come from
        # outside, so they go in as literal text.
        name = tmux_literal(p.name)
        branch = tmux_literal(p.branch) if p.branch else ""

        # Stale-signal suffix for BUSY / PERMIT (e.g. "(2m)"). Same
        # threshold as the dashboard / `ccm status` affordance — gives
        # the user a visible hint that a stuck-looking state is past
        # the auto-release window without forcing them to open the
        # popup. Stripped of leading space; we add explicit dim
        # markup before it.
        stale = signal_age_suffix(
            p.dir, p.state, session_id=p.cached_session_id or "").strip()
        # Background-activity affordance: state=IDLE but raw=BUSY
        # (leftover dev server etc.). Mutually exclusive with `stale`
        # (which only fires for BUSY/PERMIT) so we can render either
        # cleanly.
        bg = "(bg)" if p.bg_active else ""
        # Stale-age and bg fire on different states (BUSY/PERMIT vs
        # IDLE) so they're mutually exclusive. Both render AFTER
        # the state icon as state-modifiers ("BUSY but stale", "IDLE
        # but with leftover bg processes"); see `_render_post`.
        # Multi-pane marker `[N]` is structural (about the window's
        # pane layout, not the project's state). Render it BEFORE
        # the icon so the visual unit `:icon` stays clean and the
        # marker sits next to the project name where the user
        # parses identity. Brackets dim, number cyan so the count
        # draws the eye. ASCII-only to avoid font/terminal width
        # ambiguity that would offset later columns.
        pane_n = str(p.pane_count) if p.pane_count > 1 else ""
        # External-agent presence badge `▸<name>` (mode 2 only — mode
        # 1 is the minimal no-extras format). Dim; presence only, not
        # a state. The label is the shared one from ccm_render so the
        # badge text matches `ccm status` / the dashboard exactly.
        ext_badge = external_agent_badge(p)
        # A SHELL row with an external agent is marked once, by the
        # `▸name` badge.

        def _render_pane_marker(name_color):
            """`[N]` with brackets dim and N cyan, returning to
            the caller's name colour after."""
            if not pane_n:
                return ""
            return (
                f" #[fg=#666666][#[fg=cyan]{pane_n}#[fg=#666666]]"
                f"#[fg={name_color}]"
            )

        def _render_post():
            """The stale age dim; `(bg)` in BUSY's colour — the
            window is IDLE, but something Claude started is still
            running."""
            if stale:
                return f"#[fg=#666666]{stale}#[fg=#9E9E9E]"
            if bg:
                return f"#[fg={TMUX_COLORS['BUSY']}]{bg}#[fg=#9E9E9E]"
            return ""

        if with_extras:
            # Mode 2: idx:name (branch) [:port][ [N]]:icon[(stale|bg)][ ▸agent]
            if is_current:
                entry = f"#[fg=#ffffff,bold]{p.win_idx}:#[fg=#ffffff,bold]{name}"
            else:
                entry = f"#[fg=#666666]{p.win_idx}:#[fg=#9E9E9E]{name}"
            if branch:
                if is_current:
                    entry += f" #[fg=#888888](#[fg=cyan,bold]{branch}#[fg=#888888])#[fg=#ffffff,bold]"
                else:
                    entry += f" #[fg=#666666](#[fg=cyan]{branch}#[fg=#666666])#[fg=#9E9E9E]"
            if p.ports:
                entry += f"#[fg=#666666][:{p.ports}]#[fg=#9E9E9E]"
            entry += _render_pane_marker(
                "#ffffff,bold" if is_current else "#9E9E9E"
            )
            entry += f":#[fg={color}]{icon}#[fg=#9E9E9E]"
            entry += _render_post()
            # Sidekick badge after Claude's own icon, so the icon and
            # `(bg)` read as Claude's, not the sidekick's: dim while
            # the sidekick only sits there, PERMIT yellow with ⚠ while
            # it waits for a person, BUSY's colour with ◉ while it
            # works — without entering the window's state model.
            if ext_badge:
                entry += f" #[fg=#666666]{EXTERNAL_AGENT_MARK}"
                for text, ext_state in external_agent_segments(p):
                    badge_fg = ("yellow,bold" if ext_state == "PERMIT"
                                else TMUX_COLORS["BUSY"] if ext_state == "BUSY"
                                else "#666666")
                    entry += f"#[fg={badge_fg}]{text}#[nobold]"
                entry += f"#[fg={'#ffffff,bold' if is_current else '#9E9E9E'}]"
            if is_current:
                entry += "#[nobold]"
        else:
            # Mode 1: name[ [N]]:icon[(stale|bg)][▸]
            if is_current:
                entry = f"#[fg=#ffffff,bold]{name}"
                entry += _render_pane_marker("#ffffff,bold")
                entry += f":#[fg={color},bold]{icon}#[nobold]#[fg=#9E9E9E]"
            else:
                entry = name
                entry += _render_pane_marker("#9E9E9E")
                entry += f":#[fg={color}]{icon}#[fg=#9E9E9E]"
            entry += _render_post()
            # A sidekick waiting for a person, once, without its name:
            # mode 1 stays short, and its working or sitting there is
            # left to mode 2.
            if getattr(p, "attention_agents", ()):
                entry += (f"#[fg={TMUX_COLORS['PERMIT']}]"
                          f"{EXTERNAL_AGENT_MARK.strip()}#[fg=#9E9E9E]")

        if is_current:
            entry = _as_current_pill(entry, pill_bg)
        entries.append(entry)
    return entries


def refresh_command():
    """The `#(...)` that has tmux run inject-status again whenever it draws
    the bar. tmux expands formats inside it before the shell runs it, so
    the install path goes in literally."""
    ccm_bin = shlex.quote(os.path.join(CCM_ROOT, "ccm"))
    return f"#({tmux_literal(ccm_bin)} inject-status 2>/dev/null)"


def scan_active_windows(projects, include_all=False):
    """Filter projects for status bar display."""
    if include_all:
        return projects
    return [p for p in projects if p.state in ("BUSY", "PERMIT")]


def hide_shell_enabled():
    """True when the status bar should list only windows that host a
    Claude session (`@ccm-status-line-hide-shell on`).

    Off by default. The bar lists every project because that is what
    makes it a project overview; on a machine with many registered
    projects most of them are SHELL most of the time, and the few that
    need attention get lost among them.

    SHELL is the only state hidden. IDLE looks inactive but is not: the
    session is alive and waiting for you.
    """
    return tmux_cmd(
        "show-option", "-gqv", "@ccm-status-line-hide-shell") in (
            "on", "1", "true", "yes")


def status_line_position():
    """Where mode 1 puts its entries: "right" (default) or "left"."""
    return ("left"
            if tmux_cmd("show-option", "-gqv",
                        "@ccm-status-line-position") == "left"
            else "right")


def reserved_width(spec):
    """Columns to reserve for a tmux status spec, or -1 when it cannot
    be measured.

    Measured, not counted from the source text. A status spec is a
    template, and the parts that vary are exactly the parts that are
    wide: `%T` is two characters that draw as eight, `%F` two that draw
    as ten, and a theme's `#{...}` segments expand to whatever they
    hold right now. Counting the template undercounts the line, and a
    line that measures short overflows when it is drawn.

    `#{T:...}` asks tmux to expand the spec the same way it will at
    render time. Style codes are stripped afterwards because they
    occupy no columns, and the result is measured in terminal columns
    rather than characters so a CJK or double-width glyph counts twice.

    What comes back is the worst case rather than the measurement, for
    the reason given on `_worst_case_width`. Both segments the layout
    has to fit around are reserved the same way: an allowance on one
    and not the other is how a budget silently goes short.
    """
    try:
        expanded = tmux_cmd("display-message", "-p", spec)
    except Exception:
        return -1
    if not expanded:
        return 0
    return _worst_case_width(expanded)


def _ambiguous_width_allowance(text):
    """Extra columns `text` may occupy beyond what it measures.

    East Asian Width "Ambiguous" characters — box drawing, geometric
    shapes, and every Nerd Font glyph in the private use area — draw
    one column or two depending on the terminal and its font, and
    Unicode does not say which. Private use characters cannot say at
    all: the codepoint carries no width, only whatever glyph the font
    puts there.

    Returns the count of such characters, i.e. what the text costs if
    every one of them draws double — and nothing at all once
    `CCM_AMBIGUOUS_WIDTH` has been set, because then the user has told
    ccm what their terminal does and `display_width` already counts it.
    Reserving on top of a declared width charges twice: at `2` the
    glyph is counted two columns and then allowed a third, and at `1`
    the layout goes on hedging against a case the user has ruled out.

    On a terminal that draws these narrow, the hedge is not free. In
    left placement the columns nobody used stay on screen as a band of
    empty space after `status-left`. The reservation is right while the width is unknown and
    wrong the moment it is known.
    """
    if ambiguous_width_declared():
        return 0
    return sum(
        1 for c in text
        if unicodedata.east_asian_width(c) == "A"
    )


# The plain text of mode 1's list structure. The width budget is
# measured from these strings and the list is drawn from them, so the
# accounting cannot drift away from the rendering. The bar is a box
# drawing character, which is ambiguous-width like the state icons,
# so its plain width alone can fall a column short per separator.
ENTRY_LEAD = " "          # before the first entry
ENTRY_SEPARATOR = " │ "   # between entries
LIST_END = " │"           # closes the list, before the preserved content

# Columns left between `status-left` and the entries in left placement.
# With the rest of the budget measured rather than guessed, this is the
# whole of the visible gap on a terminal that draws ambiguous glyphs
# wide. One that draws them narrow leaves the unspent reservations here
# as well, which shows as more space rather than as a clipped entry.
LEFT_PLACEMENT_GAP = 2


def _worst_case_width(text):
    """Columns `text` may occupy: what it measures, plus what its
    ambiguous-width glyphs may take beyond that.

    Deliberately the worst case. tmux positions `status-right` using
    its own width accounting, in which an ambiguous glyph is one
    column; if the terminal draws it as two, the segments grow past
    where tmux placed them and overlap. Left placement puts the
    highest-priority entry exactly at that seam.

    The two errors are not symmetric. Reserving too much moves the
    entries a few columns right, which nobody notices. Reserving too
    little takes characters off the entry the placement exists to
    protect.
    """
    plain = shown_text(text)
    return display_width(plain) + _ambiguous_width_allowance(plain)


def status_left_width():
    """Columns to reserve for `status-left`, or -1 when unmeasurable.

    -1 means "unknown" and the caller falls back to right placement
    rather than guessing.
    """
    return reserved_width("#{T:status-left}")


def original_status_right_width(original):
    """Columns to reserve for the status-right ccm was asked to
    preserve.

    Falls back to counting the template when the option cannot be
    expanded: short by however much the
    variable parts expand, but better than refusing to render.
    """
    measured = reserved_width("#{T:@ccm-orig-status-right}")
    if measured >= 0:
        return measured
    return _worst_case_width(strip_tmux_formats(original))


def apply_shell_filter(projects):
    """Drop SHELL projects when the option is on.

    Applied by the modes that list projects by name (1 and 2). Mode 0
    renders one icon and already narrows to BUSY/PERMIT, so the option
    has nothing to change there.
    """
    if not hide_shell_enabled():
        return projects
    return [p for p in projects if p.state != "SHELL"]


def inject_status(force_fast=False):
    """Main inject-status logic.

    `force_fast=True` skips the full detection pass and renders from
    the cached `@ccm_prev_state` instead. Used by the focus-refresh
    path (window switch): the only thing that changed is which window
    is current, the per-project states are already known, and a full
    detection here would add lag to a switch that should feel
    instant. The next regular poll tick re-detects."""
    # A full pass has used up its turn (the gate in ccm_reconcile_gate.sh),
    # so it waits a little for another to end: two tmux servers in step
    # would otherwise leave one without any pass.
    lock_fd = acquire_lockfile(wait=0 if force_fast else 2)
    if lock_fd is None and not force_fast:
        # The periodic (full-detection) path must not double-run: two
        # detections racing both write @ccm_prev_state and flicker the
        # state. So it skips when another instance holds the lock.
        return
    # force_fast proceeds EVEN IF the lock is held. It is read-only on
    # @ccm_prev_state (cached render, no detection), so it cannot
    # cause state flicker — and it must not skip: a window switch
    # landing while a periodic tick is running would otherwise drop
    # the focus refresh, leaving the highlight stalled until the next
    # tick.
    try:
        # Read once the wait is over, so a setting changed meanwhile counts.
        ccm_core.prefetch_global_options(PASS_OPTIONS)
        _inject_status_impl(force_fast=force_fast)
        if force_fast:
            # The focus-refresh path sets the mode-1/2 status options
            # directly; unlike the periodic path (driven by the
            # status-right `#(...)`, whose re-run inherently redraws),
            # setting status-format here does NOT force a screen
            # redraw on its own — the new highlight would otherwise
            # wait for the next status-interval tick, which is the
            # exact lag this path exists to remove. `refresh-client
            # -S` forces the status redraw now (same trick the hook
            # signal writer in hooks/lib.sh uses for instant updates).
            tmux_cmd("refresh-client", "-S")
    finally:
        # lock_fd is None on the force_fast-without-lock path.
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                lock_fd.close()
            except OSError:
                pass


def _apply_permit_pending(projects, pending):
    """Force PERMIT on the one window the hook named, if detection has
    not caught up yet. `pending` is the window id the hook wrote, so a
    window renumbered since then is still the one found. A value in an
    older form (a window target) matches nothing and is dropped."""
    for p in projects:
        if p.window_id and p.window_id == pending:
            if p.state != "PERMIT":
                p.state = "PERMIT"
            return


def _inject_status_impl(force_fast=False):
    # Detect external status-right changes
    detect_external_status_change()
    sanitize_orig_status()

    # If dashboard is running, skip full detection to avoid race conditions.
    # Both inject-status and dashboard write @ccm_prev_state via _set_win_state;
    # running both causes state flickering between different detection results.
    # The popup and the docked dashboard keep separate pid files.
    dashboard_running = False
    for name in ("dashboard.pid", "dashboard-dock.pid"):
        dash_pidfile = os.path.join(CCM_TMP_DIR, name)
        if not os.path.exists(dash_pidfile):
            continue
        try:
            dash_pid = int(open(dash_pidfile, encoding="utf-8").read().strip())
            os.kill(dash_pid, 0)
            dashboard_running = True
        except (ProcessLookupError, ValueError, PermissionError, OSError):
            pass

    # Get mode
    mode = tmux_cmd("show-option", "-gqv", "@ccm-status-line") or "2"

    # Build project list — use fast mode when dashboard handles full
    # detection, or when the caller forced it (focus-refresh on a
    # window switch, which only needs the cached states + the new
    # current-window highlight).
    fast = dashboard_running or force_fast
    projects = build_project_list(fast=fast, record_sidekicks=not fast)

    # Check for instant PERMIT flag set by hook (bypass polling delay)
    permit_pending = tmux_cmd("show-option", "-gqv", "@ccm-permit-pending")
    if permit_pending:
        tmux_cmd("set", "-g", "-u", "@ccm-permit-pending")  # Clear flag
        _apply_permit_pending(projects, permit_pending)

    # Maintenance side effects run ONLY on the periodic (non-fast)
    # path. The fast path bypasses the flock precisely so it can run
    # concurrently with a lock-holding periodic instance (see
    # inject_status()); if it also ran these tasks, both instances
    # could pass the idle check for the same window and double-send
    # the Escape + `/exit` + Enter sequence — the late copy landing
    # in the post-exit shell pane, where the literal `exit` kills the
    # user's shell (the shape documented in
    # ccm_runtime.py's auto_exit_idle). They also cost several tmux
    # subprocesses per call, which contradicts the fast path's job:
    # a cheap cached-state redraw on every hook fire / window switch.
    if not force_fast:
        # Always update window name icons
        update_window_names(projects)

        # Desktop notifications on state transitions
        # Read previous states BEFORE build_project_list overwrites them
        # (build_project_list already ran above, so we use a cache file approach)
        notify_cache = os.path.join(CCM_TMP_DIR, "notify-cache")
        prev_states = {}
        try:
            if os.path.exists(notify_cache):
                with open(notify_cache, encoding="utf-8") as f:
                    for line in f:
                        parts = line.strip().split("\t", 1)
                        if len(parts) == 2:
                            prev_states[parts[0]] = parts[1]
        except OSError:
            pass

        # Per-project instant-notify marker is read inside the loop below
        # via `read_project_notify_marker`. The marker is per-project so
        # one project's recent notification cannot suppress another's,
        # which matters when several concurrent Claude sessions are
        # running.
        now = int(time.time())

        # Write current states and check for transitions.
        # Polling notifications are only a SAFETY NET for the hook-
        # triggered instant notification path: they fire when the
        # project's own hook signal corroborates the state. This
        # prevents late / spurious notifications that would otherwise
        # fire whenever a fallback detection path derives a state
        # transition long after the actual event.
        #
        # COMPLETED: the Stop hook DELETES the signal file, so there is
        # no hook signal to corroborate a BUSY→IDLE transition after the
        # fact. We therefore rely exclusively on the instant path
        # (`_ccm_instant_notify` called from `on-stop.sh` /
        # `on-notification.sh idle_prompt`) to deliver completion
        # notifications. If Stop / idle_prompt never fires (hooks.log
        # bloat, upstream silent-exit, ...), the fallback detection will
        # still transition the project to IDLE, but deliberately WITHOUT
        # a notification — we prefer silence to a late, misleading ping.
        try:
            tmp = notify_cache + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                for p in projects:
                    # By id: a window renumbered since the last pass
                    # is compared with its own previous state.
                    key = p.window_ref
                    f.write(f"{key}\t{p.state}\n")
                    prev = prev_states.get(key, "")
                    # Notify on PERMIT transitions
                    if p.state != prev and p.state == "PERMIT":
                        # Per-project dedup: if the hook already instant-
                        # notified PERMIT for THIS project, skip.
                        marker = read_project_notify_marker(p.dir) if p.dir else None
                        if marker is not None:
                            marker_ts, marker_state = marker
                            if marker_state == p.state and (now - marker_ts) < COMPLETED_AT_TIMEOUT:
                                continue
                        hook = (read_hook_signal(
                            p.dir,
                            session_id=p.cached_session_id or "")
                            if p.dir else None)
                        if not hook:
                            continue
                        hook_ts, hook_st, hook_detail = hook
                        if hook_st != p.state:
                            continue
                        if (now - hook_ts) >= COMPLETED_AT_TIMEOUT:
                            continue
                        detail = hook_detail if p.state == "PERMIT" else ""
                        notify(p.state, p.name, detail)
            os.replace(tmp, notify_cache)
        except OSError:
            pass

        # Periodic autosave
        periodic_autosave()

        # Git branch and listening ports, read back from their cache
        # files by the next project list.
        ccm_dir_info.refresh_in_background(p.dir for p in projects)

        # Spool drain: deliver messages `ccm send` queued while the
        # target was undeliverable. One driver only (this periodic
        # full pass, under the flock). Must run BEFORE
        # auto-exit: a session with a pending message is about to be
        # used, and delivering it flips the session to BUSY, which
        # auto-exit then leaves alone, as it does one whose message
        # could not be delivered.
        try:
            ccm_spool.reconcile_spools(
                projects, registry=ccm_spool.registered_windows)
        except Exception:
            ccm_core.log_caught_exception("spool-reconcile")

        # Auto-exit idle sessions
        auto_exit_idle(projects)

    # Status bar rendering (continues even when dashboard is running,
    # using fast-mode project list to stay in sync without race conditions)
    cache_file = os.path.join(CCM_TMP_DIR, "status-cache")
    prev_status = ""
    try:
        if os.path.exists(cache_file):
            with open(cache_file, encoding="utf-8") as f:
                prev_status = f.read()
    except OSError:
        pass

    original = tmux_cmd("show-option", "-gqv", "@ccm-orig-status-right")
    refresh = refresh_command()

    # The current window, by id, for highlighting the active project in
    # mode 1/2.
    current_window = tmux_cmd("display-message", "-p", "#{window_id}")

    if mode == "1":
        # Mode 1: ccm-style window list in status-right (fit as many as possible)
        _cleanup_extra_lines()
        all_projects = apply_shell_filter(
            scan_active_windows(projects, include_all=True))

        # Hide standard window list
        _touch_mode2_marker()
        tmux_batch(
            ("set", "-g", "window-status-format", ""),
            ("set", "-g", "window-status-current-format", ""),
        )

        pill_bg = _opt_color("@ccm-status-current-bg", CURRENT_PILL_BG)
        entries = build_detail_entries(
            all_projects, current_window=current_window,
            pill_bg=pill_bg)

        # The terminal width bounds the entry budget below and, after
        # the write, the `status-right-length` floor — the latter on
        # every write, entries or not, so it is read before the branch.
        term_width = 120
        try:
            term_width = int(tmux_cmd("display-message", "-p", "#{client_width}") or "120")
        except ValueError:
            pass

        if not entries:
            new_status = f"#[fg=#666666]≡#[default] {original}{refresh}"
        else:
            # Calculate available width for ccm entries
            orig_visible = original_status_right_width(original)
            # What the block spends outside the entries, measured from
            # the very strings it will draw rather than guessed at: the
            # separator that closes the list, and the content being
            # preserved. The refresh suffix is a `#()` whose command
            # prints nothing, so it draws no columns.
            #
            # No extra slack is added: both segments are already
            # reserved for their worst case, and slack on top would
            # push the entries clear of `status-left` on a wide bar.
            avail = term_width - orig_visible - _worst_case_width(LIST_END)

            # Select entries by priority (highest first) until width is exhausted,
            # then reverse so high-priority items appear on the right (visible in right-aligned status-right)
            selected = []
            for entry in entries:
                stripped = shown_text(entry)
                # display_width, not len(): CJK project/branch names
                # occupy two terminal columns per character; len()
                # counts one, overestimating the remaining budget and
                # overflowing the line (project names may legally be
                # CJK — validate_name only strips shell metacharacters).
                # What placing this entry costs beyond the entry
                # itself: a leading space for the first, ` │ ` for
                # every one after it (ENTRY_LEAD, then ENTRY_SEPARATOR),
                # each charged its worst-case width, because the bar is
                # an ambiguous-width glyph like the icons inside the
                # entries.
                #
                # The allowance covers the state icon and any other
                # ambiguous-width glyph in the entry, which may draw
                # double — same asymmetry as `_worst_case_width`.
                lead = ENTRY_SEPARATOR if selected else ENTRY_LEAD
                entry_width = (display_width(stripped)
                               + _worst_case_width(lead)
                               + _ambiguous_width_allowance(stripped))
                if selected and (avail - entry_width) < 0:
                    break
                selected.append(entry)
                avail -= entry_width

            # Placement. `status-right` draws as one right-aligned
            # block, so where the entries land is decided by what
            # follows them inside it.
            #
            # right (default): entries sit against the original
            #   content, so the block ends at the screen edge and the
            #   entries are the part nearest the clock. tmux clips a
            #   too-wide block from the LEFT, so the order is reversed
            #   — the lowest priority is what gets cut.
            #
            # left: padding between the entries and the original
            #   widens the block until it reaches across the bar, which
            #   pushes the entries to the far side. Reading order and
            #   priority then agree, and the empty middle a blanked
            #   window list leaves behind gets used.
            #
            # Left placement is only taken when the padding can be
            # computed and is positive. Guessing it would risk sliding
            # the entries under `status-left`, where tmux clips from the
            # left and the HIGHEST priority is what disappears — the
            # one failure this whole ordering exists to prevent.
            pad = 0
            if status_line_position() == "left":
                left_w = status_left_width()
                if left_w >= 0:
                    # `avail` is what the width budget has left over.
                    # Spending it as padding is what moves the block;
                    # `left_w` stays unspent, and so does the gap that
                    # keeps the entries clear of the left segment.
                    pad = avail - left_w - LEFT_PLACEMENT_GAP

            if pad <= 0:
                # Right placement, or left asked for but it does not
                # fit — reversed so a miscalculation costs the least
                # important entry.
                selected.reverse()

            # Drawn from the same strings the budget was measured
            # from, with the separator's colour wrapped around its bar.
            def _styled(sep):
                return sep.replace("│", "#[fg=#666666]│#[fg=#9E9E9E]")

            separators = ([_styled(ENTRY_LEAD)]
                          + [_styled(ENTRY_SEPARATOR)] * (len(selected) - 1)
                          + [_styled(LIST_END)])
            detail = _join_entries(selected, separators, pill_bg,
                                   "#3a3a3a", "#9E9E9E")

            gap = " " * pad if pad > 0 else ""
            new_status = (
                f"#[fg=#9E9E9E,bg=#3a3a3a]{detail}"
                f"#[default]{gap}{original}{refresh}"
            )

        if new_status != prev_status:
            _write_cache(cache_file, new_status)
            tmux_cmd("set", "-g", "status-right", new_status)
            # The block can be as wide as the bar — left placement
            # pads it out on purpose — and tmux clips whatever
            # exceeds `status-right-length` from the LEFT, which is
            # the highest-priority entry. The floor is therefore the
            # terminal, not a constant.
            _extend_status_right_length(original, factor=2,
                                        minimum=term_width)

    elif mode == "2":
        # Mode 2: dedicated status line(s)
        main_status = f"{original}{refresh}"

        _touch_mode2_marker()
        tmux_batch(
            ("set", "-g", "status-right", main_status),
            ("set", "-g", "window-status-format", ""),
            ("set", "-g", "window-status-current-format", ""),
        )

        all_projects = apply_shell_filter(
            scan_active_windows(projects, include_all=True))

        # Visual palette for the dedicated mode-2 line(s). `BG`
        # (slightly darker than the main bar) keeps the ccm rows
        # visually settled below. `GUTTER_BG` is a single near-
        # black row inserted between the main bar and the entry
        # rows so the boundary reads as two distinct regions
        # rather than a continuation. Each colour can be overridden
        # via tmux options (`@ccm-status-bg`, `@ccm-status-gutter-bg`,
        # `@ccm-status-fg`, `@ccm-status-fg-dim`) so light-theme or
        # accessibility-tuned setups can adjust without forking.
        # Separator `·` with 2-space padding either side.
        BG = _opt_color("@ccm-status-bg", "#262626")
        GUTTER_BG = _opt_color("@ccm-status-gutter-bg", "#1a1a1a")
        FG_DEFAULT = _opt_color("@ccm-status-fg", "#9E9E9E")
        FG_DIM = _opt_color("@ccm-status-fg-dim", "#5a5a5a")
        SEP = f"  #[fg={FG_DIM}]·#[fg={FG_DEFAULT}]  "
        pill_bg = _opt_color("@ccm-status-current-bg", CURRENT_PILL_BG)
        entries = build_detail_entries(
            all_projects, with_extras=True, current_window=current_window,
            pill_bg=pill_bg)
        SEP_VISIBLE_W = 5  # "  ·  "
        GUTTER_FMT = f"#[fill={GUTTER_BG}]#[bg={GUTTER_BG}] "

        if not entries:
            fmt = f"#[fill={BG}]#[fg={FG_DIM},bg={BG}] ≡ ccm: no projects  "
            cmds = [
                ("set", "-g", "status", "3"),
                ("set", "-g", "status-format[1]", GUTTER_FMT),
                ("set", "-g", "status-format[2]", fmt),
            ]
            cmds.extend(_clear_mode2_slots_above(2))
            tmux_batch(*cmds)
        else:
            term_width = 120
            try:
                term_width = int(tmux_cmd("display-message", "-p", "#{client_width}") or "120")
            except ValueError:
                pass

            # Estimate entry width from ALL entries (strip tmux color codes)
            total_visible_width = 0
            for e in entries:
                stripped = shown_text(e)
                # display_width, not len() — see the mode-1 width note:
                # CJK names are two columns per character, and an
                # underestimate here packs too many entries per line,
                # wrapping the mode-2 rows.
                total_visible_width += display_width(stripped) + 1  # +1 for leading space
            total_visible_width += (len(entries) - 1) * SEP_VISIBLE_W if len(entries) > 1 else 0
            entries_per_line = max(1, len(entries) * term_width // max(total_visible_width, 1))
            num_lines = max(1, (len(entries) + entries_per_line - 1) // entries_per_line)
            # Cap num_lines at what tmux can actually DISPLAY. The
            # binding constraint is tmux's `status` option itself:
            # it accepts on/off/2..5, i.e. AT MOST 5 status lines
            # total. With 1 main bar + 1 gutter, entry lines max out
            # at 3. Asking for more makes tmux reject the value
            # ("unknown value: 6"), and because the whole mode-2
            # render is one `;`-chained batch, the status-format
            # writes die with it and the bar freezes at its last
            # good bake. `_MODE2_MAX_SLOTS` still bounds the
            # cleanup range for any slots left over.
            max_entry_lines = min(_MODE2_MAX_SLOTS - 1,
                                  _TMUX_STATUS_MAX_LINES - 2)
            if num_lines > max_entry_lines:
                num_lines = max_entry_lines
                # Pack remaining entries into the last visible line so
                # nothing silently disappears — better to render the
                # last row crowded than to drop projects from view.
                entries_per_line = max(1, (len(entries) + num_lines - 1) // num_lines)

            # Layout: main bar + 1 gutter + N entry lines.
            cmds = [
                ("set", "-g", "status", str(num_lines + 2)),
                ("set", "-g", "status-format[1]", GUTTER_FMT),
            ]

            entry_idx = 0
            for line_idx in range(num_lines):
                line_entries = entries[entry_idx:entry_idx + entries_per_line]
                entry_idx += len(line_entries)
                separators = ([" "] + [SEP] * (len(line_entries) - 1)
                              + ["  "])
                line_str = _join_entries(line_entries, separators, pill_bg,
                                         BG, FG_DEFAULT)
                fmt = f"#[fill={BG}]#[fg={FG_DEFAULT},bg={BG}]{line_str}"
                # +2 because slot 0 is main bar, slot 1 is gutter,
                # slot 2 is first entry line.
                cmds.append(("set", "-g", f"status-format[{line_idx + 2}]", fmt))

            # Clear any leftover slots from a previous render with
            # more lines (e.g. user closed projects or the terminal
            # widened so entries now fit on fewer rows).
            cmds.extend(_clear_mode2_slots_above(num_lines + 1))
            tmux_batch(*cmds)

    else:
        # Mode 0: icon in status-right
        _cleanup_mode02()
        active = scan_active_windows(projects)

        if not active:
            new_status = f"{original}#[range=user|ccm]#[fg=#666666,bg=#3a3a3a] ≡ #[norange]{refresh}"
        else:
            icon_color = priority_color(active)
            icon_char = priority_icon(active)
            new_status = f"{original}#[range=user|ccm]#[fg={icon_color},bg=#3a3a3a,bold] {icon_char} #[norange]{refresh}"

        _extend_status_right_length(original, factor=1, minimum=0, extra=40)

        if new_status != prev_status:
            _write_cache(cache_file, new_status)
            tmux_cmd("set", "-g", "status-right", new_status)


# Upper bound on mode-2 status-format slots ccm will manage.
# tmux supports indexed status-format entries indefinitely, but in
# practice mode-2 needs at most a few rows (gutter + entry lines).
# 16 covers the most extreme realistic case (very narrow terminal +
# many projects) with plenty of headroom; cheap to over-clear since
# unsetting an unset option is a no-op.
_MODE2_MAX_SLOTS = 16

# Hard ceiling on how many status LINES tmux will render. The
# `status` option accepts on / off / 2..5 — passing anything above 5
# fails with "unknown value: N" and, inside a `;`-chained batch,
# takes every subsequent command down with it. Layout math must never ask for more
# than this many total lines (main bar + gutter + entry lines).
_TMUX_STATUS_MAX_LINES = 5


def _clear_mode2_slots_above(highest_used: int):
    """Return tmux `-u` commands that clear every status-format
    slot above `highest_used` (1-indexed), up to `_MODE2_MAX_SLOTS`.
    Used after a mode-2 render to wipe rows left over from a
    previous frame that needed more lines.
    """
    return [
        ("set", "-g", "-u", f"status-format[{n}]")
        for n in range(highest_used + 1, _MODE2_MAX_SLOTS + 1)
    ]


_TMUX_COLOR_NAMES = frozenset({
    "black", "red", "green", "yellow", "blue", "magenta", "cyan", "white",
    "default", "terminal", "brightblack", "brightred", "brightgreen",
    "brightyellow", "brightblue", "brightmagenta", "brightcyan", "brightwhite",
})

_TMUX_COLOR_RE = re.compile(
    r"^(?:"
    r"#[0-9a-fA-F]{3}"        # #RGB
    r"|#[0-9a-fA-F]{6}"       # #RRGGBB
    r"|colour\d{1,3}"         # colourN (palette index, tmux spelling)
    r"|color\d{1,3}"          # colorN (alias accepted by tmux)
    r")$"
)


def _is_valid_color(value: str) -> bool:
    """Return True if `value` is something tmux's `bg=` / `fg=` will
    accept. Accepts hex (`#RGB` / `#RRGGBB`), `colour123` palette
    indices, and the named colours tmux understands. Rejects everything
    else so a typo'd `@ccm-status-bg` does not silently produce a
    blank status bar.
    """
    if not value:
        return False
    if value.lower() in _TMUX_COLOR_NAMES:
        return True
    return bool(_TMUX_COLOR_RE.match(value))


def _opt_color(name: str, default: str) -> str:
    """Return tmux global option `name` if set to a valid colour,
    else `default`. Used for the user-overridable mode-2 colour
    palette. Validates the value against tmux's accepted colour
    syntax — invalid input falls back to the default rather than
    being passed through to a malformed `#[bg=garbage]` directive.
    """
    val = tmux_cmd("show-option", "-gqv", name)
    if val:
        candidate = val.strip()
        if _is_valid_color(candidate):
            return candidate
    return default


def _cleanup_extra_lines():
    cmds = [("set", "-g", "status", "on")]
    cmds.extend(_clear_mode2_slots_above(0))
    tmux_batch(*cmds)


def _cleanup_mode02():
    marker = os.path.join(CCM_TMP_DIR, "mode2-active")
    if os.path.exists(marker):
        try:
            os.unlink(marker)
        except OSError:
            pass
        cmds = [
            ("set", "-g", "-u", "window-status-format"),
            ("set", "-g", "-u", "window-status-current-format"),
            ("set", "-g", "status", "on"),
        ]
        cmds.extend(_clear_mode2_slots_above(0))
        tmux_batch(*cmds)
    orig_len = tmux_cmd("show-option", "-gqv", "@ccm-orig-sr-length")
    if orig_len:
        tmux_cmd("set", "-g", "status-right-length", orig_len)


def _touch_mode2_marker():
    marker = os.path.join(CCM_TMP_DIR, "mode2-active")
    try:
        open(marker, "a", encoding="utf-8").close()
    except OSError:
        pass


def _extend_status_right_length(original, factor=1, minimum=0, extra=0):
    orig_len = tmux_cmd("show-option", "-gqv", "@ccm-orig-sr-length") or "40"
    try:
        orig_len = int(orig_len)
    except ValueError:
        orig_len = 40
    new_len = orig_len * factor + extra
    if new_len < minimum:
        new_len = minimum
    tmux_cmd("set", "-g", "status-right-length", str(new_len))


def _write_cache(cache_file, content):
    try:
        tmp = cache_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, cache_file)
    except OSError:
        pass


# The global options a pass reads, fetched in one tmux process when it
# starts. Any not listed is read on its own when needed; this list
# only saves work. Settings only: a flag
# that hooks write and a pass consumes (@ccm-permit-pending) must be
# read when it is consumed, never from the start of the pass.
PASS_OPTIONS = (
    "status-right", "status-right-length",
    "@ccm-orig-status-right", "@ccm-orig-sr-length", "@ccm-status-line",
    "@ccm-status-line-position", "@ccm-status-line-hide-shell",
    "@ccm-mock-state", "@ccm-idle-timeout",
    "@ccm-ambiguous-width", "@ccm-notify", "@ccm-notify-sound",
    "@ccm-notify-sound-name", "@ccm-status-current-bg", "@ccm-status-bg",
    "@ccm-status-gutter-bg", "@ccm-status-fg", "@ccm-status-fg-dim",
)


if __name__ == "__main__":
    try:
        # `--fast` forces the cached-state render (focus-refresh on
        # window switch); the default path runs full detection.
        import sys as _sys
        inject_status(force_fast="--fast" in _sys.argv[1:])
    except Exception:
        # Never crash — tmux will retry. But log so the next
        # detection-cycle regression is debuggable without users
        # having to enable CCM_DEBUG_TRACE in advance.
        from ccm_core import log_caught_exception
        log_caught_exception("inject_status")
