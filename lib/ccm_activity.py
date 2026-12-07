"""User-centric activity classification + event-log state derivation.

This module owns the **primary** detection path. It decides what
Claude is *doing* — `AT_REST` / `AWAITING_PERMIT` / `IN_PROGRESS` /
`UNKNOWN` — based on the event log tail (written by the bash
hooks under `hooks/`) plus JSONL stop_reason and process-lifecycle
signals. The activity is then mapped to the user-facing state
(`SHELL` / `IDLE` / `BUSY` / `PERMIT`) by a small decision tree.

The split into two phases (`classify_activity` →
`map_activity_to_state`) is deliberate: activity answers the only
question the user really cares about ("do I need to do something
right now?"), and the mapping layer adds the on-screen overrides
(raw=PERMIT promotes, JSONL tool_use within the long-tool window
keeps BUSY, etc.).

`derive_state_from_events` is the public entry point. It returns
None when no authoritative answer is available (empty event log,
malformed records, unknown event types, `session_end` with a live
pid). The orchestrator treats None as "fall back to the legacy
`ccm_rules.DETECTION_RULES` table".

Phantom-subagent normalisation (`_strip_phantom_subagents`) lives
here too: a trailing run of `subagent` events whose immediate
predecessor is a rest marker (`notify_idle` / `stop` /
`session_end`) is upstream noise — Task tools that fire after the
turn already ended. Stripping them lets the classifier see the
real terminator at the end of the tail.
"""

from ccm_constants import (
    BUSY_HOOK_JSONL_WINDOW,
    BUSY_STALE_RELEASE_SEC,
    JSONL_AFTER_REPLY_SUMMARY,
    JSONL_HOOK_GAP_TOLERANCE,
    JSONL_INTERRUPTED,
    JSONL_USER_PENDING,
    PERMIT_MAX_TIMEOUT,
    TERMINAL_STOP_REASONS,
)


# ─── Event class taxonomy ───
# Event type → state class mapping. Keep in sync with the
# normalised vocabulary emitted by `hooks/lib.sh::ccm_append_event`.
# Adding a new upstream hook event means: pick its normalized name
# at the writer, add it here, and add a parametrized test.
EVENT_CLASS_START = "start"   # → BUSY
EVENT_CLASS_PERMIT = "permit"  # → PERMIT
EVENT_CLASS_PAUSE = "pause"   # → IDLE (terminal) or BUSY (tool_use)
EVENT_CLASS_IDLE = "idle"     # → IDLE (explicit)
EVENT_CLASS_END = "end"       # → SHELL

EVENT_CLASSES = {
    "prompt": EVENT_CLASS_START,
    "pretool": EVENT_CLASS_START,
    "posttool": EVENT_CLASS_START,
    "subagent": EVENT_CLASS_START,
    "compact": EVENT_CLASS_START,
    "stop": EVENT_CLASS_PAUSE,
    # The end of a manual /compact, which can finish without a Stop.
    # Read as the compaction itself, except when the transcript shows
    # nothing after it (`compaction_settled`).
    "compacted": EVENT_CLASS_START,
    "permit_req": EVENT_CLASS_PERMIT,
    "agent_permit": EVENT_CLASS_PERMIT,
    "notify_permit": EVENT_CLASS_PERMIT,
    "notify_idle": EVENT_CLASS_IDLE,
    "session_end": EVENT_CLASS_END,
}


# ─── Activity taxonomy ───
ACTIVITY_AT_REST = "at_rest"
ACTIVITY_AWAITING_PERMIT = "awaiting_permit"
ACTIVITY_IN_PROGRESS = "in_progress"
ACTIVITY_UNKNOWN = "unknown"

_REST_MARKERS = ("notify_idle", "stop", "session_end")


# ─── Time-comparison primitives ───

def _jsonl_fresher_than_event(latest, jsonl_age, now):
    """Return True iff JSONL was updated AFTER the latest event-log
    record. Bare time-comparison primitive — no stop_reason or
    window checks. Callers add their own conditions on top.

    Used by the Esc / hook-silence release paths to reject the
    "fresh prompt right after a previous turn ended" false-positive
    (the JSONL terminal in that case predates the new event).

    Returns False when:
      - jsonl_age is unavailable (-1)
      - the latest event has no parsable timestamp
      - `now` is unavailable (0)
      - the latest event is fresher than (or equal to) JSONL
    """
    if jsonl_age < 0:
        return False
    event_ts = latest.get("ts", 0) if isinstance(latest, dict) else 0
    if not (now > 0 and event_ts > 0):
        return False
    event_age = now - event_ts
    return event_age > jsonl_age


def _terminal_record_age(jsonl_stop_reason, jsonl_age, interrupt_age, raw):
    """Age of the record that ended the turn. For an Esc-interrupted
    turn on an idle screen that is the interrupt note, which
    `jsonl_age` leaves out: a tool result and its PostToolUse hook can
    share a second, and then only the note is later than the hook.
    Anything else on screen keeps the activity's age, as a turn may
    already run that has left no record yet."""
    if (jsonl_stop_reason == JSONL_INTERRUPTED and interrupt_age >= 0
            and raw == "IDLE"):
        return interrupt_age
    return jsonl_age


def _jsonl_terminal_fresher_than_event(latest, jsonl_stop_reason,
                                       jsonl_age, now, interrupt_age=-1,
                                       raw=None):
    """Combines `_jsonl_fresher_than_event` with the terminal
    stop_reason check + the `JSONL_HOOK_GAP_TOLERANCE` window. Used
    by the start-class path, where the window is load-bearing: it is
    what rejects the recap phantom, a brand-new BUSY-class hook whose
    real activity is minutes old."""
    if jsonl_stop_reason not in TERMINAL_STOP_REASONS:
        return False
    age = _terminal_record_age(jsonl_stop_reason, jsonl_age, interrupt_age, raw)
    if age > JSONL_HOOK_GAP_TOLERANCE:
        return False
    return _jsonl_fresher_than_event(latest, age, now)


def _jsonl_terminal_after_event(latest, jsonl_stop_reason, jsonl_age, now):
    """Terminal stop_reason recorded after the latest event, with no
    freshness window. Used by the permit-class release path.

    The permit path asks a different question than the start-class
    path, and the difference is why it must not borrow that path's
    window. There the question is "is this hook genuine, or a recap
    phantom?", which only fresh evidence can answer. Here the question
    is "was the modal that raised this event ever resolved?", and the
    transcript's answer does not expire: a terminal record written
    after the permit event means Claude finished that turn, and it
    still means that ten minutes later.

    Ageing the evidence out would re-raise a PERMIT that was
    definitively resolved, and `ccm send` refuses to type into a
    PERMIT pane.

    Ordering still carries the weight, so a re-raised modal is not
    released: a newer permit event makes the old terminal record older
    than the event, and the check fails. A modal that is genuinely on
    screen cannot be hidden either — it leaves no terminal record while
    it waits, and `raw=PERMIT` from the footer outranks this judgment
    regardless.
    """
    if jsonl_stop_reason not in TERMINAL_STOP_REASONS:
        return False
    return _jsonl_fresher_than_event(latest, jsonl_age, now)


# ─── Event-log normalisation ───

def _strip_phantom_subagents(events_seq):
    """Return events_seq with trailing phantom subagent records
    removed. Subagents at the end of the log are phantom iff the
    immediately-preceding non-subagent event is a rest marker
    (`notify_idle` / `stop` / `session_end`). Mid-conversation
    subagents (preceded by `prompt` / `pretool` / `posttool` /
    etc.) are legitimate Task-tool invocations and stay untouched.

    Pure function; takes and returns a tuple."""
    if not events_seq:
        return events_seq
    i = len(events_seq) - 1
    while i >= 0:
        e = events_seq[i]
        if isinstance(e, dict) and e.get("type") == "subagent":
            i -= 1
            continue
        break
    if i < 0:
        # All-subagent log — no rest marker to test against. Keep
        # as-is; classify_activity's all-subagent guard maps this
        # to UNKNOWN (defer to legacy raw+JSONL).
        return events_seq
    if i == len(events_seq) - 1:
        return events_seq  # no trailing subagents
    pred = events_seq[i]
    pred_t = pred.get("type") if isinstance(pred, dict) else None
    if pred_t in _REST_MARKERS:
        return events_seq[: i + 1]
    return events_seq


# ─── Subagent events ───
# A subagent's hooks fire under the main conversation's session id.
# A background agent keeps running after the main turn has ended, so
# its tool calls say nothing about whether the conversation is the
# user's to answer. The writer keeps them out of the event log, in
# files of their own (`ccm_signals.read_agent_activity` /
# `read_agent_permit`), so a busy agent cannot push the main
# conversation's events out of the tail that is read. The caller
# passes the newest subagent event's time (`agent_ts`) and an open
# subagent permission request's time (`agent_permit_ts`).
#
# Logs written by earlier versions hold `agent` for a subagent's tool
# events and `agent_permit` for its requests; they read the same way.

def _settled_compaction(events, after_reply):
    """The end of a manual compaction when it is the main
    conversation's latest event, past any subagent events after it,
    and the transcript holds nothing after the finished reply before
    it but the compaction's summary; else None. Subagent events after
    it are phantoms then: a real one runs in a turn, whose prompt the
    transcript would show."""
    if after_reply != JSONL_AFTER_REPLY_SUMMARY:
        return None
    events_seq = _main_conversation_events(
        tuple(events) if not isinstance(events, tuple) else events)
    for event in reversed(events_seq):
        kind = event.get("type") if isinstance(event, dict) else None
        if kind != "subagent":
            return event if kind == "compacted" else None
    return None


def compaction_settled(events, after_reply) -> bool:
    """See `_settled_compaction`."""
    return _settled_compaction(events, after_reply) is not None


def _main_conversation_events(events_seq):
    """Return the events that describe the main conversation.

    `agent` events are dropped. An `agent_permit` stays only while no
    `agent` event follows it: a later subagent event means the request
    was answered and the agent went on. The main conversation's own
    permission requests are never cleared by a subagent's events.
    Pure function; takes and returns a tuple."""
    out = []
    answered = False
    for e in reversed(events_seq):
        t = e.get("type") if isinstance(e, dict) else None
        if t == "agent":
            answered = True
            continue
        if t == "agent_permit" and answered:
            continue
        out.append(e)
    return tuple(reversed(out))


def background_work_reported(events, last_stop_bg=0):
    """True when the main conversation's latest Stop reported
    background work still outstanding (the stop event's `bg`: Claude
    Code's count of background tasks, such as a background agent or
    command, plus scheduled crons), and the session has not ended
    since. Claude Code runs a turn when such work finishes, and that
    turn's Stop reports what is left, so the note ends with the work.
    Shown beside an IDLE state as `(bg)` and honoured by auto-exit;
    never used to decide the state.

    Events after that Stop which are not a Stop do not end it: a turn
    the user interrupts (Esc) ends without one, and the work it started
    in the background runs on. While a turn runs the window is not
    IDLE, so the note does not show. When `events` (a tail of the log)
    holds neither a stop nor the session's end, `last_stop_bg`, the
    count the newest Stop reported (`read_stop_background`), decides.

    Subagent hook times are not used: Claude Code also sends a
    SubagentStop after an ordinary turn, and a background agent's
    progress reaches the main conversation as turns of its own."""
    for e in reversed(tuple(events)):
        if not isinstance(e, dict):
            continue
        t = e.get("type")
        if t == "session_end":
            return False
        if t != "stop":
            continue
        bg = e.get("bg")
        return isinstance(bg, int) and not isinstance(bg, bool) and bg > 0
    return (isinstance(last_stop_bg, int) and not isinstance(last_stop_bg, bool)
            and last_stop_bg > 0)


def _agent_request_waiting(events_seq, agent_permit_ts, raw, now):
    """True when a subagent's permission request still waits for an
    answer and is to show as PERMIT on top of whatever the main
    conversation's own state is. The main conversation's events, its
    transcript and its screen do not answer it: a background agent
    waits on its own while the main conversation goes on
    (`ccm_signals.read_agent_permit` says when it is answered). It
    stops counting when the session has ended, and, as a last resort
    for a request whose answer was never reported, once it is older
    than `PERMIT_MAX_TIMEOUT` on an idle screen. Either way the main
    conversation's own state stands as it is, so a stale request
    cannot hide a newer request of the main conversation's.
    Pure function."""
    if not (isinstance(agent_permit_ts, (int, float))
            and not isinstance(agent_permit_ts, bool)
            and agent_permit_ts > 0):
        return False
    for e in reversed(events_seq):
        t = e.get("type") if isinstance(e, dict) else None
        if t in ("agent", "agent_permit"):
            continue
        if t == "session_end":
            return False
        break
    if raw == "IDLE" and now > 0 and now - agent_permit_ts > PERMIT_MAX_TIMEOUT:
        return False
    return True


def classify_activity(events, jsonl_stop_reason, jsonl_age, raw, now,
                      interrupt_age=-1, after_reply=""):
    """Inspect the event-log tail (after phantom-subagent stripping)
    and JSONL signals to decide what Claude is doing right now.
    `interrupt_age` is the Esc-interrupt note's age when the stop
    reason is `JSONL_INTERRUPTED`, else -1. `after_reply` is
    `JSONL_AFTER_REPLY_SUMMARY` when a compaction's summary alone follows
    the transcript's newest, finished reply, else "".
    Returns (activity, evidence_event) where activity is one of the
    `ACTIVITY_*` constants and evidence_event is the event the
    decision was based on (or None for UNKNOWN cases without a
    contributing event)."""
    events_seq = tuple(events) if not isinstance(events, tuple) else events
    if raw == "IDLE":
        settled = _settled_compaction(events_seq, after_reply)
        if settled is not None:
            return ACTIVITY_AT_REST, settled

    events_seq = _main_conversation_events(events_seq)
    events_seq = _strip_phantom_subagents(events_seq)
    if not events_seq:
        return ACTIVITY_UNKNOWN, None

    # All-subagent log: no prompt / pretool / stop context at all.
    # A real SubagentStart always happens inside a turn, and a turn
    # (with healthy hooks) logs its prompt/pretool first — so a log
    # consisting ONLY of subagent events is either a phantom
    # SubagentStart fired outside any turn (at the recap
    # moment when the user returns to an idle session) or a session
    # whose hooks went silent mid-turn (#16047-class), which makes
    # the event log untrustworthy either way. Defer to legacy
    # (raw + JSONL): real subagent work still surfaces as BUSY via
    # the spinner/process-tree raw signal or fresh JSONL tool_use.
    if all(isinstance(e, dict) and e.get("type") == "subagent"
           for e in events_seq):
        return ACTIVITY_UNKNOWN, events_seq[-1]

    latest = events_seq[-1]
    t = latest.get("type") if isinstance(latest, dict) else None
    if not t:
        return ACTIVITY_UNKNOWN, None
    klass = EVENT_CLASSES.get(t)
    if klass is None:
        # Unknown upstream event type — let legacy decide.
        return ACTIVITY_UNKNOWN, latest

    if klass == EVENT_CLASS_END:
        # session_end with live pid: brief transient between
        # SessionEnd hook and the new session's first event. The
        # process tree (raw) is authoritative; defer.
        return ACTIVITY_UNKNOWN, latest

    if klass == EVENT_CLASS_IDLE:
        return ACTIVITY_AT_REST, latest

    if klass == EVENT_CLASS_PAUSE:
        # `stop` event. Terminal stop_reason → turn truly ended,
        # at rest. Other values start conservatively in progress;
        # the mapping layer can age out ambiguous evidence on an
        # idle screen, while preserving known tool work.
        if jsonl_stop_reason in TERMINAL_STOP_REASONS:
            return ACTIVITY_AT_REST, latest
        return ACTIVITY_IN_PROGRESS, latest

    if klass == EVENT_CLASS_PERMIT:
        # Permit event raised. If JSONL shows the response actually
        # ended with a terminal stop_reason fresher than the permit
        # event, the modal was Esc-dismissed cleanly and Claude
        # wrote a final assistant record — at rest.
        if _jsonl_terminal_after_event(
                latest, jsonl_stop_reason, jsonl_age, now):
            return ACTIVITY_AT_REST, latest
        # Auto-approved-tool promotion — only on POSITIVE evidence
        # of activity. The promotion keeps the dashboard honest
        # during the gap between "user accepts modal" and "next
        # PreToolUse hook fires" (which can be MINUTES on a long
        # tool, since Claude Code does not re-fire PreToolUse after
        # approval). Two disjoint sub-cases qualify:
        #
        # 1. raw=BUSY — capture-pane sees Claude actively working:
        #    an active-work spinner (`… (elapsed · arrow Nk tokens)`)
        #    is on screen, or children are running with no prompt
        #    visible. This is DIRECT evidence and does NOT need JSONL
        #    corroboration — a permission wait shows no spinner
        #    (Claude has stopped generating to ask) and its options
        #    make raw PERMIT or IDLE, never BUSY. Gating this behind
        #    `jsonl_stop_reason == "tool_use"` would hide a real
        #    BUSY as PERMIT whenever the JSONL signal is absent —
        #    notably a background subagent's WebFetch, whose tool_use
        #    lands in the SUBAGENT's JSONL, not the main session's.
        if raw == "BUSY":
            return ACTIVITY_IN_PROGRESS, latest
        #
        # 2. raw=IDLE (queued-input box / menu selector visible) but
        #    JSONL is STRICTLY FRESHER than the permit event — a new
        #    tool_use record landed after the permit was raised,
        #    proving the tool dispatched post-accept. Requiring the
        #    JSONL to be fresher than the event is what keeps the
        #    interactive-menu case as PERMIT: a menu's latest
        #    tool_use predates the menu event, so it does not promote,
        #    and the user's whole reading time correctly reads as
        #    "your selection is needed" rather than false BUSY.
        if (jsonl_stop_reason == "tool_use"
                and 0 <= jsonl_age <= BUSY_HOOK_JSONL_WINDOW
                and raw == "IDLE"):
            event_ts = latest.get("ts", 0) if isinstance(latest, dict) else 0
            event_age = (now - event_ts) if (now > 0 and event_ts > 0) else -1
            if event_age >= 0 and jsonl_age < event_age:
                return ACTIVITY_IN_PROGRESS, latest
        return ACTIVITY_AWAITING_PERMIT, latest

    if klass == EVENT_CLASS_START:
        # prompt / pretool / posttool / compact / non-phantom
        # subagent. Esc-interrupt path: a terminal JSONL stop_reason
        # newer than the start event proves the response ended
        # even though no Stop hook fired (Esc bypasses Stop, or
        # hooks went silent under #16047-class regressions).
        if (raw != "PERMIT" and _jsonl_terminal_fresher_than_event(
                latest, jsonl_stop_reason, jsonl_age, now, interrupt_age, raw)):
            return ACTIVITY_AT_REST, latest
        # Combined-stale: latest start event AND JSONL both stale
        # past the long-tool window — the session has effectively
        # abandoned the in-progress claim. Let legacy decide.
        if raw != "PERMIT":
            event_ts = latest.get("ts", 0) if isinstance(latest, dict) else 0
            if (now > 0 and event_ts > 0
                    and now - event_ts > BUSY_HOOK_JSONL_WINDOW
                    and 0 <= jsonl_age
                    and jsonl_age > BUSY_HOOK_JSONL_WINDOW):
                return ACTIVITY_UNKNOWN, latest
        return ACTIVITY_IN_PROGRESS, latest

    # Defensive: a new EVENT_CLASS_* added to the vocabulary but
    # not handled here surfaces as legacy fallback rather than a
    # hard error.
    return ACTIVITY_UNKNOWN, latest


# ─── Activity → state mapping ───

def map_activity_to_state(activity, raw, jsonl_stop_reason, jsonl_age,
                          event_type=None, event_age=-1, agent_age=-1):
    """Map (activity, raw observation, JSONL signals) to a definite
    state, or None to defer to legacy detection.

    Ordering invariant: activity decides whether derive commits at
    all, then raw=PERMIT (capture-pane authority for "modal on
    screen") promotes a committed non-PERMIT candidate to PERMIT.
    UNKNOWN activity returns None even when raw=PERMIT — the rule
    "no event-log signal → legacy fallback" is preserved end-to-end
    so any future legacy-only logic (e.g. raw_permit_passthrough)
    keeps working consistently.

    event_type: the `type` of the latest event that produced the
    activity, when known. The stale-BUSY release below applies
    to START-class origins and ambiguous Stop evidence. A
    BUSY promoted from a permit event (an auto-approved tool whose
    run may legitimately take minutes) must NOT be cut by the short
    release window; it keeps the long-tool semantics of the permit
    promotion itself. None (direct callers) keeps the release
    enabled.

    agent_age: seconds since a subagent last acted, or -1. Used only
    when the transcript is unreadable and the main conversation is in
    the middle of a call: the subagent's work under that call keeps
    it fresh, as the transcript age would."""
    candidate = None

    if activity == ACTIVITY_AT_REST:
        candidate = "IDLE"
    elif activity == ACTIVITY_IN_PROGRESS:
        candidate = "BUSY"
    elif activity == ACTIVITY_AWAITING_PERMIT:
        # Permit modal raised AND not auto-resolved by a fresher
        # JSONL signal — `classify_activity` already promoted the
        # auto-approved-tool case to `IN_PROGRESS` and the
        # Esc-dismissed-clean case to `AT_REST`, so anything still
        # awaiting permit is just PERMIT. raw=PERMIT (modal still
        # on screen) is handled by the override below.
        candidate = "PERMIT"
    # ACTIVITY_UNKNOWN: candidate stays None.

    if candidate is None:
        return None

    # Stale-event-log vs idle screen (BUSY only). When the pane shows a
    # genuinely idle prompt — raw=IDLE means the `❯` composer is visible
    # with NO active-work spinner — yet the event log resolves to BUSY,
    # and the JSONL has recorded no real activity for longer than the
    # release window, the event log is stale and must not override the
    # screen. A genuinely working session almost always shows a spinner
    # (raw=BUSY), so raw=IDLE + a BUSY candidate + a frozen JSONL
    # means the in-progress claim is stale: a turn that ended without a Stop event
    # (hook silence, so a start event stays "latest" forever), or a
    # recap-moment phantom SubagentStart fired when the user returned to
    # an idle session. Defer to legacy,
    # which reads raw=IDLE → IDLE.
    #
    # PERMIT gets the same treatment, bounded by PERMIT_MAX_TIMEOUT.
    # A displayed choice menu does not reach this guard: its footer
    # `Enter to select · ↑/↓ to navigate · n to add notes · Esc to
    # cancel` matches `PATTERN_PERMIT_FOOTER` through its structural
    # `Enter to \S… · …Esc to \w+` branch, so it yields raw=PERMIT and
    # the `raw == "PERMIT"` override below re-commits it.
    #
    # What the guard releases is therefore only a permission that WAS
    # resolved (typically Esc'd, which fires no Stop hook and writes no
    # further assistant record, so a permit-class event stays "latest"
    # indefinitely) leaving an idle screen.
    #
    # Long-tool cases stay intact for both candidates: they carry
    # FRESH JSONL (tool_use within minutes), well inside the window.
    #
    # The BUSY window is BUSY_STALE_RELEASE_SEC (default 60s). It is a
    # FLICKER-PREVENTION window, not an estimate of the longest silent
    # tool: the actual safety net against killing a working session is
    # on the auto-exit side (IDLE_EXIT_TIMEOUT requires 600s of
    # sustained IDLE). A turn that ended with no terminal evidence
    # releases when raw is IDLE now and the activity age (JSONL, or the
    # event when the JSONL is unreadable) is past the window.
    # The release covers START-class origins and ambiguous Stop evidence: a BUSY
    # promoted from a permit event (auto-approved tool) can run for
    # minutes legitimately, so it is exempt from the short window and
    # keeps the promotion's own long-tool semantics.
    stale_window = (BUSY_STALE_RELEASE_SEC if candidate == "BUSY"
                    else PERMIT_MAX_TIMEOUT)
    busy_release_eligible = (
        candidate == "BUSY"
        and (event_type is None
             or EVENT_CLASSES.get(event_type) == EVENT_CLASS_START
             or (event_type == "stop"
                 and jsonl_stop_reason not in ("tool_use", JSONL_USER_PENDING)
                 and event_age > BUSY_STALE_RELEASE_SEC)))
    # An ambiguous Stop must itself be old, even if the latest readable
    # transcript record predates it. Known tool work stays protected.
    # With no readable JSONL the age the guard compares is -1, which
    # is never past the window, so a session whose transcript ccm
    # cannot find (missing file, a slug rule that drifted, a session
    # too new to have one) would stay BUSY with no release path, and
    # legacy is never consulted once a state is returned here. The
    # event's own age answers the same question the JSONL age was
    # asked: has the screen been idle long enough to trust.
    aging_age = jsonl_age
    # A subagent's request says nothing about the main transcript,
    # which has usually been quiet since the main turn ended; its own
    # age is the clock.
    if event_type == "agent_permit":
        aging_age = event_age
    if aging_age is None or aging_age < 0:
        aging_age = event_age if event_age is not None and event_age >= 0 else None
        if (candidate == "BUSY" and agent_age is not None and agent_age >= 0
                and (aging_age is None or agent_age < aging_age)):
            aging_age = agent_age
    if ((candidate == "PERMIT" or busy_release_eligible)
            and raw == "IDLE"
            and aging_age is not None
            and aging_age > stale_window):
        return None

    # Capture-pane authority. raw=PERMIT (modal physically rendered)
    # promotes a non-PERMIT candidate to PERMIT — the modal could
    # have appeared after the latest event landed, or the
    # PermissionRequest hook could have failed silently
    # (anthropics/claude-code#16047 class).
    if raw == "PERMIT" and candidate != "PERMIT":
        return "PERMIT"
    return candidate


# ─── Public entry point ───

def derive_state_from_events(events, jsonl_stop_reason,
                             pid_present, claude_pid_age, raw=None,
                             jsonl_age=-1, now=0, agent_ts=0,
                             agent_permit_ts=0, interrupt_age=-1,
                             after_reply=""):
    """Pure function: resolve state from event-log tail + JSONL + pid.

    Arguments:
        events: iterable of {"ts": int, "type": str} dicts, newest last.
            Empty iterable means "no event log for this project yet".
        jsonl_stop_reason: string or None. The stop_reason of the most
            recent assistant record in the JSONL tail.
        pid_present: bool. True iff a `claude` process currently runs
            for this project's window.
        claude_pid_age: int. Seconds since the `claude` process
            started, or -1 if unknown. Used to suppress the
            false-IDLE that would otherwise apply during MCP-loading
            startup with no events recorded yet.
        raw: optional capture-pane classification ("IDLE" / "BUSY" /
            "PERMIT" / "SHELL" / "DOWN"). When `raw=="PERMIT"` the
            function returns "PERMIT" regardless of event-log
            content — the pane footer match is the authoritative
            signal for modal-blocked panes.
        jsonl_age: optional. Seconds since the most recent JSONL
            real-activity record, or -1 if unavailable.
        agent_ts: optional. Time of the newest subagent event, or 0.
        agent_permit_ts: optional. Time of the newest subagent
            permission request still waiting, or 0. While it counts
            (`_agent_request_waiting`) the result is PERMIT.
        interrupt_age: optional. Seconds since the Esc-interrupt note
            when `jsonl_stop_reason` is `JSONL_INTERRUPTED`, else -1.
        after_reply: optional. `JSONL_AFTER_REPLY_SUMMARY` when a
            compaction's summary alone follows the transcript's newest,
            finished reply, else "".

    Returns one of: "SHELL", "PERMIT", "BUSY", "IDLE", or None.
    None means "no authoritative answer" — the caller should commit
    the legacy state instead.
    """
    if not pid_present:
        return "SHELL"

    events_seq = tuple(events) if not isinstance(events, tuple) else events

    activity, evidence = classify_activity(
        events_seq, jsonl_stop_reason, jsonl_age, raw, now,
        interrupt_age=interrupt_age, after_reply=after_reply,
    )
    event_type = (evidence.get("type")
                  if isinstance(evidence, dict) else None)
    # Age of the newest event, so the aging guard has a clock even
    # when the transcript is unreadable (see map_activity_to_state).
    evidence_ts = evidence.get("ts", 0) if isinstance(evidence, dict) else 0
    event_age = (now - evidence_ts) if (now > 0 and evidence_ts > 0) else -1
    agent_age = -1
    if now > 0 and isinstance(agent_ts, (int, float)) and agent_ts > 0:
        agent_age = now - agent_ts
    state = map_activity_to_state(
        activity, raw, jsonl_stop_reason, jsonl_age,
        event_type=event_type, event_age=event_age, agent_age=agent_age,
    )
    # A subagent's waiting request is shown on top of the main
    # conversation's state, which is decided above without it.
    if _agent_request_waiting(events_seq, agent_permit_ts, raw, now):
        return "PERMIT"
    return state


# ─── Claude Code's own published activity (observed only) ───
# The interactive CLI publishes its activity in its session registry
# record (`ccm_agentview.cli_session_status`). Nothing decides the
# state from it yet: the trace shows, beside the resolved state, what
# that state would become if the published activity were used, so
# the two can be compared on real sessions first.

CLI_STATUS_STATES = {"busy": "BUSY", "waiting": "PERMIT", "idle": "IDLE"}


def cli_status_candidate(state, ctx, load_events):
    """Return (candidate_state, reason, evidence) for the trace.

    `state` is the resolved state and `ctx` the DetectionContext it
    came from. `load_events` returns the session's event-log tail; it
    is called only when a release is weighed. `evidence` holds what
    the reason was decided on, for checking it afterwards. The
    candidate differs from `state` in two cases only:

    - "release": BUSY becomes IDLE when the record says idle, the
      screen reads IDLE, and the idle was published in a later second
      than every sign of work: the latest main-conversation event, the
      hook signal, and the transcript's latest activity (its own
      time, `jsonl_activity_ts`; a transcript with an age but no such
      time is not weighed and refuses). A tie is unknown, so it does
      not release.
    - "hold": IDLE becomes BUSY when the record says busy and the
      screen shows a work clock that changed since the previous pass
      stored one. A busy record alone does not hold: the main
      conversation also reads busy while it only waits for a
      background agent.

    Any other reason names why the candidate stayed `state`.
    """
    if ctx.cli_identity != "ok":
        return state, f"identity:{ctx.cli_identity}", {}
    published = CLI_STATUS_STATES.get(ctx.cli_status)
    if published is None:
        return state, f"unknown:{ctx.cli_status or '-'}", {}
    if published == state:
        return state, "agree", {}
    if state == "BUSY" and published == "IDLE":
        if ctx.raw != "IDLE":
            return state, "release-refused:raw", {}
        since = ctx.cli_status_ms // 1000
        if since <= 0:
            return state, "release-refused:no-time", {}
        work = [(ctx.hook_ts, "hook")]
        if ctx.jsonl_activity_ts > 0:
            work.append((ctx.jsonl_activity_ts, "jsonl"))
        elif ctx.jsonl_age >= 0:
            return state, "release-refused:jsonl-time", {}
        for event in _main_conversation_events(tuple(load_events() or ())):
            kind = event.get("type") if isinstance(event, dict) else None
            ts = event.get("ts") if kind else None
            if kind != "agent_permit" and type(ts) is int:
                work.append((ts, kind))
        latest, source = max(work)
        evidence = {"work_ts": latest, "work_from": source}
        if since == latest:
            return state, "release-refused:same-second", evidence
        if since < latest:
            return state, "release-refused:newer-work", evidence
        return "IDLE", "release", evidence
    if state == "IDLE" and published == "BUSY":
        previous = ctx.prev_work_clock[0] if ctx.prev_work_clock else None
        clock = ("none" if not ctx.work_clock
                 else "no-baseline" if previous is None
                 else "same" if ctx.work_clock == previous
                 else "changed")
        if clock != "changed":
            return state, "hold-refused:no-progress", {"clock": clock}
        if ctx.raw != "BUSY":
            return state, "hold-refused:raw", {"clock": clock}
        return "BUSY", "hold", {"clock": clock}
    return state, f"differs:{ctx.cli_status}", {}
