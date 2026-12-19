"""`ccm send` — cross-pane prompt delivery to another project's
Claude Code session.

This is the most state-aware of the ccm commands and the only one
that mutates a *different* project's pane via `send-keys`. What each
target state does with a message (sent, queued, refused) is the
table in docs/guide.md, "Sending prompts between projects". Two
rules hold whatever the flags: a PERMIT target is never typed into,
since a key could answer its dialog (`classify_permit_modal` only
shapes the refusal's guidance), and `--start` polls until the
launched Claude reaches IDLE rather than waiting a fixed time, since
a resume can open a picker or compact first.

The gating snapshot can go stale while the interactive confirmation
prompt blocks, so the delivery pane's raw state is re-checked via
`detect_pane_state` immediately before typing (`_recheck_delivery_state`)
— a target that transitioned to PERMIT / SHELL / BUSY in the meantime
aborts the send instead of receiving the body.

Multi-line messages (`\\n` in body) are converted to `M-Enter`
between lines + the submit `Enter` (unless `--no-enter`), matching Claude Code's "newline
without submit" key convention so a multi-line prompt arrives as
one turn rather than several.

Delivery-pane resolution: the project state is a WINDOW-level
aggregation across panes (PERMIT > BUSY > IDLE > SHELL), but
`send-keys -t <session>:<idx>` delivers to the window's ACTIVE
pane — which in a split window may be a plain shell sitting next
to the Claude pane. A two-pane window (Claude idle in pane A, active
zsh in pane B) aggregates to IDLE, and keys sent to the window would
go to zsh. `_resolve_delivery_pane` locates the pane that actually
hosts the claude process and targets keystrokes (and captures) at
that pane id instead of the window.

The companion `ccm sidekick-send` (bottom of this file) delivers to a
NON-Claude sidekick pane of the caller's own window instead. There is
no state to gate on (ccm deliberately tracks no state for an external
agent), so its safety story is identity: it finds the sidekick pane
from tmux metadata, refuses every ambiguity, and confirms delivery by
capture. Both commands share the typing helpers (`_type_body`,
`_send_keys`) so the literal-send details exist exactly once.
"""

import os
import re
import sys
import time

import ccm_agentview
import ccm_window
import ccm_roles
import ccm_core  # late-bound for tmux_cmd / build_project_list / die / etc.
import ccm_signals
import ccm_spool  # store-and-forward queue for undeliverable sends
from ccm_composer import (
    composer_draft_fragment, composer_visible, composer_has_message_prefix,
    prompt_held_notice,
)
from ccm_constants import external_agent_name
from ccm_pane_state import (
    capture_composer_snapshot, capture_pane_rows, detect_pane_state,
    enumerate_window_panes, read_work_clock, screen_rows, shows_dialog,
)


# ─── Opt-in send trace ───
# `CCM_SEND_TRACE=1 ccm send ...` appends a per-keystroke log to
# `$CCM_TMP_DIR/send-trace.log`. Used to diff sender vs receiver
# when an operator reports "ccm send dropped content" — the trace
# captures exactly what tmux send-keys saw, so we can rule the ccm
# layer in or out without round-tripping diagnostic round-trips.
#
# Zero overhead when the env var is unset: a single dict lookup
# per call on the message-delivery loop. The trace file is best-
# effort (silent OSError) so a non-writable log directory cannot
# block a send.
def _trace_enabled():
    return os.environ.get("CCM_SEND_TRACE", "").lower() in ("1", "true", "yes", "on")


def _trace_record(win_target, label, keys):
    """Append one send-keys event. Format is tab-separated:
        <unix-ts>\t<win_target>\t<label>\t<key1> <key2> ...
    Keys are repr'd so embedded whitespace / control chars survive
    a later `cut`/`awk` pass."""
    try:
        path = os.path.join(ccm_core.CCM_TMP_DIR, "send-trace.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        keys_repr = " ".join(repr(k) for k in keys)
        with open(path, "a") as f:
            f.write(f"{time.time():.3f}\t{win_target}\t{label}\t{keys_repr}\n")
    except OSError:
        pass  # diagnostic logging must never block the send


def _send_keys(win_target, *keys, label="", checked=False):
    """tmux send-keys wrapper with optional CCM_SEND_TRACE logging.
    When trace is disabled (the default), this is equivalent to a
    direct `ccm_core.tmux_cmd("send-keys", ...)` call with one extra
    dict lookup. When enabled, the call is recorded first, then
    delegated to tmux normally."""
    if _trace_enabled():
        _trace_record(win_target, label, keys)
    if checked:
        if ccm_core.tmux_query("send-keys", "-t", win_target, *keys) is None:
            raise OSError("tmux did not confirm send-keys")
    else:
        ccm_core.tmux_cmd("send-keys", "-t", win_target, *keys)


# Maximum seconds to wait for a `--start`-launched target to
# reach IDLE before refusing. Tuned for two real scenarios:
#
#   - Normal resume (no auto-action): 1-5 s typical to IDLE.
#   - Resume into auto-`/compact` (long session): 10-60+ s in
#     BUSY. No reasonable wait gets the message delivered, so we
#     refuse early and let the operator verify by hand.
#
# 10 s comfortably covers the first case while refusing the
# second within a useful response time. Override with
# CCM_START_WAIT_SEC if your environment routinely needs more.
START_WAIT_SEC = int(os.environ.get("CCM_START_WAIT_SEC", "10"))

# How often the wait loop reports progress. The loop polls more
# frequently (so IDLE is caught quickly) but only prints when the
# tick interval has elapsed, so the operator gets a sign-of-life
# every second without log spam.
_WAIT_PROGRESS_TICK_SEC = 1.0


def _start_composer_ready(pane_target):
    plain, attributed = capture_composer_snapshot(pane_target)
    return (composer_visible(plain)
            and composer_draft_fragment(plain, attributed) is None
            and not ccm_core.is_agents_tui(plain))


def _wait_for_target_idle(project_name, timeout_sec=None,
                          progress=False, pane_target=None, window_id=None):
    """Poll the named project until its detected state is IDLE,
    or return the last observed non-IDLE state at timeout.

    Used by the `--start` path so the message-send only proceeds
    once IDLE and an empty, visible composer in the pinned pane have
    persisted for one second. A state label alone is not readiness.
    Polls every 0.5 s up to `timeout_sec`
    (default `START_WAIT_SEC`).

    Returns either the string `"IDLE"` (success), or the last
    non-IDLE state seen (one of `BUSY` / `PERMIT` / `SHELL` /
    `DOWN`, or `STARTING` when the input box is not ready).
    PERMIT and DOWN short-circuit the wait — they will
    not transition to IDLE without operator action, so further
    polling is wasted time and delays the refusal message that
    the operator needs.

    With `progress=True` the function prints one short status line
    per second while waiting, so an operator running an
    interactive `ccm send --start` knows something is happening
    rather than staring at a frozen terminal until the timeout.

    With `window_id`, only that window is polled, and it must still
    be registered as `project_name` (else `DOWN`): a second window of
    a directory, which the full list shows once, is waited on itself.
    """
    if timeout_sec is None:
        timeout_sec = START_WAIT_SEC
    started = time.time()
    deadline = started + timeout_sec
    last_state = None
    last_progress = started
    ready_since = None
    while time.time() < deadline:
        time.sleep(0.5)
        if window_id:
            projects = ccm_core.build_project_list(
                fast=False, window_id=window_id)
            target = next((p for p in projects
                           if p.window_id == window_id), None)
            if target is not None and target.name != project_name:
                target = None
        else:
            projects = ccm_core.build_project_list(fast=False)
            target = next((p for p in projects if p.name == project_name), None)
        if target is None:
            return "DOWN"
        if target.detect_failed:
            ready_since = None
            last_state = "STARTING"
            continue
        last_state = target.state
        if last_state in ("PERMIT", "DOWN"):
            return last_state
        if last_state == "IDLE":
            if _start_composer_ready(pane_target or target.win_target):
                if ready_since is None:
                    ready_since = time.time()
                if time.time() - ready_since >= 1.0:
                    return "IDLE"
            else:
                ready_since = None
            last_state = "STARTING"
        else:
            ready_since = None
        now = time.time()
        if progress and now - last_progress >= _WAIT_PROGRESS_TICK_SEC:
            elapsed = now - started
            ccm_core.ccm_info(
                f"  [waiting {elapsed:.1f}s] state={last_state}"
            )
            last_progress = now
    return last_state or "BUSY"


# A visible empty composer is not proof that the input handler accepts keys.
# After launch, verify the visible body before Enter; never clear or retype it.
# Allow a short render lag without extending the startup readiness wait.
# Match the existing submit observation budget; 100 ms keeps a ready send fast.
_START_BODY_TIMEOUT_SEC = 2.0
_START_BODY_POLL_SEC = 0.1


# How many rows of a body Claude Code's input box shows: half the pane
# height less five (Claude Code 2.1.289). A taller body shows only its last rows, with the prompt
# glyph on the first of them, so the checks that read its start can
# never see it.
def composer_capacity(pane_target):
    """`(width, rows)`: the pane's width and how many rows of a body its
    input box shows. None when the pane size cannot be read."""
    size = ccm_core.tmux_cmd("display-message", "-p", "-t", pane_target,
                             "#{pane_width} #{pane_height}").split()
    if len(size) != 2 or not all(v.isdigit() for v in size):
        return None
    width, height = int(size[0]), int(size[1])
    if width < 3:
        return None
    return width, height // 2 - 5


def body_rows(message, width):
    """Rows `message` takes in an input box `width` columns wide. An
    estimate, not a bound: emoji sequences count wider and tabs
    narrower than drawn."""
    from ccm_render import display_width
    # A row holds at most `width` columns, and each line follows a
    # 2-column prompt or indent.
    return sum(-(-(display_width(line) + 2) // width)
               for line in message.split("\n"))


def _start_body_fits(pane_target, message):
    """False when the body looks taller than the input box can show, so
    typing it after a launch could not be confirmed. An estimate (see
    `body_rows`): it can refuse a body that fits (nothing is typed) or
    pass one that does not (the check after typing still stops it).
    None when the pane size cannot be read."""
    box = composer_capacity(pane_target)
    if box is None:
        return None
    width, shown = box
    return body_rows(message, width) <= shown


def _wait_for_start_body(pane_target, message):
    """Read only until the full body appears; retain the last failure evidence."""
    deadline = time.time() + _START_BODY_TIMEOUT_SEC
    while True:
        plain, attributed = capture_composer_snapshot(pane_target)
        if composer_has_message_prefix(plain, attributed, message, complete=True):
            return True, plain, attributed
        remaining = deadline - time.time()
        if remaining <= 0:
            return False, plain, attributed
        time.sleep(min(_START_BODY_POLL_SEC, remaining))


# ─── Submit acceptance ───
# Pressing Enter is not the same as the message being taken. Claude
# Code holds a prompt that carried characters it strips, showing it
# rewritten for the sender to confirm with a second Enter, and says
# so in a line above the composer that disappears after a few
# seconds. Enter alone therefore proves nothing, and a send that
# reports success on it reports a delivery that did not happen.
#
# Keep the explicit notice check for rewritten prompts: neither a
# subsequence comparison nor a cap on removed characters identifies them.
# Separately, an unchanged beginning that persists throughout the polling
# window is evidence that Enter left our body in the input box. A cleared
# composer ends the check immediately; no automatic second Enter is sent.
# The timeout bounds polling, not tmux capture latency.
_SUBMIT_ACCEPT_TIMEOUT_SEC = 2.0
_SUBMIT_ACCEPT_POLL_SEC = 0.4
# Minimum signature length to verify against. A very short message
# (< this) cannot be matched in the pane without false positives,
# so verification is skipped for it (rare for delegation messages).
_DELIVERY_SIG_MIN_LEN = 8


def _message_signature(message):
    """Return distinctive substrings of `message` to look for in the
    target's input box, or None when the message is too short to
    verify reliably.

    Returns a tuple, and a match on ANY of them counts, because a
    composer holding a long body shows only part of it. Claude's grows
    upward and keeps the leading row; a body that outgrows the pane
    scrolls instead and keeps the trailing row (a 30-line message
    renders as `↑ 24 more` with the head cut off). Checking one end only would report "did not land"
    for a message sitting right there. Take a candidate from each end.
    Startup submission uses a separate full-composer check instead."""
    candidates = [ln.strip() for ln in message.split("\n") if ln.strip()]
    if not candidates:
        return None
    # Cap each signature so a long line that wraps in the composer
    # still matches on its visible head.
    sigs = []
    for group in (candidates[:5], candidates[-5:]):
        sig = max(group, key=len)[:40]
        if len(sig) >= _DELIVERY_SIG_MIN_LEN and sig not in sigs:
            sigs.append(sig)
    return tuple(sigs) or None


def _body_landed(win_target, signatures):
    """True iff ANY of `signatures` appears in the target pane's
    visible text — i.e. the typed body reached the `❯` composer.
    Captures the whole visible area (the composer grows upward for
    multi-line input, so a tail-only read can miss the leading row).
    See `_message_signature` for why either end may be the one on
    screen."""
    cap = ccm_core.tmux_cmd("capture-pane", "-t", win_target, "-p") or ""
    if not cap.strip():
        cap = ccm_core.tmux_cmd(
            "capture-pane", "-a", "-t", win_target, "-p"
        ) or ""
    # Compare with whitespace removed from both sides. A composer
    # wraps the body to its own width, and the break lands wherever
    # the width falls — mid-word, or mid-sentence in a language that
    # writes without spaces. A signature that straddles the break is
    # then absent as a substring while sitting there in plain view,
    # and the send reports a failure that did not happen. A caller
    # who is told "not delivered" about a delivered message either
    # sends it twice or stops believing the check.
    flat = "".join(cap.split())
    return any("".join(sig.split()) in flat for sig in signatures)


def held_after_submit(pane_target, timeout=_SUBMIT_ACCEPT_TIMEOUT_SEC, *,
                      message=None, unread=None):
    """Evidence of an unsent prompt, or None without such evidence.
    With `unread`, a pane that cannot be read is looked at again, and
    that is the answer when it stays so; else it counts as no evidence.

    Explicit notices cover rewritten prompts. With a message, also check
    for its unchanged beginning persisting for the entire observation.
    Shared by direct sends and spool delivery; neither retries Enter.
    """
    deadline = time.time() + timeout
    unchanged = message is not None
    while True:
        plain, attributed = capture_composer_snapshot(pane_target)
        # An empty answer: tmux did not reply, or the pane is gone.
        if unread is not None and not plain.strip():
            if time.time() >= deadline:
                return unread
            time.sleep(_SUBMIT_ACCEPT_POLL_SEC)
            continue
        notice = prompt_held_notice(plain, attributed)
        if notice:
            return notice
        if composer_draft_fragment(plain, attributed) is None:
            return None     # nothing waiting in the composer
        unchanged = unchanged and composer_has_message_prefix(plain, attributed, message)
        if time.time() >= deadline:
            if unchanged:
                return "The beginning of the submitted message remains in the input box."
            return None
        time.sleep(_SUBMIT_ACCEPT_POLL_SEC)


# Characters a message body must never carry. `send-keys -l` types each
# one as a key: `\r` submits, ESC interrupts, `^C` / `^U` / DEL edit or
# quit, so a body holding them could submit extra prompts or reach the
# shell behind the target's Claude. `\n` is the line separator and `\t`
# is expanded by `clean_message`, so both are left out of the class.
_CTRL_CHARS = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')


def clean_message(message):
    """Return `message` with CRLF folded to LF and tabs expanded to the
    next multiple of four columns.
    Raises ValueError when any other control character remains."""
    message = message.replace("\r\n", "\n").expandtabs(4)
    bad = _CTRL_CHARS.search(message)
    if bad:
        raise ValueError(
            f"The message holds control character {bad.group()!r} at "
            f"offset {bad.start()}, which would be typed as a key — "
            "refusing before any key.")
    return message


def _type_body(win_target, lines, *, checked=False):
    """Type the message body into the target's composer: each
    non-empty line literally, with `M-Enter` (newline-without-submit)
    between lines. Does NOT send the committing Enter — the caller
    decides when (and whether) to submit.

    The `--` terminator before the line text is load-bearing: tmux's
    argument parser treats any argument starting with `-` as a flag
    cluster, so without it every line beginning with a dash — most
    commonly a Markdown bullet (`- item`) — fails the whole
    send-keys call with "invalid flag" and is silently dropped
    (stderr is swallowed by tmux_cmd), while the surrounding
    M-Enters still land: the receiver sees a blank line where each
    bullet was. The delivery check does not catch it when the
    signature it looks for survives in the other lines."""
    options = {"checked": True} if checked else {}
    # Backstop for every caller: refuse before the first key, so a body
    # is never half-typed. Callers clean or reject earlier with a
    # clearer message; this raises rather than exiting so a delivery
    # pass that reaches it fails one message, not the whole pass.
    if any(clean_message(line) != line for line in lines):
        raise ValueError("The message is not cleaned; refusing before any key.")
    for line_i, line in enumerate(lines):
        if line:
            _send_keys(win_target, "-l", "--", line, label=f"line:{line_i}", **options)
        if line_i < len(lines) - 1:
            _send_keys(win_target, "M-Enter", label=f"newline:{line_i}", **options)


# ─── Delivery-pane resolution ───
# Window state aggregates across panes, but send-keys to a window
# target lands in the ACTIVE pane. In a split window those can
# disagree: Claude idle in a side pane makes the window IDLE while
# the active pane is a bare zsh — and the message would be typed
# into the shell as commands. Resolving the actual claude-hosting
# pane and targeting it directly makes state and delivery refer to
# the same pane.

def _resolve_claude_pane_strict(win_target):
    """The pane that hosts claude in `win_target`, or None — with no
    window-target fallback.

    Used after `launch_claude` reported claude already running: the
    message is about to be typed into that pane, so the pane must be
    pinned as a specific id whose process is claude. "Could not list
    the panes" or "no pane hosts claude" is None here, never the
    window target (which would deliver to whatever pane is active,
    past the self-delivery guard and the final state check that both
    key on a pane id). The active pane wins when it hosts claude;
    otherwise a single claude pane; two or more without an active one
    is ambiguous — None."""
    ps_raw = ccm_core.ps_snapshot().strip()
    if not ps_raw:
        return None
    panes = enumerate_window_panes(win_target, ps_raw.split("\n"))
    live = [p for p in panes if not p.ignored and p.claude_pid]
    if not live:
        return None
    active = next((p for p in live if p.active), None)
    if active:
        return active.pane_id
    if len(live) == 1:
        return live[0].pane_id
    return None


def _detect_own_window(win_target, window_id, name):
    """The Project of the window `window_id` (shown as `win_target`),
    detected on its own and successfully, and still registered as
    `name` when that is given; exits the send otherwise."""
    try:
        own = (ccm_core.build_project_list(
            fast=False, window_id=window_id, strict=True)
            if window_id else [])
    except ccm_core.DetectionFailed:
        own = []
    if len(own) != 1 or own[0].window_id != window_id:
        ccm_core.ccm_die(
            f"Cannot read the state of window {win_target} — send refused.")
    if name is not None and own[0].name != name:
        ccm_core.ccm_die(
            f"Window {win_target} now holds {own[0].name}, not {name} — "
            "send refused.")
    return own[0]


def _resolve_delivery_pane(win_target):
    """Return `(pane_target, active_cmd)` for the pane that should
    receive the keystrokes.

      - When one or more panes host a claude process: the active
        pane if it hosts claude, else the single claude pane.
        Multiple claude panes with a non-claude active pane is
        ambiguous (Agent Teams split) → refuse via ccm_die.
      - When NO pane hosts claude (SHELL window): the active pane —
        that is where `--start` will launch Claude.

    `active_cmd` is the active pane's `pane_current_command` (used
    by the --start path to verify it is really a shell before
    typing the launch command), or None when pane enumeration
    failed and we fell back to the window target."""
    if ccm_roles.pending(win_target):
        ccm_core.ccm_die("Restore incomplete; retry the same snapshot before sending")
    ps_lines = ccm_core.ps_snapshot().strip().split("\n")
    panes = enumerate_window_panes(win_target, ps_lines)
    if not panes:
        # Defensive fallback: pane enumeration failed (tmux error).
        # Window target preserves pre-resolution behaviour.
        return win_target, None

    # A CCM_IGNORE'd pane is not a delivery candidate: never the claude
    # target, and never the "active" pane either (so a hidden sidekick
    # can't capture the send).
    live = [p for p in panes if not p.ignored]
    active = next((p for p in live if p.active), None)
    active_pane = active.pane_id if active else None
    active_cmd = active.current_command if active else None
    claude_panes = [p.pane_id for p in live if p.claude_pid]

    if not claude_panes:
        return (active_pane or win_target), active_cmd
    if active_pane in claude_panes:
        return active_pane, active_cmd
    if len(claude_panes) == 1:
        return claude_panes[0], active_cmd
    # The second line is the only place ccm volunteers CCM_IGNORE, and
    # deliberately so. A standing hint ("this window has two claude
    # panes — hide one") would fire for Agent Teams too, where hiding a
    # teammate costs you its PERMIT: advice that harms if followed.
    # Here the reader has already hit the ambiguity, and hiding really
    # does resolve it — an ignored pane drops out of `live` above, so
    # the remaining claude pane becomes the unique target.
    ccm_core.ccm_die(
        f"Multiple panes in {win_target} host a claude process "
        f"({', '.join(claude_panes)}) and the active pane is not one "
        "of them — the delivery target is ambiguous.\n"
        "  Switch focus to the pane that should receive the message, "
        "then retry.\n"
        "  If one of them is a sidekick rather than a teammate, hiding "
        "it from ccm resolves this for good — start it with "
        "`CCM_IGNORE=1`, or press `i` on it in the dashboard."
    )


def _window_id_of(target):
    """tmux's `#{window_id}` for a pane or window target; "" when it
    cannot be read (the target is gone, or tmux did not answer)."""
    if target.startswith("@"):
        return target
    return ccm_core.tmux_cmd(
        "display-message", "-p", "-t", target, "#{window_id}")


def pane_in_window(pane_id, window):
    """Whether pane `pane_id` is in `window` (a window id, or any
    window target) now, by tmux's own answer; False when either
    cannot be read."""
    here = _window_id_of(pane_id)
    return bool(here) and here == _window_id_of(window)


def _recheck_delivery_state(win_target, pane_target):
    """Re-detect the delivery pane's raw state immediately before
    typing (TOCTOU guard).

    The state gate in `cmd_send` runs on a `build_project_list`
    snapshot, and the interactive confirmation prompt can block for
    any length of time — the target may transition to PERMIT (or
    exit to SHELL) while the operator reads the preview. Typing on
    the stale verdict would inject the message into a permission
    dialog, breaking the "never type into PERMIT" safety story.
    Re-running `detect_pane_state` on the delivery pane closes the
    window with the same detection logic the rest of ccm uses; the
    cost is one ps snapshot + one list-panes + up to two capture-pane
    calls, negligible for a user-invoked command.

    Returns the raw state, or None when delivery resolution already
    fell back to the window target (no pane was pinned), or when a
    pinned pane missing from the window's pane list is confirmed in
    the window by its own id (its screen is then not read), or when the
    screen came back empty. None fails
    OPEN: refusing there would break ordinary sends. `"UNPLACED"`
    when a pinned pane is not shown in the window and tmux does not
    confirm it is there: a pane id follows its pane, so typing to it
    could reach another window."""
    ps_lines = ccm_core.ps_snapshot().strip().split("\n")
    panes = enumerate_window_panes(win_target, ps_lines)
    pane = next((p for p in panes if p.pane_id == pane_target), None)
    if pane is None:
        if pane_target.startswith("%") and not pane_in_window(
                pane_target, win_target):
            return "UNPLACED"
        return None
    rows = capture_pane_rows(pane.pane_id)
    state = detect_pane_state(
        pane.pane_pid, pane.pane_id, ps_lines, str(os.getpgrp()),
        current_command=pane.current_command,
        stored_clock=read_work_clock(win_target), rows=rows,
    )
    # A screen that could not be read shows no dialog either way.
    return None if state == "IDLE" and not rows else state


# ─── Composer-draft guard ───
# State detection cannot see a half-typed draft: the raw IDLE check
# matches `^❯\s`, which a composer already holding text satisfies too.
# So a send that arrives while the user is mid-sentence merges into
# their draft, and the committing Enter submits the garbled mix.
# The delivery path therefore reads the composer line itself and
# refuses while a draft is present. This shrinks the mixing race from
# "the whole IDLE period" to the capture→send-keys gap;
# that residual TOCTOU cannot be closed from outside the TUI and is
# accepted. A screen that stays empty is refused: neither a draft nor a
# dialog would be seen on it.
# Which line is the composer is the whole question — see
# `composer_draft_fragment`, which both `cmd_send` and the spool's
# delivery check call so they cannot answer it differently.


_SEND_USAGE = (
    "Usage: ccm send <name|#idx> <message> "
    "[--file path] [--stdin|-] [--force] [--start] [--now] [--no-enter] [-y|--yes]\n"
    "       --now refuses instead of queueing; --no-enter types without\n"
    "       submitting and is never queued\n"
    # `--` is the only way to send a message that starts with a dash,
    # and a user who needs it is by definition looking at a message
    # ccm just tried to parse as flags — so it belongs in the usage
    # line they are about to be shown, not only in the guide.
    "       ccm send <name> -- <message starting with a dash>"
)


# ─── Spool hand-off ───
# A target that cannot take the message right now (BUSY / PERMIT /
# SHELL / agents-TUI / a composer holding a draft) does not fail the
# send by default: the message is queued for the reconciler's
# delivery pass (see ccm_spool) and the sender is told. `--now`
# refuses instead, for callers that would rather
# retry themselves. Permanent errors — ambiguous target, self-send,
# unregistered window — still refuse immediately: they do not heal
# with time, so queueing them would only hide the mistake.

def _sender_label():
    """Use a verified project as the queued message's reply route."""
    return ccm_core.caller_context()[0]


def _queue_message(project_name, message, reason):
    """Spool the message for the reconciler's delivery pass and say
    so — never a silent exit 0, since "queued" and "delivered" are
    different facts and the sender planned around one of them."""
    sender = _sender_label()
    try:
        msg_id, n = ccm_spool.enqueue(project_name, sender, message)
    except OSError as exc:
        ccm_core.ccm_die(f"Not queued for {project_name}: {exc}")
    ttl_min = max(1, ccm_spool.SPOOL_TTL_SEC // 60)
    ccm_core.ccm_info(
        f"Queued for {project_name} ({reason}; {n} pending, "
        f"TTL {ttl_min}m, id {msg_id}).\n"
        f"  Inspect: `ccm spool list` · withdraw: "
        f"`ccm spool cancel {msg_id} {project_name}`"
    )


def _busy_refusal(project_name, when, no_enter):
    """The refusal for a BUSY target that got no `--force`."""
    if no_enter:
        return (
            f"{project_name} {when} — send refused. Wait until it is "
            "idle, or add --force to type the text into its input box "
            "now, still without submitting.")
    return (
        f"{project_name} {when}. The message would queue in the input "
        "buffer and mix with Claude's current turn. Use --force if "
        "that is what you want.")


#: How long a Claude that `--start` launched may read as a shell before
#: its message is left untyped.
_LAUNCH_SETTLE_SEC = 3.0


def _readable_screen(pane_target):
    """`capture_composer_snapshot`, tried again briefly while it comes
    back empty (a tmux hiccup)."""
    for wait in (0.1, 0.2, None):
        plain, attributed = capture_composer_snapshot(pane_target)
        if plain.strip() or wait is None:
            return plain, attributed
        time.sleep(wait)


def _agents_tui_blocks_send(raw_tail, project_name, message, now):
    """Refuse or queue delivery into an agents dispatch box, when the
    screen `raw_tail` shows one."""
    if ccm_core.is_agents_tui(raw_tail):
        if not now:
            _queue_message(
                project_name, message,
                "target is showing the `claude agents` TUI")
            return True
        tail_lines = [l for l in raw_tail.split("\n") if l.strip()][-8:]
        lines = [
            f"{project_name} is showing the `claude agents` TUI — send refused.",
            "  Reason: keystrokes typed into the agents TUI dispatch a NEW",
            "    agent-view session rather than landing in an existing",
            "    Claude conversation.",
            "  User action: switch to the target pane and use the TUI's",
            "    own input (Enter to open a session, ? for shortcuts), or",
            "    detach from `claude agents` before retrying.",
        ]
        if tail_lines:
            lines.append("  Pane tail:")
            lines.extend(f"    {l}" for l in tail_lines)
        ccm_core.ccm_die("\n".join(lines))

    return False


@ccm_core.caller_process_scope()
def cmd_send(args):
    """Send a prompt to a project's Claude Code session.

    Usage:
      ccm send <name|#idx> <message>       Send literal message + Enter
      ccm send <name> --file <path>        Read message from file
      ccm send <name> --stdin              Read message from stdin
      ccm send <name> --no-enter <msg>     Send without submitting;
                                           never spooled
      ccm send <name> --force <msg>        Send to a BUSY project (queued)
      ccm send <name> --start <msg>        Auto-launch Claude if SHELL
      ccm send <name> --now <msg>          Fail instead of spooling when
                                           the target cannot take it now
      ccm send -y <name> <msg>             Skip confirmation prompt
      ccm send <name> -- "--literal"       `--` ends flag parsing
    """
    if any(a in ("-h", "--help") for a in args):
        print(_SEND_USAGE)
        return
    target = None
    positional_parts = []
    message_file = None
    use_stdin = False
    no_enter = False
    force = False
    auto_start = False
    now = False
    skip_confirm = False

    stop_flags = False
    i = 0
    while i < len(args):
        arg = args[i]
        if not stop_flags and arg == "--":
            stop_flags = True
            i += 1
            continue
        if not stop_flags and arg.startswith("-") and arg != "-":
            if arg == "--file":
                i += 1
                if i >= len(args):
                    ccm_core.ccm_die("--file requires a path argument")
                message_file = args[i]
            elif arg == "--stdin":
                use_stdin = True
            elif arg == "--no-enter":
                no_enter = True
            elif arg == "--force":
                force = True
            elif arg == "--start":
                auto_start = True
            elif arg == "--now":
                now = True
            elif arg in ("-y", "--yes"):
                skip_confirm = True
            else:
                ccm_core.ccm_die(f"Unknown flag: {arg}\n{_SEND_USAGE}")
        else:
            if arg == "-":  # conventional stdin alias
                use_stdin = True
            elif target is None:
                target = arg
            else:
                positional_parts.append(arg)
        i += 1

    if not target:
        ccm_core.ccm_die(_SEND_USAGE)

    # Delivery from the queue submits the message, so a message that
    # must not be submitted is never queued.
    if no_enter:
        now = True

    # Resolve message source (exactly one of the three)
    positional_message = " ".join(positional_parts) if positional_parts else None
    source_count = sum(x is not None and x is not False for x in
                       (positional_message, message_file, use_stdin or None))
    if source_count == 0:
        ccm_core.ccm_die("No message provided (positional, --file, or --stdin)")
    if source_count > 1:
        ccm_core.ccm_die(
            "Provide exactly one of: positional message, --file, or --stdin"
        )

    if message_file:
        try:
            # newline="": line endings reach `clean_message` as written.
            with open(message_file, encoding="utf-8", newline="") as f:
                message = f.read()
        except OSError as e:
            ccm_core.ccm_die(f"Failed to read message file: {e}")
    elif use_stdin:
        message = sys.stdin.read()
        # Once we have consumed stdin, the interactive confirmation
        # prompt can no longer read from it (EOFError). Force-skip
        # confirmation so a TTY user running `ccm send demo --stdin`
        # and typing a body terminated by Ctrl-D is not silently
        # cancelled.
        skip_confirm = True
    else:
        message = positional_message

    try:
        message = clean_message(message)
    except ValueError as e:
        ccm_core.ccm_die(str(e))

    if not message.strip() and not no_enter:
        ccm_core.ccm_die(
            "Empty message (use --no-enter to send only Enter suppression)"
        )

    # Resolve target window
    session = ccm_core.require_session()

    # The registered name the window must carry: the target, unless
    # it was given as a window index.
    wanted = None
    if target.startswith("#"):
        idx = target[1:]
    else:
        # Name match wins over index interpretation, even for a
        # digit-only target: validate_name now rejects digit-only
        # names at creation, but a project named e.g. "123" from
        # before that guard must stay reachable by name. Explicit
        # `#123` above remains the way to force index semantics.
        idx = ccm_core.find_window(session, target)
        if idx is None:
            if target.isdigit():
                idx = target
            else:
                ccm_core.ccm_die(f"Project not found: {target}")
        else:
            wanted = target

    win_target = f"{session}:{idx}"

    # Look up project state from the current ccm scan
    projects = ccm_core.build_project_list(fast=False)
    matched = next((p for p in projects
                    if p.win_target == win_target or p.window_id == idx), None)
    # The window this send is about, by its id: every later step reads
    # and types into that window, even if windows are renumbered.
    target_id = matched.window_id if matched else ""
    if matched is None:
        approval = ccm_signals.approval_dir_checked()
        if approval is None:
            ccm_core.ccm_die(
                f"Cannot read the state of window {win_target} — send refused.")
        target_id = ccm_core.tmux_cmd(
            "display-message", "-p", "-t", win_target, "#{window_id}")
        if not target_id:
            ccm_core.ccm_die(
                f"Cannot read the state of window {win_target} — send refused.")
    if matched is None and approval:
        # With an external approval tool's report in play, a sibling's
        # state says nothing about this window's own waiting requests:
        # run detection for this window itself.
        matched = _detect_own_window(win_target, target_id, wanted)
    project_name = matched.name if matched else None
    if matched is None:
        # A second window registered against the SAME directory is
        # dropped from `projects` by build_project_list's seen_dirs
        # dedup, so the win_target lookup misses it although the
        # window is a legitimate ccm project. Fall back
        # to the same-directory sibling that IS tracked: delivery
        # still targets this window's own pane (resolved from
        # win_target below via _resolve_delivery_pane); only the
        # gating state is borrowed from the sibling — an
        # approximation, but far better than refusing outright.
        # The approximation is order-dependent: seen_dirs keeps the
        # FIRST window per directory, so with two same-dir windows
        # where window 1 is SHELL and window 2 hosts the running
        # claude, a send to window 2 borrows state=SHELL and is
        # refused without --start (pinned by
        # test_send_same_dir_second_window_sibling_shell_refused).
        proj_tag = ccm_core.tmux_cmd(
            "show-option", "-w", "-t", target_id, "-qv", "@ccm_project")
        dir_tag = ccm_core.tmux_cmd(
            "show-option", "-w", "-t", target_id, "-qv", "@ccm_dir")
        if proj_tag and dir_tag:
            canonical = ccm_core.canonical_dir(dir_tag)
            matched = next(
                (p for p in projects
                 if p.dir
                 and ccm_core.canonical_dir(p.dir) == canonical),
                None,
            )
            if matched is not None:
                # Display the target window's own name, not the
                # sibling's, so gating messages identify the pane
                # the user actually addressed.
                project_name = proj_tag
    if matched is None:
        ccm_core.ccm_die(f"Window is not a registered ccm project: {win_target}")
    if wanted is not None and project_name != wanted:
        ccm_core.ccm_die(
            f"Window {win_target} now holds {project_name}, not {wanted} — "
            "send refused.")
    if matched.detect_failed:
        # This pass could not detect the window and its state is the
        # previous pass's, kept for display: detect it again on its own.
        matched = _detect_own_window(win_target, target_id, project_name)
    window_ref = target_id or win_target

    state = matched.state

    # Resolve the pane that actually receives the keystrokes. The
    # gating state above is a window aggregate; delivery must go to
    # the claude-hosting pane (or, for SHELL windows, the active
    # pane where --start will launch). See _resolve_delivery_pane.
    pane_target, active_cmd = _resolve_delivery_pane(window_ref)

    # A PERMIT made only by a subagent's waiting request leaves the
    # main conversation's input box as its screen shows it: the
    # request is answered elsewhere. Gate on that screen, which also
    # catches a dialog; when it cannot be read, PERMIT stands.
    subagent_permit = False
    if state == "PERMIT" and ccm_signals.permit_is_subagent_only(
            matched.dir, matched.cached_session_id or ""):
        screen = _recheck_delivery_state(window_ref, pane_target)
        if screen in ("IDLE", "BUSY"):
            state = screen
            subagent_permit = True

    # Self-delivery guard. `ccm send` resolves delivery to the pane
    # hosting Claude, so a Claude session addressing its OWN project
    # resolves to the pane it is running in. Typing the body there
    # would inject it into the caller's own composer, and the state
    # gate below would consult a state the caller itself is producing
    # — a session is BUSY precisely because it is running this
    # command, so the gate reports BUSY and blames the target. That
    # self-reference reads as a spurious "the other agent is busy".
    # Refuse explicitly
    # instead: the honest answer is not a state verdict at all.
    #
    # A pane hint is usable when its process is an ancestor or its
    # registration matches our cwd; inherited hints may be stale.
    # Without a matching hint, the physical caller pane is unknown;
    # cwd-based project attribution must not invent a pane to exclude.
    _, caller_pane = ccm_core.caller_context(resolve_project=False)
    if caller_pane and caller_pane == pane_target:
        ccm_core.ccm_die(
            f"{project_name}'s Claude pane IS this pane ({pane_target}) — "
            "refusing to send a message to yourself.\n"
            "  Note: the state ccm would gate on here is your own, so a "
            "session checking it always sees itself BUSY.\n"
            "  To reach a second agent running in another pane of this "
            "window, `ccm send` is not the route — it only delivers to "
            "Claude panes. Read that pane with "
            f"`ccm capture {project_name}`, which prints every pane "
            "separately."
        )

    # State-based gating
    if state == "PERMIT":
        if not now:
            _queue_message(project_name, message,
                           "target is in PERMIT state")
            return
        # Give the caller (human or another Claude) enough information
        # to understand what the target pane is blocked on. The refusal
        # itself is unconditional — PERMIT is never auto-dismissed from
        # another pane even when the modal is safe, because
        # misclassification of a real permission dialog could
        # accidentally approve a tool call.
        raw_tail = ccm_core.tmux_cmd(
            "capture-pane", "-t", pane_target, "-p", "-S", "-10"
        ) or ""
        if not raw_tail.strip():
            raw_tail = ccm_core.tmux_cmd(
                "capture-pane", "-a", "-t", pane_target, "-p", "-S", "-10"
            ) or ""
        tail_lines = [l for l in raw_tail.split("\n") if l.strip()][-8:]
        category, guidance = ccm_core.classify_permit_modal(raw_tail)
        if category == "unknown-permit" and matched.permit_where:
            # No dialog was recognized: name the tool reporting the request.
            category = "external-approval"
            guidance = (
                f"{matched.permit_where} reports a permission request "
                "waiting for an answer.\n"
                f"User action required: answer it in {matched.permit_where}.")
        lines = [
            f"{project_name} is in PERMIT state — send refused.",
            f"  Classification: {category}",
            "  Guidance:",
        ]
        lines.extend(f"    {g}" for g in guidance.split("\n"))
        if tail_lines:
            lines.append("  Pane tail:")
            lines.extend(f"    {l}" for l in tail_lines)
        ccm_core.ccm_die("\n".join(lines))

    # IGNORED: every claude pane in the window is excluded via
    # `@ccm_ignore`, so ccm cannot see a delivery target at all.
    # Refused unconditionally — never queued (the spool assumes a
    # deliverable target exists) and never auto-started (`--start`
    # would launch claude into a visible pane, e.g. a sidekick's).
    # `ccm unignore` is the only exit from an invisible window.
    if state == "IGNORED":
        ccm_core.ccm_die(
            f"{project_name} is in IGNORED state — every Claude pane in "
            "its window is hidden via @ccm_ignore, so there is no "
            "visible delivery target.\n"
            f"  Run `ccm unignore {project_name}` to make the window "
            "visible again, then retry."
        )

    # True once we actually launched Claude this invocation (SHELL +
    # --start). Gates post-send delivery verification: only a
    # freshly-launched target can be in the premature-IDLE window
    # where the `❯` composer shows before input is accepted.
    did_launch = False
    if state == "SHELL":
        if not auto_start:
            if not now:
                _queue_message(
                    project_name, message,
                    "target is in SHELL state (Claude not running)")
                return
            ccm_core.ccm_die(
                f"{project_name} is in SHELL state (Claude not running). "
                "Use --start to auto-launch Claude before sending."
            )
        # Launch through the shared path: it re-reads the window now,
        # types nothing when a pane already hosts claude or no pane
        # can be verified as a shell, and judges the hand-off notice
        # before typing. The message body is never typed unless the
        # launch happened or claude was found already running.
        # The sender's own pane is excluded from the launch, and the
        # self-delivery guard is applied again to whatever pane the
        # message will now go to — the pane chosen here can differ
        # from the one checked at the top.
        result = ccm_window.launch_claude(
            window_ref, honour_setting=False,
            exclude_pane=caller_pane or None)
        if result.outcome == ccm_window.LAUNCHED:
            ccm_core.ccm_info(f"Starting Claude in {project_name}...")
            did_launch = True
            pane_target = result.pane
            if result.notice:
                ccm_core.ccm_warn(result.notice)
        elif result.outcome == ccm_window.ALREADY_RUNNING:
            ccm_core.ccm_info(
                f"Claude is already running in {project_name}; delivering "
                "to it without launching.")
            # Pin the pane the message will go to. No window-target
            # fallback here: the self-delivery guard below and the
            # final state check before typing both key on a pane id,
            # and a window target would slip past both.
            pane_target = _resolve_claude_pane_strict(window_ref)
            if pane_target is None:
                ccm_core.ccm_die(
                    f"Claude was found running in {project_name} a moment "
                    "ago, but no pane can be pinned as its host now (the "
                    "panes could not be read, or none hosts claude) — "
                    "nothing sent. Retry."
                )
            if caller_pane and caller_pane == pane_target:
                ccm_core.ccm_die(
                    f"{project_name}'s Claude pane IS this pane "
                    f"({pane_target}) — refusing to send a message to "
                    "yourself."
                )
        else:
            if result.reason:
                ccm_core.ccm_die(f"{project_name}: {result.reason}. Nothing sent.")
            ccm_core.ccm_die(
                f"{project_name} is in SHELL state but no pane could be "
                "verified as a shell prompt (an editor or pager may be in "
                "the foreground, or the panes could not be read) — "
                "refusing to type the Claude launch command. Nothing sent.\n"
                "  Switch to the target window, return the pane to a "
                "shell prompt (or focus a shell pane), then retry."
            )
        # Wait for the target to reach the input prompt. A fixed
        # sleep would mis-deliver the message when `claude
        # --continue` triggers a follow-on action — most commonly
        # an auto-`/compact` on resume of a long session, or a
        # session-resume picker (PERMIT modal). Refuse with the
        # captured pane tail so the operator sees exactly what
        # the target is doing and finishes by hand. Progress is
        # printed when run interactively so the operator does not
        # see a frozen terminal during the wait.
        interactive_wait = sys.stdout.isatty()
        ready_state = _wait_for_target_idle(
            project_name, progress=interactive_wait, pane_target=pane_target,
            window_id=target_id or None,
        )
        if ready_state != "IDLE":
            tail = ccm_core.tmux_cmd(
                "capture-pane", "-t", pane_target, "-p", "-S", "-15",
            )
            tail_lines = [l for l in tail.split("\n") if l.strip()]
            lines = [
                f"{project_name} did not reach IDLE within "
                f"{START_WAIT_SEC}s after the launch command; "
                "nothing was typed.",
                f"  Last observed state: {ready_state}",
                "  Possible causes: Claude resumed into an auto-action",
                "    (e.g. `/compact` on a long session, or a",
                "    session-resume picker), or the launch did not",
                "    reach the prompt at all (the pane tail below",
                "    shows what the CLI said). The message would",
                "    not land in a conversation, so the send is refused.",
                "  Switch to the target window, let the action finish",
                "    (or dismiss the modal, or start Claude by hand),",
                "    then retry.",
            ]
            if tail_lines:
                lines.append("  Pane tail:")
                lines.extend(f"    {l}" for l in tail_lines[-15:])
            ccm_core.ccm_die("\n".join(lines))

    if state == "BUSY" and not force:
        if not now:
            _queue_message(project_name, message, "target is BUSY")
            return
        ccm_core.ccm_die(_busy_refusal(project_name, "is BUSY", no_enter))

    if state == "IDLE" and _agents_tui_blocks_send(
            capture_composer_snapshot(pane_target)[0], project_name, message, now):
        return

    # Confirmation prompt (skip when piping or --yes)
    interactive = (
        not skip_confirm
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    )
    if interactive:
        preview = message.strip().replace("\n", " ")[:80]
        if len(message.strip()) > 80:
            preview += "..."
        tag = " (force)" if state == "BUSY" else ""
        print(f"Send to {project_name} ({state}{tag}): {preview}")
        try:
            ans = input("Proceed? [y/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            ccm_core.ccm_info("Cancelled")
            return
        if ans not in ("y", "yes"):
            ccm_core.ccm_info("Cancelled")
            return

    # TOCTOU guard: re-check the delivery pane's raw state after the
    # (potentially long-blocking) confirmation prompt, immediately
    # before any keystrokes. The gate above ran on a
    # build_project_list snapshot that can go stale while the
    # operator reads the preview — a target that transitioned to
    # PERMIT in the meantime must never receive the body (it would
    # be typed into the permission dialog). A None result (pane no
    # longer enumerable) fails open, matching the delivery-pane
    # resolution fallback, except in a pane where Claude was just launched.
    rechecked = _recheck_delivery_state(window_ref, pane_target)
    # Just launched, Claude can be missing from the process list for a
    # moment. One that stays away, or whose pane cannot be read, may have
    # gone back to the shell.
    deadline = time.monotonic() + _LAUNCH_SETTLE_SEC
    while (did_launch and rechecked in ("SHELL", None)
           and time.monotonic() < deadline):
        time.sleep(0.25)
        rechecked = _recheck_delivery_state(window_ref, pane_target)
    if rechecked == "UNPLACED":
        ccm_core.ccm_die(
            f"The pane chosen in {project_name} could not be confirmed in "
            "its window — nothing sent. Retry.")
    if rechecked is None and subagent_permit:
        # The screen let this past a PERMIT; with the screen unreadable
        # now, nothing says a dialog has not appeared since.
        if not now:
            _queue_message(project_name, message,
                           "target screen unreadable while in PERMIT")
            return
        ccm_core.ccm_die(
            f"{project_name} is in PERMIT for a subagent's request, and "
            "its screen could not be read again before typing — send "
            "refused. Retry, or wait for the request to be answered."
        )
    if rechecked is None and did_launch:
        if not now:
            _queue_message(project_name, message,
                           "Claude could not be seen running after its launch")
            return
        ccm_core.ccm_die(
            f"Claude was launched in {project_name}, but could not be seen "
            "running there just before typing — nothing typed. Retry.")
    if rechecked == "PERMIT":
        if not now:
            _queue_message(project_name, message,
                           "target transitioned to PERMIT mid-send")
            return
        ccm_core.ccm_die(
            f"{project_name} transitioned to PERMIT after the initial "
            "state check — send refused. PERMIT never receives "
            "keystrokes; resolve the dialog in the target pane, then "
            "retry."
        )
    if rechecked == "SHELL":
        # SHELL means no claude under the pane — the body would be
        # typed into a bare shell.
        if not now:
            _queue_message(project_name, message,
                           "target no longer hosts a running Claude")
            return
        ccm_core.ccm_die(
            f"{project_name} no longer hosts a running Claude (state "
            "changed to SHELL after the initial check) — refusing to "
            "type the message into a bare shell."
        )
    if rechecked == "BUSY" and not force:
        if not now:
            _queue_message(project_name, message,
                           "target became BUSY mid-send")
            return
        ccm_core.ccm_die(_busy_refusal(
            project_name, "became BUSY after the initial state check",
            no_enter))

    # Defensively exit any tmux mode on the target pane. Without this,
    # a pane stuck in copy-mode would interpret the message characters
    # as copy-mode bindings rather than typed input.
    _send_keys(pane_target, "-X", "cancel", label="pre-cancel")

    # Composer-draft guard (see the note under that heading). Runs after the mode cancel so the
    # capture reads the live composer, and before any payload
    # keystrokes. Applies to every delivery path — including `--force`
    # (queueing into a BUSY turn must not also merge into a draft) and
    # `--start` (the user may have typed into the freshly launched
    # composer during the IDLE wait).
    # The last look before typing, and one screen for all of it: it can
    # show a dialog or another view that the checks above could not read,
    # or that opened since (confirmation, startup and leaving a mode all
    # take time). Applies to --force and --start too.
    plain, attributed = _readable_screen(pane_target)
    if not plain.strip():
        if not now:
            _queue_message(project_name, message, "target screen unreadable")
            return
        ccm_core.ccm_die(
            f"The screen of {project_name} could not be read, so a dialog or "
            "a draft there would not be seen — nothing typed. Retry.")
    if shows_dialog(screen_rows(plain)):
        if not now:
            _queue_message(project_name, message,
                           "target transitioned to PERMIT mid-send")
            return
        ccm_core.ccm_die(
            f"{project_name} shows a dialog now — send refused. PERMIT "
            "never receives keystrokes; resolve the dialog in the target "
            "pane, then retry.")
    if _agents_tui_blocks_send(plain, project_name, message, now):
        return
    draft = composer_draft_fragment(plain, pane_text_attributed=attributed)
    if draft is not None:
        if not now:
            _queue_message(
                project_name, message,
                "target's composer holds a half-typed draft")
            return
        ccm_core.ccm_die(
            f"{project_name}'s composer holds a half-typed draft — "
            "send refused: the message would merge into text being "
            "written right now.\n"
            f"  Draft: \"{draft}\"\n"
            "  Finish or clear the draft in the target pane, then retry."
        )

    # Literal send, converting `\n` into M-Enter (Claude Code's
    # "newline without submit" key) so the body is delivered as a
    # single multi-line prompt rather than multiple submitted turns.
    if did_launch and _start_body_fits(pane_target, message) is False:
        if _trace_enabled():
            _trace_record(pane_target, "send-too-tall", (f"project={project_name}",))
        ccm_core.ccm_die(
            f"Claude is now running in {project_name}, but the message was not "
            "typed: it is taller than the input box can show, so right after "
            "a start ccm could not check that it arrived whole. Nothing was "
            f"typed. Send it again without --start ({project_name} is ready "
            "now), or put the text in a file and send a short line pointing "
            "to it."
        )

    lines = message.split("\n")
    if _trace_enabled():
        _trace_record(pane_target, "send-start",
                      (f"project={project_name}", f"lines={len(lines)}",
                       f"bytes={len(message)}"))
    _type_body(pane_target, lines)

    # Only a fully visible composer can confirm the body after launch.
    # A partial match (including old transcript text) is not enough. Clearing
    # and retyping is unsafe: the clear key can be dropped along with the text.
    if did_launch:
        confirmed, plain, attributed = _wait_for_start_body(pane_target, message)
        if not confirmed:
            if _trace_enabled():
                _trace_record(pane_target, "send-unverified", (f"project={project_name}",))
            if not plain.strip() or not composer_visible(plain):
                observation = "The input box could not be read."
            elif composer_draft_fragment(plain, attributed) is None:
                observation = "No message text is visible; some input may still remain."
            elif composer_has_message_prefix(plain, attributed, message):
                observation = "The beginning of the message remains in the input box."
            else:
                observation = "Text remains in the input box; the full message could not be confirmed."
            ccm_core.ccm_die(
                f"Delivery to {project_name} could not be confirmed. "
                "No submit Enter was sent. " + observation + " "
                "Check the recipient's input box and clear any leftover text "
                "before deciding whether to send again."
            )

    # Final submit (unless --no-enter), then confirm the target took
    # it: Enter is a keystroke, not an acceptance.
    if not no_enter:
        _send_keys(pane_target, "Enter", label="final-submit")
        notice = held_after_submit(pane_target, message=message)
        if notice:
            if _trace_enabled():
                _trace_record(pane_target, "send-not-accepted",
                              (f"project={project_name}",))
            ccm_core.ccm_die(
                f"{project_name} did not take the message: it is still in "
                f"that session's input box, unsent.\n"
                f"  {notice}\n"
                "  ccm does not press Enter again on its own, and does not "
                "rewrite what you sent. In the target window, either press "
                "Enter to send what is shown there, or clear it (ctrl+u) "
                "and review the message before resending."
            )
    if _trace_enabled():
        _trace_record(pane_target, "send-end", (f"project={project_name}",))

    if no_enter:
        ccm_core.ccm_info(
            f"Typing attempted for {project_name}; submit Enter not sent. "
            "Check the input box before submitting.")
    else:
        ccm_core.ccm_info(f"Sent to {project_name}")


# ─── ccm sidekick-send ───
# Delivers a prompt to the sidekick agent CLI (Kimi, Codex, …) in a
# split pane of the CALLER'S window. `ccm send` deliberately never
# reaches a sidekick — it only targets tracked Claude panes — so this
# is the other lane of the relay. What it enforces that the manual
# `tmux send-keys` procedure could only ask for:
#
#   - identity: the target is found from tmux metadata — the single
#     pane in the caller's own window whose foreground command is a
#     known external agent (EXTERNAL_AGENT_COMMANDS), with a working
#     directory inside this project. A mis-targeted send cannot
#     happen silently.
#   - no keys into a wait ccm can see: the sidekick is observed
#     (`ccm_core.observe_sidekicks`: its screen, Codex's hook record,
#     a waiting marker) before the body and again before Enter, and a
#     dialog or a view that takes keys stops the send. A sidekick
#     ccm cannot read is sent to; the guarantee is only for waits ccm
#     can confirm, and a change after the last look can still win.
#   - procedure: literal `-l --` typing, the settle pause before the
#     committing Enter, and a post-send capture confirming a fragment
#     of the message actually landed.
#
# Each run ends in one result (`_sidekick_send`): refused (no key
# sent), or attempted_* (keys were sent, with what is known after).
# The text output and `--json` are two renderings of it.

_SIDEKICK_SEND_USAGE = (
    "Usage: ccm sidekick-send <message> "
    "[--file path] [--stdin|-] [--no-enter] [--json]\n"
    "       ccm sidekick-send -- <message starting with a dash>\n"
    "Delivers to the sidekick agent CLI in a split pane of THIS window.\n"
    "--json prints one JSON object with the result."
)

# Pause between the typed body and the committing Enter. A peer TUI
# still digesting the inserted text when Enter arrives can take it as
# a newline instead of a submit; the body then sits in the composer
# unsent, looking exactly like a delivered message. Kimi needs this
# gap, and 0.3 s is enough. Claude Code's own
# composer tolerates a zero gap, which is why `ccm send` needs none.
_SIDEKICK_SUBMIT_SETTLE_SEC = 0.3
# How long before the end of that pause the sidekick is looked at
# again, so the look falls inside the pause rather than lengthening it.
_SIDEKICK_RECHECK_LEAD_SEC = 0.1

# Post-send confirmation polls the pane for a message fragment.
# Presence can pass spuriously when the same text was already on
# screen (resending an identical message) — accepted: the check
# exists to catch text that never arrived, not to prove ordering.
_SIDEKICK_VERIFY_TIMEOUT_SEC = 2.0
_SIDEKICK_VERIFY_POLL_SEC = 0.5


class _SidekickRefusal(Exception):
    """No key was sent; `reason` names why for `--json`."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def _resolve_sidekick_pane(caller_pane):
    """Return `(pane_id, agent_name)` of THE sidekick pane in the
    caller's window, refusing (_SidekickRefusal) on every ambiguity.

    Identity comes from tmux metadata only — the pane's foreground
    command against `external_agent_name`, and its working directory
    against the project directory."""
    _, verified_pane = ccm_core.caller_context(resolve_project=False)
    if not verified_pane or verified_pane != caller_pane:
        raise _SidekickRefusal(
            "caller_unverified",
            "Cannot verify the caller pane from process ancestry or working directory. "
            "Run sidekick-send from a pane of the registered project; "
            "the pane environment may be stale. Nothing sent.")
    fmt = "#{window_id}\t#{pane_current_command}\t#{pane_current_path}"
    info = (ccm_core.tmux_cmd(
        "display-message", "-p", "-t", caller_pane, fmt) or "").strip()
    parts = info.split("\t")
    if len(parts) < 3 or not parts[0]:
        raise _SidekickRefusal(
            "caller_unverified",
            f"Cannot identify the caller's window from {caller_pane} — "
            "is $TMUX_PANE stale? Run `ccm sidekick-send` from a live "
            "pane of the project window."
        )
    win_id, caller_cmd, caller_cwd = parts[0], parts[1], parts[2]

    agent = external_agent_name(caller_cmd)
    if agent:
        raise _SidekickRefusal(
            "wrong_direction",
            f"This pane IS the sidekick ({agent}) — refusing the "
            "reverse lane. To reach the window's Claude session, use "
            "`ccm send <project>`."
        )

    out = ccm_core.tmux_cmd(
        "list-panes", "-t", win_id, "-F",
        "#{pane_id}\t#{pane_current_command}\t#{pane_current_path}") or ""
    sidekicks = []
    for line in out.splitlines():
        f = line.split("\t")
        if len(f) < 3:
            continue
        name = external_agent_name(f[1])
        if name and f[0] != caller_pane:
            sidekicks.append((f[0], name, f[2]))

    if not sidekicks:
        raise _SidekickRefusal(
            "no_sidekick",
            "No sidekick pane in this window — no pane is running a "
            "known external agent CLI.\n"
            "  Start the sidekick in a split pane of this window first. "
            "To message another project's Claude session, use "
            "`ccm send <project>`."
        )
    if len(sidekicks) > 1:
        listing = ", ".join(f"{pid} ({name})" for pid, name, _ in sidekicks)
        raise _SidekickRefusal(
            "multiple_sidekicks",
            f"{len(sidekicks)} sidekick panes in this window "
            f"({listing}) — the target is ambiguous, refusing.\n"
            "  Keep exactly one sidekick pane in the window, or type "
            "into it by hand with tmux if you really run several."
        )

    pane_id, agent_name, pane_cwd = sidekicks[0]

    # The pane must belong to THIS project. The window's @ccm_dir tag
    # is the registered identity; fall back to the caller pane's own
    # cwd when the window is untagged. No reference at all fails
    # closed — the point of the check is that a mis-targeted send
    # cannot happen silently.
    ref = (ccm_core.tmux_cmd(
        "show-option", "-w", "-t", win_id, "-qv", "@ccm_dir") or "").strip()
    ref = ref or caller_cwd
    if not ref:
        raise _SidekickRefusal(
            "project_dir_unavailable",
            "Cannot establish this window's project directory (no "
            "@ccm_dir tag and the caller's cwd is unreadable) — "
            "refusing rather than guessing at the target."
        )
    ref_c = ccm_core.canonical_dir(ref)
    pane_c = ccm_core.canonical_dir(pane_cwd)
    if pane_c != ref_c and not pane_c.startswith(ref_c + os.sep):
        raise _SidekickRefusal(
            "outside_project",
            f"The sidekick pane {pane_id} runs in {pane_cwd}, outside "
            f"this project ({ref}) — refusing: the pane does not "
            "belong to this window's project."
        )
    return pane_id, agent_name


class _ObservationFailed(Exception):
    """A look at the sidekick broke part-way: what it would have shown,
    a wait from a hook or a marker included, is lost."""


def _observe_sidekick(pane_id, agent):
    """(observation, identity) of the sidekick in `pane_id` now, from a
    fresh pane list, process list, markers and hook records — nothing
    carried over from an earlier look. The observation is None when the
    pane is gone or runs another agent; the identity
    (`ccm_sidekick_notify.agent_process_identity`) is None when its
    process cannot be told. A screen ccm cannot read only leaves the
    state unknown; a look that breaks raises _ObservationFailed."""
    try:
        import ccm_sidekick_notify
        cache = ccm_core._build_panes_cache()
        ps_lines = ccm_core.ps_snapshot().strip().split("\n")
        pc = next((p for p in cache if p[2] == pane_id), None)
        if pc is None or external_agent_name(pc[3]) != agent:
            return None, None
        identity = ccm_sidekick_notify.agent_process_identity(pc[1], agent, ps_lines)
        markers = ccm_core._read_attention_markers(cache, ps_lines, strict=True)
        observed = next(o for o in ccm_core.observe_sidekicks(
            cache, pc[0], markers, [], ps_lines, strict=True) if o.pane == pane_id)
    except Exception as exc:
        ccm_core.log_caught_exception("sidekick_send_observe")
        raise _ObservationFailed from exc
    return observed, identity


def _wait_reason(observed):
    """"dialog" / "view" when the observed sidekick would take typed
    keys, else None."""
    if observed.state == "PERMIT":
        return "dialog"
    if observed.keys == "held":
        return "view"
    return None


_WAIT_TEXT = {
    "dialog": "is waiting on a dialog",
    "view": "shows a view that takes keys (such as selected text)",
    "pane_changed": "cannot be confirmed to be the same sidekick of this window",
    "observation_failed": "could not be looked at again",
}


def _sidekick_send(message, no_enter):
    """Send `message` to the caller's sidekick and return the result:
    {"outcome", "reason", "agent", "pane", "enter_requested",
    "enter_sent", "message"} with outcome "refused" (no key sent) or
    "attempted_seen" / "attempted_unseen" / "attempted_unchecked" /
    "attempted_stopped" / "attempted_failed" (keys were sent).
    `enter_sent` is False when Enter was not tried, True when tmux
    took it, None when it was tried and the result is unknown."""
    result = {"outcome": "refused", "reason": None, "agent": None,
              "pane": None, "enter_requested": not no_enter,
              "enter_sent": False, "message": ""}

    def done(outcome, reason=None, message=""):
        result.update(outcome=outcome, reason=reason, message=message)
        return result

    caller_pane = os.environ.get("TMUX_PANE", "")
    if not caller_pane:
        return done("refused", "not_in_tmux",
                    "ccm sidekick-send must run inside tmux ($TMUX_PANE is "
                    "unset) — it delivers to the sidekick pane of the caller's "
                    "own window.")
    try:
        pane_id, agent = _resolve_sidekick_pane(caller_pane)
        result.update(agent=agent, pane=pane_id)
        # TOCTOU: re-resolve immediately before typing. The pane found a
        # moment ago may have exited or been replaced while the message
        # was being read (a slow --file, a human at the keys) — typing
        # into its successor would be the mis-send this command exists
        # to prevent.
        again = _resolve_sidekick_pane(caller_pane)
    except _SidekickRefusal as refusal:
        return done("refused", refusal.reason, str(refusal))
    if again != (pane_id, agent):
        return done("refused", "pane_changed",
                    f"The sidekick pane changed while preparing the send "
                    f"({pane_id} → {again[0]}) — refusing. Retry the command.")

    try:
        observed, identity = _observe_sidekick(pane_id, agent)
    except _ObservationFailed:
        return done("refused", "observation_failed",
                    f"Could not look at the sidekick ({agent}, {pane_id}) — "
                    "refusing, since a dialog it shows could not be ruled out. "
                    "Retry the command.")
    if observed is None:
        return done("refused", "pane_changed",
                    f"The sidekick ({agent}, {pane_id}) changed while preparing "
                    "the send — refusing. Retry the command.")
    if identity is None:
        return done("refused", "pane_unidentified",
                    f"Cannot tell which {agent} process runs in {pane_id}, so a "
                    "change before Enter could not be noticed — refusing. "
                    "Type into it by hand if you must.")
    wait = _wait_reason(observed)
    if wait == "dialog":
        return done("refused", "dialog",
                    f"The sidekick ({agent}, {pane_id}) is waiting on a dialog — "
                    "refusing to type into it. Answer the dialog in that pane "
                    "first, then retry.")
    if wait == "view":
        return done("refused", "view",
                    f"The sidekick ({agent}, {pane_id}) shows a view that takes "
                    "keys (such as selected text) — refusing to type into it. "
                    "Close the view in that pane as its last line says, then retry.")

    # Defensively exit any tmux mode on the target pane (tmux reports
    # failure when the pane is in none, the usual case), then type the
    # body literally (shared helpers — see cmd_send).
    _send_keys(pane_id, "-X", "cancel", label="sidekick-pre-cancel")
    lines = message.split("\n")
    if _trace_enabled():
        _trace_record(pane_id, "sidekick-send-start",
                      (f"agent={agent}", f"lines={len(lines)}",
                       f"bytes={len(message)}"))
    try:
        _type_body(pane_id, lines, checked=True)
    except (OSError, ValueError):
        return done("attempted_failed", "typing_failed",
                    f"tmux failed while typing into the sidekick ({agent}, "
                    f"{pane_id}); what reached it is unknown and Enter was not "
                    "sent. Check its input box with `ccm capture` before "
                    "deciding whether to resend.")

    if not no_enter:
        # The settle pause is load-bearing — see the constant's note.
        # The sidekick is looked at again near its end; a look that
        # runs past it adds no further wait.
        deadline = time.monotonic() + _SIDEKICK_SUBMIT_SETTLE_SEC
        time.sleep(max(0.0, deadline - _SIDEKICK_RECHECK_LEAD_SEC
                       - time.monotonic()))
        # Still THE sidekick of the caller's window, not a pane that
        # moved away or one beside a newcomer — never a switch to
        # another pane.
        try:
            still = _resolve_sidekick_pane(caller_pane) == (pane_id, agent)
        except _SidekickRefusal:
            still = False
        try:
            now_observed, now_identity = (_observe_sidekick(pane_id, agent)
                                          if still else (None, None))
            failed = False
        except _ObservationFailed:
            failed = True
        time.sleep(max(0.0, deadline - time.monotonic()))
        stop = ("observation_failed" if failed
                else "pane_changed"
                if now_observed is None or now_identity != identity
                else _wait_reason(now_observed))
        if stop:
            return done("attempted_stopped", stop,
                        f"Typed into the sidekick ({agent}, {pane_id}) but did "
                        f"not press Enter: it {_WAIT_TEXT[stop]}. The text may be "
                        "in its input box; check with `ccm capture` before "
                        "deciding what to do.")
        try:
            _send_keys(pane_id, "Enter", label="sidekick-submit", checked=True)
        except OSError:
            result["enter_sent"] = None
            return done("attempted_failed", "enter_failed",
                        f"tmux did not confirm Enter for the sidekick ({agent}, "
                        f"{pane_id}); whether it was submitted is unknown. Check "
                        "with `ccm capture`; do not resend if received.")
        result["enter_sent"] = True

    # A visible fragment may be in the composer or an earlier conversation;
    # it does not confirm that this submission was accepted.
    submit = "submit Enter not sent" if no_enter else "submit Enter attempted"
    signature = _message_signature(message)
    if signature is None:
        return done("attempted_unchecked", None,
                    f"Delivery unconfirmed for sidekick {agent} ({pane_id}); {submit}; "
                    "message too short to auto-verify. "
                    "Check the conversation and input box with `ccm capture`.")
    deadline = time.time() + _SIDEKICK_VERIFY_TIMEOUT_SEC
    while not _body_landed(pane_id, signature):
        if time.time() >= deadline:
            if _trace_enabled():
                _trace_record(pane_id, "sidekick-send-unverified",
                              (f"agent={agent}",))
            return done("attempted_unseen", None,
                        f"Delivery to the sidekick ({agent}, {pane_id}) could "
                        "not be confirmed: no fragment of the message appeared "
                        "in the pane after sending.\n"
                        "  Check the conversation and input box with `ccm capture`: "
                        "do not resend if received; resolve leftover text before "
                        "deciding whether to resend.")
        time.sleep(_SIDEKICK_VERIFY_POLL_SEC)
    if _trace_enabled():
        _trace_record(pane_id, "sidekick-send-end", (f"agent={agent}",))
    return done("attempted_seen", None,
                f"Typed into sidekick {agent} ({pane_id}); {submit}; "
                "seen on screen, receipt not confirmed.")


#: Outcomes that end `ccm sidekick-send` with status 0.
_SIDEKICK_SEND_OK = ("attempted_seen", "attempted_unchecked")


def _sidekick_send_args(args):
    """(message, no_enter, as_json) from the arguments, or a
    _SidekickRefusal. `--json` counts only where a flag can stand:
    not after `--` and not as the value of `--file`."""
    positional_parts = []
    message_file = None
    use_stdin = False
    no_enter = False
    as_json = False

    stop_flags = False
    i = 0
    problem = None
    while i < len(args):
        arg = args[i]
        if not stop_flags and arg == "--":
            stop_flags = True
            i += 1
            continue
        if not stop_flags and arg.startswith("-") and arg != "-":
            if arg == "--file":
                i += 1
                if i >= len(args):
                    problem = problem or "--file requires a path argument"
                else:
                    message_file = args[i]
            elif arg == "--stdin":
                use_stdin = True
            elif arg == "--no-enter":
                no_enter = True
            elif arg == "--json":
                as_json = True
            else:
                problem = problem or f"Unknown flag: {arg}\n{_SIDEKICK_SEND_USAGE}"
        else:
            if arg == "-":  # conventional stdin alias
                use_stdin = True
            else:
                positional_parts.append(arg)
        i += 1
    return (positional_parts, message_file, use_stdin, no_enter, as_json,
            problem)


def _sidekick_send_message(positional_parts, message_file, use_stdin, no_enter):
    """The message to send, from exactly one source, or a
    _SidekickRefusal (mirroring cmd_send's conventions)."""
    positional_message = " ".join(positional_parts) if positional_parts else None
    source_count = sum(x is not None and x is not False for x in
                       (positional_message, message_file, use_stdin or None))
    if source_count == 0:
        raise _SidekickRefusal(
            "usage", "No message provided (positional, --file, or --stdin)")
    if source_count > 1:
        raise _SidekickRefusal(
            "usage", "Provide exactly one of: positional message, --file, or --stdin")
    if message_file is not None:
        try:
            # newline="": line endings reach `clean_message` as written.
            with open(message_file, encoding="utf-8", newline="") as f:
                message = f.read()
        except (OSError, UnicodeDecodeError) as e:
            raise _SidekickRefusal(
                "file_unreadable", f"Failed to read message file: {e}")
    elif use_stdin:
        try:
            message = sys.stdin.read()
        except (OSError, UnicodeDecodeError) as e:
            raise _SidekickRefusal(
                "stdin_unreadable", f"Failed to read the message from stdin: {e}")
    else:
        message = positional_message
    if not message.strip() and not no_enter:
        raise _SidekickRefusal(
            "usage", "Empty message (use --no-enter to send only Enter suppression)")
    try:
        message = clean_message(message)
    except ValueError as e:
        raise _SidekickRefusal("unsupported_text", str(e))
    return message


@ccm_core.caller_process_scope()
def cmd_sidekick_send(args):
    """Send a prompt to the sidekick agent CLI in the caller's window.

    Usage:
      ccm sidekick-send <message>            Send literal message + Enter
      ccm sidekick-send --file <path>        Read message from a file
      ccm sidekick-send --stdin              Read message from stdin
      ccm sidekick-send --no-enter <msg>     Send without submitting
      ccm sidekick-send --json <msg>         Print the result as JSON
      ccm sidekick-send -- "--literal"       `--` ends flag parsing
    """
    (positional_parts, message_file, use_stdin, no_enter, as_json,
     problem) = _sidekick_send_args(args)
    if any(a in ("-h", "--help") for a in args):
        if as_json:
            import ccm_json
            ccm_json.emit({"help": _SIDEKICK_SEND_USAGE})
        print(_SIDEKICK_SEND_USAGE)
        return
    try:
        if problem:
            raise _SidekickRefusal("usage", problem)
        message = _sidekick_send_message(positional_parts, message_file,
                                         use_stdin, no_enter)
    except _SidekickRefusal as refusal:
        result = {"outcome": "refused", "reason": refusal.reason,
                  "agent": None, "pane": None,
                  "enter_requested": not no_enter, "enter_sent": False,
                  "message": str(refusal)}
    else:
        result = _sidekick_send(message, no_enter)

    ok = result["outcome"] in _SIDEKICK_SEND_OK
    if as_json:
        import ccm_json
        if not ok:
            print(result["message"], file=sys.stderr)
        ccm_json.emit(result, 0 if ok else 1)
    if ok:
        ccm_core.ccm_info(result["message"])
    else:
        ccm_core.ccm_die(result["message"])
