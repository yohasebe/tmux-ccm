"""State detection orchestrator.

This module is the **thin orchestration layer** of ccm's state
machine. It glues three submodules together once per detection
cycle:

  1. `ccm_pane_state` — process tree + capture-pane → raw state
     (`detect_window_raw`, `find_claude_pid`, …)
  2. `ccm_activity`   — event-log + JSONL → activity → state
     (the **primary** detection path; returns None when it has no
     authoritative answer)
  3. `ccm_rules`      — declarative rule table + evaluator
     (the **legacy** safety net for cases where activity defers)

`detect_window_state` runs both paths and prefers the event-log
result; `apply_actions` writes the resolved state to tmux options
(`@ccm_prev_state`, `@ccm_completed_at`, `@ccm_bg_active`) and
records SHELL transitions for cluster-crash detection.
`build_detection_context` is the I/O-heavy input gatherer
(`tmux_cmd`, `ps_snapshot`, file reads).

This module also owns the optional debug trace (`CCM_DEBUG_TRACE`
env var) which writes one JSONL record per detection cycle.

## `@ccm_prev_state` write sites (2, intentionally distributed)

1. `apply_actions` → `_set_win_state` (this file)
   Detection-pipeline write. Runs every slow-path scan
   (inject_status poll, dashboard refresh) and records the
   resolved state so the next scan can key transition-based rules
   off `ctx.prev_state`.

2. `ccm_write_signal` (`hooks/lib.sh`)
   Hot-path write from Claude Code hook scripts. Bypasses the
   Python detector so the statusline reflects BUSY / PERMIT /
   SHELL with zero polling latency. Routing through Python would
   add interpreter startup to every hook event, which defeats the purpose of instant status updates.

When changing state-transition semantics, audit both sites.
"""

import json
import os
import time
from typing import Optional

import ccm_approval
import ccm_canaries
import ccm_agentview
import ccm_core  # late-bound for tmux_cmd / find_process_age
import ccm_jsonl
import ccm_signals
from ccm_activity import (background_work_reported, cli_status_candidate,
                           compaction_settled, derive_state_from_events)
from ccm_constants import BUSY_STALE_RELEASE_SEC
from ccm_pane_state import detect_window_raw, find_claude_pid, read_work_clock
from ccm_rules import (
    Action,
    DetectionContext,
    Rule,
    evaluate_rules,
)


# The times an IDLE spell leaves on its window: the completion that
# began it and the auto-exit clock. Any other state drops them.
IDLE_TIMES = ("@ccm_completed_at", "@ccm_idle_since")


def _set_win_state(win_target, state, completed_at=None):
    """Write @ccm_prev_state to the window, in one tmux command list
    with the times that go with it, so nothing lands between them: any
    state but IDLE drops `IDLE_TIMES`, so the next IDLE spell starts
    from neither; IDLE reached by a finished turn records
    `completed_at` with it."""
    args = ["set-option", "-wt", win_target, "@ccm_prev_state", state]
    if state != "IDLE":
        for option in IDLE_TIMES:
            args += [";", "set-option", "-u", "-wt", win_target, option]
    elif completed_at is not None:
        args += [";", "set-option", "-wt", win_target,
                 "@ccm_completed_at", str(completed_at)]
    ccm_core.tmux_cmd(*args)


UNRESOLVED_IDLE_OPTION = "@ccm_unresolved_idle"


def _unresolved_idle_max_gap(status_interval):
    """Allow the actual status/reconciliation cadence plus one missed tick."""
    try:
        tick = max(1, int(status_interval))
    except (TypeError, ValueError):
        tick = 15
    try:
        reconcile = max(0, int(os.environ.get("CCM_RECONCILE_INTERVAL", "20")))
    except ValueError:
        reconcile = 20
    period = max(1, (reconcile + tick - 1) // tick) * tick
    return max(BUSY_STALE_RELEASE_SEC, 2 * period + 2)


def _unresolved_idle_observation(previous, identity, raw, clock, now, prev_state,
                                 max_gap):
    """Measure consecutive idle observations, never unobserved elapsed time."""
    if identity is None or raw != "IDLE":
        return 0, 0, ""
    since = now
    credit = 0
    try:
        record = json.loads(previous)
        start, seen = record["since"], record["seen"]
        previous_credit = record["idle_seconds"]
        if (type(start) is int and type(seen) is int
                and 0 < start <= seen <= now
                and type(previous_credit) is int
                and 0 <= previous_credit <= seen - start
                and now - seen <= max_gap
                and prev_state == ("IDLE" if previous_credit > BUSY_STALE_RELEASE_SEC
                                   else "BUSY")
                and record["identity"] == identity
                and record["clock"] == clock):
            since = start
            credit = previous_credit + min(now - seen,
                                           max(1, BUSY_STALE_RELEASE_SEC // 2))
    except (ValueError, TypeError, KeyError):
        pass
    return since, credit, json.dumps(
        dict(identity=identity, since=since, seen=now, clock=clock,
             idle_seconds=credit), separators=(",", ":"))


# Window option naming the external approval tool where this window's
# PERMIT can be answered, when that is the only place it can be:
# written by `apply_actions`, read by the status and dashboard rows.
PERMIT_WHERE_OPTION = "@ccm_permit_where"


# The pass's pane-to-session table, kept for the `(panes_cache,
# ps_lines)` it was built from (compared by identity, so a later
# pass's lists rebuild it).
_PANE_SESSIONS = (None, None, None)


def _pane_sessions(panes_cache, ps_lines):
    """`{pane_id: (win_targets, session_id)}` for every live, watched
    Claude pane in the pass: not ignored, not parked, its session
    resolved from its own registration as the tracked pane's is
    (`resolve_pane_session`). A pane listed under several targets
    (a linked window) is one entry. Built once per pass."""
    global _PANE_SESSIONS
    cached_panes, cached_ps, table = _PANE_SESSIONS
    if cached_panes is panes_cache and cached_ps is ps_lines:
        return table
    table = {}
    for entry in panes_cache:
        if ccm_core._pane_is_ignored(entry):
            continue
        pane_id = entry[2]
        if pane_id in table:
            table[pane_id][0].add(entry[0])
            continue
        cp = find_claude_pid(entry[1], ps_lines)
        if not cp:
            continue
        info = ccm_jsonl.read_session_info(cp, ps_lines=ps_lines)
        if not info or info.get("parkedJobId"):
            continue
        sid = ccm_agentview.resolve_pane_session(info).session_id
        if sid:
            table[pane_id] = ({entry[0]}, sid)
    _PANE_SESSIONS = (panes_cache, ps_lines, table)
    return table


def _external_wait(approval_dir, win_target, project_dir, panes_cache,
                   ps_lines, now):
    """`(tool name or None, main_permit)` for the window: whether the
    external approval tool reports a waiting request for one of its
    panes' sessions, and whether one of those sessions' own signal is
    a PERMIT. A session id two panes share anywhere in the pass, and
    a session whose `SessionEnd` has run (its signal is `SHELL`), are
    left out: neither can be placed on a live pane of this window."""
    table = _pane_sessions(panes_cache, ps_lines)
    counts = {}
    for _targets, sid in table.values():
        counts[sid] = counts.get(sid, 0) + 1
    ids = []
    main_permit = False
    for targets, sid in table.values():
        if win_target not in targets or counts[sid] != 1:
            continue
        own = ccm_signals.main_signal_state(project_dir, sid)
        if own == "SHELL":
            continue
        main_permit = main_permit or own == "PERMIT"
        ids.append(sid)
    return ccm_approval.waiting_where(approval_dir, ids, now), main_permit


def build_detection_context(win_target, project_dir, prev_state,
                            panes_cache, ps_lines, own_pgid,
                            prev_bg_active: bool = False,
                            cached_session_id: Optional[str] = None,
                            cached_work_clock=None,
                            cached_unresolved_idle=None,
                            cached_status_interval=None,
                            write_session_cache=True,
                            approval_dir=None,
                            prev_permit_where=None,
                            ) -> DetectionContext:
    """Gather all inputs needed for rule evaluation.

    Read-only side effects only (tmux query, ps snapshot, file reads).
    The returned context is an immutable snapshot.
    """
    now = int(time.time())

    prev_work_clock = read_work_clock(win_target, cached=cached_work_clock)

    observed_clocks = []
    raw = detect_window_raw(win_target, panes_cache, ps_lines, own_pgid,
                            stored_clock=prev_work_clock,
                            clock_out=observed_clocks)
    work_clock = observed_clocks[0] if observed_clocks else None

    # Find the window's primary claude_pid (first pane that hosts one).
    # Used to resolve the exact JSONL path via the runtime session file
    # at ~/.claude/sessions/{pid}.json AND to measure how long Claude
    # has been running (input to the startup-transient rule).
    claude_pid = None
    claude_pid_age = -1
    claude_pane = ""
    for entry in panes_cache:
        wt = entry[0]
        pane_pid = entry[1]
        if wt != win_target:
            continue
        # Skip CCM_IGNORE'd panes: their session must never become the
        # window's tracked session (that is the whole point of ignore).
        if ccm_core._pane_is_ignored(entry):
            continue
        cp = find_claude_pid(pane_pid, ps_lines)
        if cp:
            claude_pid = cp
            claude_pid_age = ccm_core.find_process_age(cp, ps_lines)
            claude_pane = entry[2]
            break

    # Session_id resolution: claude_pid → ~/.claude/sessions/<pid>.json
    # → sessionId. This is the primary key for hook signal / events
    # files. Cache on the @ccm_session_id tmux window option so the
    # fast path (statusline, evaluate_fast) can read it without
    # repeating the pid chain. Re-write only when the value changes
    # to avoid pointless tmux churn on every scan.
    session_id = None
    # What this cycle learned from the session registry: a validated
    # record, or None when the pid has no usable record — including
    # the pid-reuse rejection below. Passed on to the JSONL resolver
    # so it neither reads the file a second time nor reads it without
    # the check. Stays UNCHECKED when there is no claude pid at all.
    session_info = ccm_jsonl.UNCHECKED
    activity_session = ccm_agentview.PaneSession()
    info = None
    if claude_pid is not None:
        # Pass `ps_lines` so `read_session_info` can verify the
        # session_info file's recorded start against the live process's
        # etime — defends against pid recycling where a prior
        # claude session's json file lingers under the same pid.
        info = ccm_jsonl.read_session_info(claude_pid, ps_lines=ps_lines)
        session_info = info or None
        activity_session = ccm_agentview.resolve_pane_session(info)
        session_id = activity_session.session_id
    cli = ccm_agentview.cli_session_status(info, claude_pane)
    if win_target and write_session_cache:
        # `cached_session_id` is the value already read from the
        # bulk `list-windows` query in `build_project_list`, so we
        # avoid an extra `show-option` subprocess per project per
        # cycle. When it's None (e.g. a direct caller without the
        # cached value, like a one-off `cmd_debug_trace` invocation)
        # we still pay one show-option as a defensive fallback.
        prev_sid = cached_session_id if cached_session_id is not None else (
            ccm_core.tmux_cmd(
                "show-option", "-w", "-t", win_target, "-qv", "@ccm_session_id"
            )
        )
        if session_id and session_id != prev_sid:
            ccm_core.tmux_cmd(
                "set-option", "-w", "-t", win_target,
                "@ccm_session_id", session_id,
            )
        elif not session_id and prev_sid:
            # claude exited / no session yet — clear cached value so
            # the fast path doesn't read a stale session_id's signal
            ccm_core.tmux_cmd(
                "set-option", "-w", "-t", win_target, "-u", "@ccm_session_id"
            )

    hook_state = ""
    hook_ts = 0
    hook_age = -1
    if project_dir:
        # `session_id or ""`: when no session_id was resolved (SHELL
        # window — no claude pid — or session_info unreadable), the
        # `@ccm_session_id` cache was already cleared above, so "" is
        # the authoritative "no session" form. Passing None here would
        # make `read_hook_signal` fall back to a per-project
        # `list-windows -a` tmux subprocess on EVERY detection cycle.
        sig = ccm_signals.read_hook_signal(
            project_dir, session_id=session_id or "")
        if sig is not None:
            hook_ts, hook_state, _detail = sig
            # SHELL hook signal is ignored: process tree is authoritative
            # for SHELL; trusting a stale SHELL signal while raw=IDLE
            # causes false SHELL after Claude restarts.
            if hook_state == "SHELL":
                hook_state = ""
                hook_ts = 0
            else:
                hook_age = now - hook_ts

    jsonl_activity = []
    jsonl_interrupt = []
    jsonl_queue = []
    jsonl_after_reply = []
    if activity_session.parked:
        jsonl_age, jsonl_last_stop_reason = (
            ccm_jsonl.read_jsonl_tail_info_for_session(
                activity_session.cwd or project_dir, session_id,
                interrupt_out=jsonl_interrupt, queue_out=jsonl_queue,
                after_reply_out=jsonl_after_reply)
            if session_id else (-1, None))
    elif project_dir:
        jsonl_age, jsonl_last_stop_reason = ccm_jsonl.read_jsonl_tail_info(
            project_dir, claude_pid=claude_pid, session_info=session_info,
            activity_out=jsonl_activity, interrupt_out=jsonl_interrupt,
            queue_out=jsonl_queue, after_reply_out=jsonl_after_reply,
        )
    else:
        jsonl_age, jsonl_last_stop_reason = -1, None

    previous_idle = cached_unresolved_idle
    if previous_idle is None:
        previous_idle = (ccm_core.tmux_cmd(
            "show-option", "-w", "-t", win_target, "-qv", UNRESOLVED_IDLE_OPTION)
            if win_target else "")
    identity = ([str(claude_pid), info.get("startedAt"), info.get("sessionId"),
                 info.get("parkedJobId")]
                if activity_session.unresolved and info else None)
    status_interval = cached_status_interval
    if status_interval is None and activity_session.unresolved:
        status_interval = ccm_core.tmux_cmd(
            "show-option", "-t", win_target, "-qv", "status-interval")
    idle_max_gap = _unresolved_idle_max_gap(status_interval)
    idle_since, idle_seconds, idle_record = _unresolved_idle_observation(
        previous_idle, identity, raw, work_clock, now, prev_state, idle_max_gap)

    agent_ts = 0
    agent_permit_ts = 0
    background = False
    events = ()
    if session_id and _event_log_enabled():
        agent_ts = ccm_signals.read_agent_activity(
            project_dir, session_id=session_id)
        agent_permit = ccm_signals.read_agent_permit(
            project_dir, session_id=session_id)
        if agent_permit is not None:
            agent_permit_ts = agent_permit[0]
        events = ccm_signals.read_events_tail(project_dir, session_id=session_id)
        background = background_work_reported(
            events,
            ccm_signals.read_stop_background(project_dir, session_id=session_id))

    external_wait = None
    main_permit = False
    if approval_dir is None:
        approval_dir = ccm_signals.approval_dir()
    if approval_dir and raw not in ("SHELL", "DOWN", "IGNORED"):
        external_wait, main_permit = _external_wait(
            approval_dir, win_target, project_dir, panes_cache, ps_lines, now)
    if prev_permit_where is None:
        # Only a pass that writes the label needs the stored one.
        prev_permit_where = (ccm_core.tmux_cmd(
            "show-option", "-w", "-t", win_target, "-qv", PERMIT_WHERE_OPTION)
            if win_target and write_session_cache else "")

    return DetectionContext(
        raw=raw,
        hook_state=hook_state,
        hook_ts=hook_ts,
        hook_age=hook_age,
        prev_state=prev_state,
        jsonl_age=jsonl_age,
        jsonl_last_stop_reason=jsonl_last_stop_reason,
        claude_pid_age=claude_pid_age,
        now=now,
        prev_bg_active=prev_bg_active,
        session_id=session_id,
        session_unresolved=activity_session.unresolved,
        unresolved_idle_since=idle_since,
        unresolved_idle_seconds=idle_seconds,
        unresolved_idle_max_gap=idle_max_gap,
        unresolved_idle_record=idle_record,
        prev_unresolved_idle_record=previous_idle,
        work_clock=work_clock,
        prev_work_clock=prev_work_clock,
        agent_ts=agent_ts,
        agent_permit_ts=agent_permit_ts,
        background_work=background,
        external_wait=external_wait,
        main_permit=main_permit,
        prev_permit_where=prev_permit_where or "",
        cli_status=cli.status,
        cli_status_ms=cli.since_ms,
        cli_identity=cli.identity,
        cli_pane=claude_pane if claude_pid is not None else "",
        jsonl_activity_ts=int(jsonl_activity[0]) if jsonl_activity else 0,
        jsonl_interrupt_age=(now - int(jsonl_interrupt[0])) if jsonl_interrupt else -1,
        jsonl_queue_op=jsonl_queue[0][0] if jsonl_queue else "",
        jsonl_queue_ts=int(jsonl_queue[0][1] or 0) if jsonl_queue else 0,
        jsonl_after_reply=jsonl_after_reply[0] if jsonl_after_reply else "",
        compaction_settled=compaction_settled(
            events, jsonl_after_reply[0] if jsonl_after_reply else ""),
    )


def apply_actions(win_target, project_dir, ctx: DetectionContext, rule: Rule,
                  state: str, event_log_state=None, where_out=None,
                  events=None) -> str:
    """Execute the side effects declared by a matched rule.

    Returns the resolved state string.

    `event_log_state` is the result of `derive_state_from_events`
    when the event-log path is enabled (the default); it is
    forwarded to `_trace_scan` so the debug trace records both
    states on every scan regardless of which one is committed.
    """
    # Optional trace log — useful for debugging false-BUSY / false-IDLE
    # reports without requiring a second ccm process. Activated by
    # setting CCM_DEBUG_TRACE to a file path in the environment of the
    # process that runs detection (inject_status, dashboard, etc.).
    # Each scan cycle appends one JSON-per-line record with every
    # DetectionContext input plus the matched rule + resolved state.
    # Writing happens here (after the rule is known, before side
    # effects) so a malformed trace never corrupts real state.
    _trace_scan(win_target, ctx, rule, state, event_log_state=event_log_state,
                events=events, bg_shown=bg_flag_after(rule, state, ctx))

    # Record SHELL transitions for cluster-crash detection (#48069).
    # A transition into SHELL from a known *active* state (BUSY /
    # IDLE / PERMIT) is a real session exit and gets pushed.
    if state == "SHELL" and ctx.prev_state in (
        "BUSY", "IDLE", "PERMIT"
    ):
        ccm_canaries._push_shell_transition(win_target)

    if ctx.unresolved_idle_record != ctx.prev_unresolved_idle_record:
        if ctx.unresolved_idle_record:
            ccm_core.tmux_cmd("set-option", "-wt", win_target,
                              UNRESOLVED_IDLE_OPTION, ctx.unresolved_idle_record)
        else:
            ccm_core.tmux_cmd("set-option", "-wut", win_target,
                              UNRESOLVED_IDLE_OPTION)

    # Where the PERMIT can be answered, when only an external approval
    # tool holds it: no dialog of the main conversation, none on
    # screen. Written on change only.
    where = (ctx.external_wait
             if (state == "PERMIT" and ctx.external_wait is not None
                 and ctx.raw != "PERMIT" and not ctx.main_permit)
             else "")
    if where_out is not None:
        where_out.append(where)
    if where != ctx.prev_permit_where:
        if where:
            ccm_core.tmux_cmd("set-option", "-wt", win_target,
                              PERMIT_WHERE_OPTION, where)
        else:
            ccm_core.tmux_cmd("set-option", "-wut", win_target,
                              PERMIT_WHERE_OPTION)

    if _rule_holds(rule, state, ctx):
        return state

    # Work-clock persistence. The tick check in ccm_pane_state
    # compares the window's current clock against the value stored
    # here last pass — and that history cannot live in-process,
    # because tmux spawns the periodic path (ccm inject-status, the
    # one auto-exit runs on) fresh every status-interval. Write on
    # CHANGE only: a static frame must never refresh the timestamp,
    # because its age is the verdict. Same shape as the
    # @ccm_session_id cache above, including clearing when the clock
    # disappears so a later identical footer starts fresh.
    prev_clock_str = ctx.prev_work_clock[0] if ctx.prev_work_clock else None
    if ctx.work_clock != prev_clock_str:
        if ctx.work_clock is None:
            ccm_core.tmux_cmd("set-option", "-wut", win_target, "@ccm_work_clock")
            ccm_core.tmux_cmd("set-option", "-wut", win_target, "@ccm_work_clock_ts")
        else:
            ccm_core.tmux_cmd("set-option", "-wt", win_target,
                              "@ccm_work_clock", ctx.work_clock)
            ccm_core.tmux_cmd("set-option", "-wt", win_target,
                              "@ccm_work_clock_ts", str(ctx.now))

    # Action.DEFAULT — set @ccm_prev_state.
    # Skip the write when the value is already what we'd set. A tmux
    # subprocess per window would dominate the slow path, and in the
    # steady state most writes are no-ops, so a subprocess is paid only
    # when a state actually transitions.
    # BUSY/PERMIT → IDLE is a finished turn: its time is written with
    # the state, for the dashboard's `* elapsed` marker (shown for
    # COMPLETED_AT_TIMEOUT seconds). SHELL → IDLE is not.
    if state != ctx.prev_state:
        if state == "IDLE" and ctx.prev_state in ("BUSY", "PERMIT"):
            _set_win_state(win_target, state, completed_at=ctx.now)
        else:
            _set_win_state(win_target, state)

    # Background-activity affordance. State captures "whose turn
    # it is" (BUSY = claude is responding, IDLE = user has the
    # ball). But process-tree detection sets raw=BUSY whenever a
    # tool grandchild exists — including leftover dev servers /
    # background scripts claude started but no longer owns.
    # Surface the discrepancy as a `(bg)` UI suffix so the user
    # knows "claude is at rest, but something it spawned is still
    # alive". Written when committed state is IDLE but raw says
    # BUSY, or while Claude Code reports background work outstanding;
    # cleared otherwise, so a stale flag cannot survive a state
    # change.
    if shows_bg(state, ctx):
        # Only write when transitioning into bg-active mode.
        if not ctx.prev_bg_active:
            ccm_core.tmux_cmd("set-option", "-wt", win_target, "@ccm_bg_active", "1")
    elif ctx.prev_bg_active:
        # Clear when no longer applicable, but only when actually
        # set. Most windows never enter bg-active mode; unconditional
        # unset would add one tmux subprocess per window per refresh
        # cycle for no benefit.
        ccm_core.tmux_cmd("set-option", "-wut", win_target, "@ccm_bg_active")

    return state


def shows_bg(state, ctx):
    """True when a cycle that commits `state` sets `(bg)`: the state is
    IDLE and either something Claude started is still alive (raw=BUSY)
    or Claude Code reported background work outstanding."""
    return state == "IDLE" and (ctx.raw == "BUSY" or bool(ctx.background_work))


def _rule_holds(rule, state, ctx):
    """True when applying `rule` keeps the committed state and the
    window's flags as they are. A PERMIT an external tool reports is
    kept even where the rule holds: the state it sets is not the
    rule's guess."""
    return rule.action == Action.HOLD_NO_WRITE and not (
        state == "PERMIT" and ctx.external_wait is not None)


def bg_flag_after(rule, state, ctx):
    """Whether the window shows `(bg)` once this cycle is applied: a
    held cycle keeps the stored flag (`ctx.prev_bg_active`)."""
    if _rule_holds(rule, state, ctx):
        return ctx.prev_bg_active
    return shows_bg(state, ctx)


def _event_log_enabled():
    """Return True if the event-log detection path should run.

    Reads CCM_USE_EVENT_LOG. Unset (the default) and any truthy
    value enable the event-log path; falsy values (``""`` / ``"0"``
    / ``"off"`` / ``"no"`` / ``"false"``, case-insensitive) act as
    a diagnostic kill-switch that forces legacy-only operation.
    """
    raw_env = os.environ.get("CCM_USE_EVENT_LOG")
    if raw_env is None:
        return True
    return raw_env.strip().lower() not in ("", "0", "off", "no", "false")


def resolve_state_from_context(ctx: DetectionContext, project_dir: str,
                               events_out=None):
    """Single decision point that picks the resolved state for a
    built `DetectionContext`. Returns
    `(state, matched_rule, event_log_state)`:

      - `state` — the state to commit (BUSY / IDLE / PERMIT / SHELL /
        DOWN). The event-log primary path takes priority when it
        returns a non-None answer; otherwise the legacy rule-table
        result is used.
      - `matched_rule` — the rule from `DETECTION_RULES` that fired
        (always returned; needed for `apply_actions` even when the
        event-log path overrode the state, because the rule's
        `action` and `phase` drive side effects and tracing).
      - `event_log_state` — the raw output of
        `derive_state_from_events` (or None when the kill-switch
        `CCM_USE_EVENT_LOG=off` is set, or when the primary path
        deferred). Forwarded to the trace writer so a diff between
        the two paths is visible in observation logs.

    This function is the "two-path" merge in one place. The
    orchestrator just calls it.

    An external approval tool's report of a waiting subagent request
    (`ctx.external_wait`) is laid over the result last: PERMIT for a
    window with a live Claude, whatever the main conversation is
    doing, as a waiting request of ccm's own subagent hooks is.
    """
    state, rule, event_log_state = _resolve_own_state(ctx, project_dir,
                                                      events_out)
    if (ctx.external_wait is not None
            and state not in ("SHELL", "DOWN", "IGNORED")):
        state = "PERMIT"
    return state, rule, event_log_state


def _resolve_own_state(ctx: DetectionContext, project_dir: str,
                       events_out=None):
    """`resolve_state_from_context` from ccm's own observations.
    `events_out`, when a list, receives the event-log tail the state
    was derived from, for the trace; it stays empty when none was
    read."""
    rule, legacy_state = evaluate_rules(ctx)

    if ctx.session_unresolved and ctx.raw not in ("SHELL", "DOWN", "IGNORED"):
        if (ctx.raw == "IDLE"
                and ctx.unresolved_idle_seconds > BUSY_STALE_RELEASE_SEC):
            return legacy_state, rule, None
        return ("PERMIT" if ctx.raw == "PERMIT" else "BUSY"), rule, None

    event_log_state = None
    # raw=IGNORED short-circuits the event-log path: the verdict is
    # about visibility (every claude pane is deliberately unseen), not
    # activity, and the log belongs to sessions ccm chose not to
    # watch — their hooks early-exit, so anything in it is stale and
    # must not resurrect a claim. It would also read pid_present as
    # False and answer SHELL, overriding the verdict.
    if _event_log_enabled() and ctx.raw != "IGNORED":
        # `ctx.session_id or ""` — same N+1 guard as the hook-signal
        # read in build_detection_context: a SHELL window has no
        # session_id, and None would trigger a per-cycle tmux
        # `list-windows -a` fallback inside `_events_log_path`.
        events = ccm_signals.read_events_tail(
            project_dir, session_id=ctx.session_id or "")
        if events_out is not None:
            events_out.append(events)
        # pid_present: the legacy raw detection already resolved
        # SHELL when no claude process is present, so raw not in
        # ("SHELL", "DOWN") is a reliable proxy without a second ps
        # scan. IGNORED's visible panes host no claude either.
        pid_present = ctx.raw not in ("SHELL", "DOWN", "IGNORED")
        event_log_state = derive_state_from_events(
            events=events,
            jsonl_stop_reason=ctx.jsonl_last_stop_reason,
            pid_present=pid_present,
            claude_pid_age=ctx.claude_pid_age,
            raw=ctx.raw,
            jsonl_age=ctx.jsonl_age,
            now=ctx.now,
            agent_ts=ctx.agent_ts,
            agent_permit_ts=ctx.agent_permit_ts,
            interrupt_age=ctx.jsonl_interrupt_age,
            after_reply=ctx.jsonl_after_reply,
        )

    state = event_log_state if event_log_state is not None else legacy_state
    return state, rule, event_log_state


def detect_window_state(win_target, project_dir, prev_state,
                        panes_cache, ps_lines, own_pgid,
                        prev_bg_active: bool = False,
                        cached_session_id: Optional[str] = None,
                        cached_work_clock=None,
                        cached_unresolved_idle=None,
                        cached_status_interval=None,
                        approval_dir=None,
                        prev_permit_where=None,
                        where_out=None):
    """Full detection pipeline. Returns the resolved state string.
    With `where_out` (a list), the window's `@ccm_permit_where` as
    this pass leaves it is appended to it.

    Three-line orchestrator:
      1. `build_detection_context` — gather inputs (I/O heavy)
      2. `resolve_state_from_context` — event-log primary, legacy
         rules as fallback (pure)
      3. `apply_actions` — execute tmux / file side effects

    `CCM_USE_EVENT_LOG=off` opts out (legacy only) — the
    diagnostic kill-switch lives inside `resolve_state_from_context`.
    """
    ctx = build_detection_context(
        win_target, project_dir, prev_state,
        panes_cache, ps_lines, own_pgid,
        prev_bg_active=prev_bg_active,
        cached_session_id=cached_session_id,
        cached_work_clock=cached_work_clock,
        cached_unresolved_idle=cached_unresolved_idle,
        cached_status_interval=cached_status_interval,
        approval_dir=approval_dir,
        prev_permit_where=prev_permit_where,
    )
    events = []
    state, rule, event_log_state = resolve_state_from_context(
        ctx, project_dir, events_out=events)
    return apply_actions(win_target, project_dir, ctx, rule, state,
                         event_log_state=event_log_state, where_out=where_out,
                         events=events)


# ─── Debug trace (CCM_DEBUG_TRACE env var) ───
# When CCM_DEBUG_TRACE is set to a file path, every detection cycle
# emits a JSON line capturing the full DetectionContext, matched
# rule, and resolved state. This gives us one-shot visibility into
# why a given project is in a given state without needing to spin up
# `ccm debug trace` in a second pane — useful when the report is
# "it happened once last week" rather than "it's happening right
# now".
#
# Writing is best-effort (swallows I/O errors) so a broken trace
# file never blocks real detection. The writer uses line-buffered
# append so multi-project scans interleave correctly.
#
# Safety cap: at TRACE_MAX_BYTES the writer silently stops appending
# to prevent a forgotten CCM_DEBUG_TRACE from exhausting disk. One
# sentinel line is written at the threshold so a user returning to
# the log finds the reason writes stopped. The cap is resolved from
# CCM_TRACE_MAX_BYTES (default 100 MB) at module load; tuning it
# requires restarting the tmux server that launches inject-status.
TRACE_MAX_BYTES = int(
    os.environ.get("CCM_TRACE_MAX_BYTES", str(100 * 1024 * 1024))
)


class _NoEvents(Exception):
    """No event-log tail was read for the state."""


def cli_trace_fields(ctx, state, events):
    """The trace's comparison with Claude Code's published status
    (`cli_status_candidate`) as a dict of `cli_*` fields. `events` is
    the `events_out` list `resolve_state_from_context` filled: the
    tail the state was derived from, so both see the same records;
    empty when none was read (event log off, an ignored or unresolved
    window), which leaves a release unobservable. Observation only:
    any failure is reported as `unobservable` and never reaches
    detection."""
    def load_events():
        # An empty tail is also what the reader returns when the log
        # cannot be read, so it is no evidence either way.
        if not events or not events[0]:
            raise _NoEvents
        return events[0]

    try:
        candidate, reason, evidence = cli_status_candidate(
            state, ctx, load_events)
    except _NoEvents:
        candidate, reason, evidence = state, "unobservable:no-events", {}
    except Exception:  # a trace must never break detection
        candidate, reason, evidence = state, "unobservable", {}
    fields = {
        "cli_status": ctx.cli_status,
        "cli_status_ms": ctx.cli_status_ms,
        "cli_identity": ctx.cli_identity,
        "cli_pane": ctx.cli_pane,
        "cli_candidate": candidate,
        "cli_reason": reason,
    }
    fields.update({f"cli_{k}": v for k, v in evidence.items()})
    return fields


def _trace_scan(win_target, ctx, rule, state, event_log_state=None,
                events=None, bg_shown=False):
    """Append one JSON record per detection cycle when CCM_DEBUG_TRACE
    is set. Records include every DetectionContext field plus the
    rule name and resolved state. Failure to open/write the trace
    file is silently ignored — this path must never break detection.

    When the event-log path is active (CCM_USE_EVENT_LOG), the
    derived state is included as `event_log_state` alongside the
    legacy rule result. A `diff=true` field flags rows where the
    two disagree, so `jq -c 'select(.diff)'` isolates the interesting
    scans during observation.

    `CCM_TRACE_ONLY_DIFF=1` (any truthy value) restricts writes to
    rows where the legacy and event-log derivations disagree. Lets
    long-running traces sit on a busy multi-project tmux without
    hitting the size cap — the file only grows when a diff actually
    shows up. Has no effect when the event-log path is disabled
    (nothing to diff against, so the file would stay empty).

    Above `TRACE_MAX_BYTES` the writer emits a single sentinel line
    (so the reason for the gap is visible in the log) and stops
    appending. The stat + writes stay best-effort; a missing file
    or permission error is swallowed.
    """
    path = os.environ.get("CCM_DEBUG_TRACE")
    if not path:
        return
    only_diff = os.environ.get(
        "CCM_TRACE_ONLY_DIFF", ""
    ).strip().lower() in ("1", "true", "yes", "on")
    if only_diff and (event_log_state is None or event_log_state == state):
        # No disagreement to record. Skip before any stat/write I/O
        # so the hot path stays cheap on quiet scans.
        return
    try:
        size = -1
        try:
            size = os.path.getsize(path)
        except OSError:
            # File does not exist yet — treat as size 0 and proceed.
            size = 0
        if size >= TRACE_MAX_BYTES:
            # Write one sentinel line for the user then stop. Once the
            # sentinel itself is past the cap we no longer need to
            # write anything — the next append would just grow the
            # file past the cap again. Use a size delta check (any
            # bytes past the cap) so the sentinel is emitted exactly
            # once per process.
            if size < TRACE_MAX_BYTES + 200:
                try:
                    with open(path, "a", encoding="utf-8") as f:
                        f.write(json.dumps({
                            "t": ctx.now,
                            "event": "trace_cap_reached",
                            "cap_bytes": TRACE_MAX_BYTES,
                            "note": "writes suspended; unset CCM_DEBUG_TRACE or set CCM_TRACE_MAX_BYTES higher",
                        }) + "\n")
                except OSError:
                    pass
            return
        record = {
            "t": ctx.now,
            "target": win_target,
            "raw": ctx.raw,
            "prev": ctx.prev_state,
            "hook_state": ctx.hook_state,
            "hook_age": ctx.hook_age,
            "jsonl_age": ctx.jsonl_age,
            "jsonl_stop": ctx.jsonl_last_stop_reason,
            "jsonl_interrupt_age": ctx.jsonl_interrupt_age,
            "jsonl_queue_op": ctx.jsonl_queue_op,
            "jsonl_queue_ts": ctx.jsonl_queue_ts,
            "claude_pid_age": ctx.claude_pid_age,
            "session_id": ctx.session_id,
            "session_unresolved": ctx.session_unresolved,
            "unresolved_idle_since": ctx.unresolved_idle_since,
            "unresolved_idle_seconds": ctx.unresolved_idle_seconds,
            "unresolved_idle_max_gap": ctx.unresolved_idle_max_gap,
            "agent_ts": ctx.agent_ts,
            "agent_permit_ts": ctx.agent_permit_ts,
            "background_work": ctx.background_work,
            "bg_shown": bg_shown,
            "rule": rule.name,
            "phase": rule.phase,
            "state": state,
            "action": rule.action.value,
        }
        if event_log_state is not None:
            record["event_log_state"] = event_log_state
            if event_log_state != state:
                record["diff"] = True
        record.update(cli_trace_fields(ctx, state, events))
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass
