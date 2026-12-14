"""ccm hook signal + event log readers.

Bash hooks under `hooks/` write four kinds of artefact for ccm's
detection pipeline to consume:

  - **Signal file** — `$HOOK_DIR/<sessionId>` — single-line
    "<unix_ts> <STATE> [detail]" written by the BUSY / PERMIT
    hooks; deleted by Stop / idle_prompt. `read_hook_signal` parses
    it.
  - **Event log** — `$HOOK_DIR/<sessionId>.events.jsonl` —
    append-only JSONL `{"ts": int, "type": str}` per hook
    invocation. `read_events_tail` returns the most recent N
    records as the input to `derive_state_from_events`.
  - **Subagent files** — `$HOOK_DIR/<sessionId>.agent-activity`
    (the time of a subagent's newest hook event) and one
    `.agent-permit.<agentId>` per subagent with a permission request
    waiting (its signal line). A subagent's events stay out of the
    event log and the signal file, which describe the main
    conversation. `read_agent_activity` / `read_agent_permit` return
    them; `read_hook_signal` reports a waiting subagent request as
    PERMIT.
  - **Pending sentinel** — `$HOOK_DIR/<sessionId>.pending` —
    write-only sentinel for the multi-turn Stop grace-period; ccm
    only deletes it as part of project cleanup.
  - **Notify marker** — `$CCM_NOTIFY_MARKER_DIR/<md5(cwd)>` —
    "<unix_ts> <STATE>" written by `_ccm_instant_notify` when a
    hook-driven desktop notification fires. Read by inject_status
    polling so the Python side does not duplicate a notification
    the bash hook already sent.

`session_id` resolution: hook artefacts are keyed on Claude Code's
session UUID (stable for the session's lifetime, distinct across
sessions). `_session_id_from_tmux` reads the cached
`@ccm_session_id` tmux window option populated by the slow
detection path; the live pid → sessionId chain
(`pane → claude pid → ~/.claude/sessions/<pid>.json`) lives in
`ccm_jsonl::read_session_info` and is invoked from
`ccm_detection::build_detection_context`.

`cleanup_project_runtime_files` is the project-wide unlinker
called from `cmd_unregister` / `cmd_remove` / `cmd_reset`. It
targets the session's hook artefacts by the session id the caller
read from the window itself, plus the cwd-keyed caches (notify
marker, git, port) in one place, so project deletion leaves no
runtime trace behind.

Cross-module discipline: `ccm_core` is imported for late-bound
access to `tmux_cmd` / `md5_hash` / runtime directory constants,
keeping test mocks routed via `ccm_core` reachable.
"""

import json
import os
import re
import time
from collections import OrderedDict
from typing import Optional, Tuple

import ccm_approval
import ccm_core  # late-bound for tmux_cmd / md5_hash / CCM_HOOK_DIR / etc.


# ─── Project-dir resolution ───

def _resolve_project_dir(project_dir):
    """Expand and resolve a project directory path."""
    expanded = os.path.expanduser(project_dir)
    try:
        expanded = os.path.realpath(expanded)
    except OSError:
        pass
    return expanded


# ─── Hook signal ───
# Signal file format: "<unix_timestamp> <STATE> [extra_fields...]"
# - Fields are space-separated; first two are required
# - STATE: one of BUSY, PERMIT (Stop hook deletes the file instead of writing)
# - Extra fields are reserved for future use and ignored by current code
# Written by: hooks/on-prompt-submit.sh, hooks/on-pre-tool-use.sh,
#             hooks/on-notification.sh (PERMIT only)
# Deleted by: hooks/on-stop.sh, hooks/on-notification.sh (idle_prompt)

VALID_HOOK_STATES = {"BUSY", "PERMIT", "SHELL"}

_CCM_SESSION_ID_OPTION = "@ccm_session_id"


def _session_id_from_tmux(project_dir: str) -> Optional[str]:
    """Look up the cached session_id for a project window via the
    `@ccm_session_id` tmux option. Returns None when no window
    matches (project removed) or no slow-path scan has populated
    the cache yet."""
    if not project_dir:
        return None
    expanded = _resolve_project_dir(project_dir)
    raw = ccm_core.tmux_cmd(
        "list-windows", "-a", "-F",
        "#{@ccm_dir}\t#{" + _CCM_SESSION_ID_OPTION + "}",
    )
    if not raw:
        return None
    for line in raw.split("\n"):
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        d, sid = parts[0], parts[1]
        if not d:
            continue
        if _resolve_project_dir(d) == expanded:
            return sid or None
    return None


def _hook_signal_path(project_dir, session_id: Optional[str] = None):
    """Get the hook signal file path for a project window.

    `session_id` semantics:
      - non-empty string → use directly (caller resolved it).
      - ``""``           → caller authoritatively reports "no session";
                            return None without any tmux lookup.
      - ``None``         → caller did not resolve; fall back to the
                            cached `@ccm_session_id` tmux option.
    Returns None whenever no session_id is known — callers must treat
    that as "no signal available" rather than reading a default path.
    """
    if session_id is None:
        session_id = _session_id_from_tmux(project_dir)
    if not ccm_core.is_safe_session_id(session_id):
        return None
    return os.path.join(ccm_core.CCM_HOOK_DIR, session_id)


def _read_main_signal(project_dir, session_id: Optional[str] = None):
    """The main conversation's own signal file as `(timestamp, state,
    detail)` or None, and the session id it was resolved under, which
    is None when no session is known."""
    hook_file = _hook_signal_path(project_dir, session_id=session_id)
    if not hook_file:
        return None, None
    if session_id is None:
        session_id = os.path.basename(hook_file)
    signal = None
    try:
        with open(hook_file, encoding="utf-8") as f:
            content = f.read().strip()
        parts = content.split(None, 2)  # split into at most 3 parts
        if len(parts) >= 2 and parts[1] in VALID_HOOK_STATES:
            detail = parts[2] if len(parts) >= 3 else ""
            signal = (int(parts[0]), parts[1], detail)
    except (OSError, ValueError):
        pass
    return signal, session_id


def read_hook_signal(project_dir, session_id: Optional[str] = None):
    """Read hook signal file. Returns (timestamp, state, detail) or None.
    Detail is optional extra info (e.g., tool name for PERMIT).

    Caller may pass `session_id` directly (slow path, after resolving
    via pid chain). Otherwise resolved via the `@ccm_session_id`
    tmux option set by the most recent slow path. Returns None when
    no session_id is yet known for this project — fresh sessions
    before the first hook fire fall through to legacy detection.

    A subagent's waiting permission request (`read_agent_permit`) is
    returned as PERMIT unless the main conversation's own signal is a
    PERMIT.
    """
    signal, session_id = _read_main_signal(project_dir, session_id)
    if session_id is None:
        return None
    # A subagent's request waiting for an answer is the user's to
    # act on whatever the main conversation is doing: a background
    # agent's request is not answered by the main conversation moving
    # on. The main conversation's own PERMIT keeps its detail.
    agent = read_agent_permit(project_dir, session_id=session_id)
    if agent is not None and (signal is None or signal[1] != "PERMIT"):
        return agent[0], "PERMIT", agent[1]
    return signal


def permit_is_subagent_only(project_dir, session_id: Optional[str] = None) -> bool:
    """True when a subagent's request waiting for an answer is the
    only PERMIT the hooks report: the main conversation's own signal
    is not a PERMIT. Its input box is then the main conversation's,
    free or busy as its screen says, so a message to it is gated on
    that screen rather than refused as if a dialog covered it. The
    screen is still read before typing: a dialog on it is a PERMIT
    whatever this says."""
    if not project_dir:
        return False
    signal, session_id = _read_main_signal(project_dir, session_id)
    if session_id is None or (signal is not None and signal[1] == "PERMIT"):
        return False
    return read_agent_permit(project_dir, session_id=session_id) is not None


_APPROVAL_DIR = (0.0, "")


def approval_dir() -> str:
    """The `@ccm-approval-dir` value, or "" when unset, for callers
    that have not read it with the window list. Read at most once a
    second."""
    global _APPROVAL_DIR
    at, value = _APPROVAL_DIR
    now = time.monotonic()
    if not at or now - at >= 1.0:
        value = (ccm_core.tmux_cmd(
            "show-option", "-gqv", ccm_approval.APPROVAL_DIR_OPTION) or "").strip()
        _APPROVAL_DIR = (now, value)
    return value


def approval_dir_checked():
    """The `@ccm-approval-dir` value read now, "" when unset, or None
    when tmux could not be asked: for a caller that must not take a
    failed read for "unset"."""
    value = ccm_core.tmux_query(
        "show-option", "-gqv", ccm_approval.APPROVAL_DIR_OPTION)
    return None if value is None else value.strip()


def main_signal_state(project_dir, session_id: str) -> str:
    """The state of the main conversation's own signal for
    `session_id` (`SHELL` once its `SessionEnd` has run), or ""."""
    if not project_dir or not session_id:
        return ""
    signal, _sid = _read_main_signal(project_dir, session_id)
    return signal[1] if signal is not None else ""


# ─── Notify marker ───
# Per-project marker `$CCM_NOTIFY_MARKER_DIR/<md5(cwd)>` written by
# `hooks/lib.sh::_ccm_instant_notify` when the bash hook fires a
# desktop notification. inject_status polling reads this to suppress
# a duplicate Python-side notification within the dedup window.
# Per-project scoping (vs a global marker) is required so project A's
# completion does not silently suppress project B's notification.

def read_project_notify_marker(project_dir):
    """Read the per-project instant-notify marker. Returns
    `(timestamp, state)` or None if missing/unparseable."""
    if not project_dir:
        return None
    expanded = _resolve_project_dir(project_dir)
    marker_path = os.path.join(
        ccm_core.CCM_NOTIFY_MARKER_DIR, ccm_core.md5_hash(expanded)
    )
    try:
        with open(marker_path, encoding="utf-8") as f:
            content = f.read().strip()
    except OSError:
        return None
    parts = content.split(None, 1)
    if len(parts) < 2:
        return None
    try:
        return (int(parts[0]), parts[1])
    except (ValueError, TypeError):
        return None


# ─── Event log reader ───
# The per-session event log is written by
# `hooks/lib.sh::ccm_append_event` as append-only JSONL at
# `$HOOK_DIR/<sessionId>.events.jsonl`. Each record is
# `{"ts": unix_seconds, "type": <normalized_type>}` plus an optional
# `"mode"` (the payload's `permission_mode`, sanitized bash-side),
# one per hook invocation. State is derived as a pure function of
# the event tail by `derive_state_from_events`, which keys on
# "type" only — extra fields are opaque to detection; this reader
# is the input side.
#
# The reader uses the same tail-read + bounded-cache pattern as
# `_parse_jsonl_tail` so per-cycle overhead is ~0 on cache hit and a
# single 8 KB seek + JSON parse on miss. The cache key is
# (mtime_int, size) which is guaranteed to invalidate on any append
# because the file is monotonically growing.

EVENTS_TAIL_BYTES = 8192       # ~200 events at typical line length
EVENTS_TAIL_MAX_LINES = 200    # parse cap per cycle
EVENTS_CACHE_MAX = 128
_events_cache: "OrderedDict[str, Tuple[Tuple[int, int], Tuple[dict, ...]]]" = OrderedDict()


def _events_log_path(project_dir: str,
                     session_id: Optional[str] = None) -> Optional[str]:
    """Return the absolute path of a project's event log file.

    Keyed on Claude Code's session_id (UUID per session, stable for
    the session's lifetime). `session_id` semantics match
    `_hook_signal_path`: non-empty → use, ``""`` → "no session"
    (skip tmux lookup), ``None`` → fall back to cached tmux option.
    Returns None whenever no session_id is known.
    """
    if session_id is None:
        session_id = _session_id_from_tmux(project_dir)
    if not ccm_core.is_safe_session_id(session_id):
        return None
    return os.path.join(ccm_core.CCM_HOOK_DIR, session_id + ".events.jsonl")


def _cache_events(path: str, key: Tuple[int, int],
                  value: Tuple[dict, ...]) -> None:
    _events_cache[path] = (key, value)
    _events_cache.move_to_end(path)
    while len(_events_cache) > EVENTS_CACHE_MAX:
        _events_cache.popitem(last=False)


def read_events_tail(project_dir: str, limit: int = 20,
                     session_id: Optional[str] = None) -> Tuple[dict, ...]:
    """Return the last `limit` events from a project's event log.

    Each event is a dict `{"ts": int, "type": str}`. Malformed lines
    are silently skipped. Returns an empty tuple when no log exists
    for the project (hook not installed, no event yet written, or
    session_id not yet resolved).

    Caller may pass `session_id` directly (slow path) or rely on the
    `@ccm_session_id` tmux option set by the most recent slow path.

    Why a tuple rather than a list: the result is cached and must be
    immutable against accidental caller mutation.

    Tail strategy: read the last EVENTS_TAIL_BYTES (8 KB) of the file
    and parse forward, then slice the most recent `limit`. An
    append-only log grows monotonically so the tail always contains
    the most recent events even if the file exceeds the tail window.
    """
    if not project_dir:
        return ()
    path = _events_log_path(project_dir, session_id=session_id)
    if not path:
        return ()
    try:
        st = os.stat(path)
    except OSError:
        return ()
    size = st.st_size
    mtime = int(st.st_mtime)
    key = (mtime, size)
    cached = _events_cache.get(path)
    if cached is not None and cached[0] == key:
        _events_cache.move_to_end(path)
        events = cached[1]
        return events[-limit:] if limit and len(events) > limit else events

    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            actual_size = f.tell()
            f.seek(max(0, actual_size - EVENTS_TAIL_BYTES))
            tail_bytes = f.read()
    except OSError:
        _cache_events(path, key, ())
        return ()

    tail = tail_bytes.decode("utf-8", errors="ignore")
    lines = tail.split("\n")
    # Drop the leading partial line if we read mid-file.
    if size > EVENTS_TAIL_BYTES and len(lines) > 1:
        lines = lines[1:]

    # Walk newest-first so the EVENTS_TAIL_MAX_LINES parse cap keeps
    # the most recent records rather than dropping them. Final list
    # is reversed back to chronological order for callers.
    events_newest_first: list = []
    for line in reversed(lines):
        if len(events_newest_first) >= EVENTS_TAIL_MAX_LINES:
            break
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(rec, dict):
            continue
        t = rec.get("type")
        ts = rec.get("ts")
        if not isinstance(t, str) or not t:
            continue
        if not isinstance(ts, (int, float)):
            continue
        out_rec = {"ts": int(ts), "type": t}
        # Optional permission-mode annotation. Preserved for display
        # readers (`read_latest_permission_mode`); detection ignores
        # any key other than ts/type.
        mode = rec.get("mode")
        if isinstance(mode, str) and mode:
            out_rec["mode"] = mode
        # Background work a Stop reported outstanding, for the `(bg)`
        # note (`ccm_activity.background_work_reported`); likewise
        # ignored by the state decision.
        bg = rec.get("bg")
        if isinstance(bg, int) and not isinstance(bg, bool) and bg > 0:
            out_rec["bg"] = bg
        events_newest_first.append(out_rec)

    events_newest_first.reverse()
    result = tuple(events_newest_first)
    _cache_events(path, key, result)
    return result[-limit:] if limit and len(result) > limit else result


def _agent_file(project_dir: str, session_id: Optional[str],
                suffix: str) -> Optional[str]:
    path = _events_log_path(project_dir, session_id=session_id)
    if not path:
        return None
    return path[:-len(".events.jsonl")] + suffix


def read_agent_activity(project_dir: str,
                        session_id: Optional[str] = None) -> int:
    """Return the time of a subagent's newest hook event, or 0.

    `session_id` semantics match `read_events_tail`. A missing,
    empty or unparseable file reads as 0 ("no subagent activity
    known"); the file is overwritten in place, so a read can land
    between the truncate and the write."""
    if not project_dir:
        return 0
    path = _agent_file(project_dir, session_id, ".agent-activity")
    if not path:
        return 0
    try:
        with open(path, encoding="utf-8") as f:
            return max(0, int(f.read().strip()))
    except (OSError, ValueError):
        return 0


def read_stop_background(project_dir: str,
                         session_id: Optional[str] = None) -> int:
    """Return the background work count the session's newest Stop
    reported, or 0. Kept by `on-stop.sh` beside the event log and
    removed at the end of the session. A missing, empty or unparseable
    file reads as 0."""
    if not project_dir:
        return 0
    path = _agent_file(project_dir, session_id, ".stop-bg")
    if not path:
        return 0
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read().strip()
    except OSError:
        return 0
    return int(text) if text.isdigit() and len(text) <= 6 else 0


#: Most background tasks `read_stop_background_tasks` returns; the
#: hook keeps no more than this either.
STOP_BG_TASKS_MAX = 20


def _printable_text(value) -> str:
    """`value` as one line of printable text: anything not printable
    (control characters, escapes) becomes a space and runs of spaces
    one. "" when it is not a string."""
    if not isinstance(value, str):
        return ""
    return " ".join("".join(c if c.isprintable() else " " for c in value).split())


def read_stop_background_tasks(project_dir: str,
                               session_id: Optional[str] = None) -> list:
    """Return what the newest Stop's background work count is made
    of, as `[{"kind", "label", "since"}, ...]` in the order Claude
    Code listed it, or [].

    Written by `on-stop.sh` beside `.stop-bg` while that count is
    positive, and removed when it is not. `since` is when the task
    started, as the hook estimates it: kept from the previous list for
    the same id and kind; otherwise the first readable timestamp on a
    transcript line naming the id (normally its launch), if it is
    positive and no later than this Stop; otherwise the time of this
    Stop. The hook keeps the first 20 tasks only. Display-only: the `(bg)` note itself is
    decided from the count (`background_work_reported`). A missing
    or unreadable file, or an entry of the wrong shape, reads as
    nothing."""
    if not project_dir:
        return []
    path = _agent_file(project_dir, session_id, ".stop-bg-tasks")
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.loads(f.read(65536))
    except (OSError, ValueError):
        return []
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list):
        return []
    out = []
    for t in tasks[:STOP_BG_TASKS_MAX]:
        if not isinstance(t, dict):
            continue
        kind, label, since = t.get("kind"), t.get("label"), t.get("since")
        if (not isinstance(since, int) or isinstance(since, bool)
                or since <= 0):
            continue
        kind = _printable_text(kind)
        label = _printable_text(label)
        out.append({"kind": kind[:40] or "unknown", "label": label[:200],
                    "since": since})
    return out


#: The most subagent request files one read opens, newest first. Each
#: is removed at its agent's next event, so more than a few at once is
#: not expected; the bound keeps a directory that somehow filled up
#: from costing every detection cycle. Every request file is still
#: listed and dated, so the newest is never skipped.
AGENT_PERMIT_MAX_READS = 64

AGENT_PERMIT_SUFFIX = ".agent-permit."

#: A request file's agent part, as the hooks write it
#: (`_ccm_agent_file_id`). A name with anything after it, such as the
#: `.<pid>` of a file still being written, is not a request.
_AGENT_FILE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


def _agent_permit_files(project_dir: str, session_id: Optional[str] = None,
                        written_only: bool = True) -> list:
    """Paths of the session's per-subagent request files. With
    `written_only`, only finished request files (an agent part and
    nothing after it); without, also the temporary files a write
    leaves behind, for cleanup. `session_id` semantics match
    `read_events_tail`."""
    path = _agent_file(project_dir, session_id, AGENT_PERMIT_SUFFIX)
    if not path:
        return []
    directory, prefix = os.path.split(path)
    out = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if not name.startswith(prefix) or len(name) == len(prefix):
                    continue
                if written_only and not _AGENT_FILE_ID.match(name, len(prefix)):
                    continue
                out.append(entry.path)
    except OSError:
        return []
    return out


def read_agent_permit(project_dir: str,
                      session_id: Optional[str] = None):
    """Return `(timestamp, detail)` for the newest subagent permission
    request still waiting for an answer, or None.

    Each subagent with a request waiting has a file of its own,
    `<sessionId>.agent-permit.<agentId>`, holding the request's
    signal line. The hooks remove it at that agent's next event (the
    tool ran or failed, the agent went on after a denial, or it
    ended) and at the session's end, so a file that is there is a
    request nobody has answered. The main conversation's events, and
    other agents', do not answer it: a background agent waits on its
    own while the main conversation goes on. The files are read
    newest first (by modification time), at most
    `AGENT_PERMIT_MAX_READS`, so old leftovers neither hide a new
    request nor cost a read each. `session_id` semantics match
    `read_events_tail`."""
    if not project_dir:
        return None
    dated = []
    for path in _agent_permit_files(project_dir, session_id):
        try:
            dated.append((os.stat(path).st_mtime_ns, path))
        except OSError:
            continue
    dated.sort(reverse=True)
    newest = None
    for _mtime, path in dated[:AGENT_PERMIT_MAX_READS]:
        try:
            with open(path, encoding="utf-8") as f:
                parts = f.read(4096).strip().split(None, 2)
            if len(parts) < 2 or parts[1] != "PERMIT":
                continue
            found = (int(parts[0]), parts[2] if len(parts) >= 3 else "")
        except (OSError, ValueError):
            continue
        if found[0] > 0 and (newest is None or found[0] > newest[0]):
            newest = found
    return newest


def read_latest_permission_mode(project_dir: str,
                                session_id: Optional[str] = None) -> str:
    """Return the most recent `permission_mode` recorded in a
    project's event log, or "" when none is known.

    Display-layer helper for the dashboard / `ccm status` mode badge.
    The value is whatever the newest mode-bearing hook event carried —
    a mid-session mode change (shift+tab) stays stale until the next
    hook fires, which is acceptable for a secondary indicator (the
    state model itself never reads this). Goes through
    `read_events_tail`, so on a detection-warmed cache this costs a
    dict lookup, not file I/O.
    """
    for rec in reversed(read_events_tail(project_dir,
                                         session_id=session_id)):
        mode = rec.get("mode")
        if isinstance(mode, str) and mode:
            return mode
    return ""


# ─── Project-wide runtime cleanup ───

def _session_in_use_elsewhere(session_id, window_id):
    """True when a Claude in a pane outside `window_id` runs
    `session_id`, or when that cannot be told: tmux or ps unreadable, or
    a Claude there whose session is unknown. A window's cached id can be
    stale — its Claude may have moved to another window since."""
    import ccm_agentview
    import ccm_jsonl
    from ccm_pane_state import claude_pids_by_pane
    raw = ccm_core.tmux_query("list-panes", "-a", "-F", "#{window_id}\t#{pane_pid}")
    ps_lines = ccm_core.ps_snapshot().splitlines()
    if raw is None or not ps_lines:
        return True
    panes = [line.partition("\t") for line in raw.splitlines()]
    pane_pids = [pid for _, _, pid in panes if pid.isdigit()]
    own = {pid for wid, _, pid in panes if wid == window_id}
    # Every Claude under a pane, at any depth: a shell can hold a
    # suspended one, or another shell running one.
    for pane_pid, claudes in claude_pids_by_pane(pane_pids, ps_lines).items():
        if pane_pid in own:
            continue
        for claude_pid in claudes:
            info = ccm_jsonl.read_session_info(claude_pid, ps_lines=ps_lines)
            found = ccm_agentview.resolve_pane_session(info).session_id
            if not found or found == session_id:
                return True
    return False


def cleanup_project_runtime_files(project_dir, session_id, window_id):
    """Remove all runtime files for a project window.

    Called from `cmd_unregister`, `cmd_remove` and `cmd_reset`.
    Targets two distinct keying schemes:

    1. Hook artefacts keyed on Claude Code session_id
       (`$HOOK_DIR/<sessionId>`, `.events.jsonl`, `.busy`, `.pending`,
       `.agent-activity`, `.agent-permit`, `.agent-permit.<agentId>`).
       `session_id` is the window's `@ccm_session_id`, read by the
       caller from window `window_id` before changing it. It is not
       looked up by directory: another window of the same directory
       runs another session, whose records must stay. They are left
       alone without a readable id, and while that session runs in
       another window (or that cannot be told). Stale past-session files
       persist until macOS `$TMPDIR` auto-cleanup; this is acceptable
       since the resolver only matches the live session.

    2. Caches keyed on `md5(project_dir)` (git-cache, port-cache,
       notify-marker). These are cwd-keyed because they identify
       the project window, not the session.

    Each removal is independent and guarded against OSError so a
    missing file (normal case for inactive projects) is a silent
    no-op; one failure does not block the rest.
    """
    session_ids = set()
    if (ccm_core.is_safe_session_id(session_id)
            and not _session_in_use_elsewhere(session_id, window_id)):
        session_ids.add(session_id)

    for sid in session_ids:
        for suffix in ("", ".busy", ".pending", ".events.jsonl",
                       ".agent-activity", ".agent-permit", ".stop-bg",
                       ".stop-bg-tasks"):
            path = os.path.join(ccm_core.CCM_HOOK_DIR, sid + suffix)
            try:
                os.unlink(path)
            except OSError:
                pass
        for path in _agent_permit_files(project_dir, sid, written_only=False):
            try:
                os.unlink(path)
            except OSError:
                pass

    # Caches keyed on cwd. The notification marker shares the hooks' key
    # (realpath). Git branch and ports use `read_cache_file`'s, which is
    # the realpath one again whenever the stored spelling cannot be read,
    # so both are removed.
    if not project_dir:
        return
    marker_key = ccm_core.md5_hash(_resolve_project_dir(project_dir))
    cache_key = ccm_core.md5_hash(ccm_core.canonical_dir(project_dir))
    targets = [(ccm_core.CCM_NOTIFY_MARKER_DIR, marker_key)]
    for directory in (ccm_core.CCM_GIT_CACHE_DIR, ccm_core.CCM_PORT_CACHE_DIR):
        targets += [(directory, key) for key in {marker_key, cache_key}]
    for directory, key in targets:
        try:
            os.unlink(os.path.join(directory, key))
        except OSError:
            pass
