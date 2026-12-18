"""Runtime canaries: checks that warn when ccm's inputs stop working.

Each function returns a one-line warning string when its check
trips, or "" when everything is fine. `ccm status`, `ccm doctor`,
and the dashboard footer aggregate these so users learn about
silent upstream Claude Code regressions before they manifest as
"why is my project stuck?".

Three independent canary classes:

  - **hooks.log size**: anthropics/claude-code#16047 — a bloated
    `~/.claude/hooks.log` silently disables every hook write.
  - **Settings flags**: `disableAllHooks: true` and
    managed `allowManagedHooksOnly` locks disable user-scope hooks
    (every ccm hook is user-scope). Invalid managed values are reported.
  - **Cluster-SHELL transitions**: several transitions into SHELL
    within a short window. What it observes is that Claude left the
    pane repeatedly; why is not observed — an update relaunching in
    place, manual exits, or unexpected exits all look the same here.
    One known cause of unexpected exits is anthropics/claude-code#48069
    (macOS silent exit), named in the warning as a lead, not a verdict.

Cross-module discipline: this module imports `ccm_core` for
late-bound access to `tmux_cmd` (so test mocks via
`monkeypatch.setattr(ccm_core, "tmux_cmd", ...)` reach the
callsites here). Public callers import directly from
`ccm_canaries` — `ccm_core` is purely the helper provider.
"""

import json
import os
import sys
import time

import ccm_claude_home
import ccm_core  # late-bound for tmux_cmd
from ccm_settings import read_settings as _read_settings_file


# ─── Cluster-SHELL configuration ───
# How wide a window we look at and how many transitions inside it
# count as "clustering". Defaults: 3 transitions in 10 minutes —
# permissive enough not to fire on a single user-driven `ccm stop`,
# tight enough to catch a runaway silent-exit loop within minutes.
SHELL_CLUSTER_WINDOW = int(os.environ.get("CCM_SHELL_CLUSTER_WINDOW", "600"))
SHELL_CLUSTER_COUNT = int(os.environ.get("CCM_SHELL_CLUSTER_COUNT", "3"))
# Issue reference surfaced in the cluster warning. Kept as constants
# so doc rendering can link to them and tests can assert against them
# without hard-coding the upstream URL in two places.
SHELL_CLUSTER_ISSUE = "anthropics/claude-code#48069"
SHELL_CLUSTER_ISSUE_NOTE = "macOS silent-exit"


# ─── hooks.log canary ───
# An unrotated `~/.claude/hooks.log` can grow to many GB and silently
# disable all hook firing (every hook write fails). Claude Code does
# not rotate or cap this file. We warn so the user can
# `: > ~/.claude/hooks.log` and recover hook delivery.

CLAUDE_HOOKS_LOG = os.path.expanduser("~/.claude/hooks.log")
HOOKS_LOG_WARN_BYTES = int(
    os.environ.get("CCM_HOOKS_LOG_WARN_BYTES", str(100 * 1024 * 1024))  # 100 MB
)


def hooks_log_size() -> int:
    """Return the byte size of `~/.claude/hooks.log`, or -1 if absent, -2 if unreadable."""
    try:
        return os.path.getsize(CLAUDE_HOOKS_LOG)
    except FileNotFoundError:
        return -1
    except OSError:
        return -2


def hooks_log_warning() -> str:
    """Return a one-line warning string when hooks.log is bloated past
    the threshold, or "" if everything is fine. The message tells the
    user the exact remediation command — this is a self-service fix.
    """
    size = hooks_log_size()
    if size < HOOKS_LOG_WARN_BYTES:
        return ""
    mb = size / (1024 * 1024)
    return (
        f"Claude hooks.log is {mb:.0f} MB — hooks may be silently failing. "
        "Save a copy first, then run `: > ~/.claude/hooks.log` to restore hook delivery (#16047)."
    )


# ─── Silent-exception burst canary ───
# `log_caught_exception` records every silent catch in errors.log
# and is wrapped around hot paths (inject_status, dashboard refresh,
# build_project_list, autosave). A bug that fires every poll cycle
# writes an entry on every cycle. Without a canary,
# operators only notice when they happen to run `ccm errors`.
#
# The canary scans errors.log itself (no separate counter state to
# get out of sync) and fires when the burst rate suggests a
# poll-cycle failure rather than a one-off blip. Threshold and
# window are env-overridable for tuning if real-world usage shows
# the defaults are too tight or too loose.

ERRORS_BURST_COUNT = int(os.environ.get("CCM_ERRORS_BURST_THRESHOLD", "20"))
ERRORS_BURST_WINDOW = int(os.environ.get("CCM_ERRORS_BURST_WINDOW", "300"))


def errors_log_burst_warning() -> str:
    """Return a one-line warning string when errors.log has at
    least `ERRORS_BURST_COUNT` entries within the last
    `ERRORS_BURST_WINDOW` seconds, or "" otherwise.

    The poll-cycle failure mode (a hot path raising on every refresh)
    accumulates ~30 records/min; a burst of 20 in 5 min is well
    above one-off noise but well below the runaway pattern, so
    crossing this threshold reliably indicates "something is
    looping". Active log only — rotated `errors.log.1` is ignored
    because by the time rotation has happened, the burst is over."""
    log_path = ccm_core.CCM_ERRORS_LOG
    try:
        if not os.path.exists(log_path):
            return ""
    except OSError:
        return ""
    cutoff = time.time() - ERRORS_BURST_WINDOW
    count = 0
    try:
        with open(log_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                ts = rec.get("ts")
                if isinstance(ts, (int, float)) and ts >= cutoff:
                    count += 1
    except OSError:
        return ""
    if count < ERRORS_BURST_COUNT:
        return ""
    mins = max(1, ERRORS_BURST_WINDOW // 60)
    return (
        f"{count} silent-fail records in last {mins} min — "
        f"a hot path is looping. Inspect with `ccm errors`."
    )


# ─── Settings flags canary ───
# Detect configuration in the user settings (`ccm_claude_home`) that silently
# disables ccm's fast-path signals. Without these checks, state
# detection degrades with no obvious error and the user sees the
# symptom (sluggish state changes) without the cause.

# Resolved when read (`ccm_claude_home`); tests set a path here.
CLAUDE_SETTINGS_FILE = None

# Where an administrator's settings live. Claude Code reads one of
# these depending on the platform, and it outranks everything the user
# writes — which is exactly why `allowManagedHooksOnly` is usually
# found here rather than in the user's own file.
MANAGED_SETTINGS_FILES = {
    "darwin": "/Library/Application Support/ClaudeCode/managed-settings.json",
    "win32": r"C:\ProgramData\ClaudeCode\managed-settings.json",
}
MANAGED_SETTINGS_DEFAULT = "/etc/claude-code/managed-settings.json"
# The label `_settings_sources` gives the managed file. It is BOTH
# printed and compared against, so it lives in one place: renaming a
# label that doubles as a discriminator silently stops a warning
# firing, which is the one direction a canary must never fail in.
MANAGED_SOURCE_LABEL = "managed-settings.json"


def _settings_sources(projects=None, *, shared=True):
    """Every settings file that can turn ccm's hooks off, with a label
    naming where each one came from.

    Ordered as Claude Code resolves them — administrator first, the
    user's own file last — so the first file carrying a flag is the
    one that decides. Getting this order wrong does not change whether
    a warning fires, but it names the wrong file when more than one
    carries the flag, and the name is the whole point of saying it.

    The order holds between files that set a flag to true. A user
    false over a project's shared true is for the caller to settle
    (`disable_all_hooks_warning`); `shared=False` leaves the projects'
    shared `.claude/settings.json` files out for that.

    Only the FILE form of the managed tier is here. An organization can
    also deliver managed settings through MDM / OS policy or from the
    claude.ai console, and neither leaves a file to read — so a flag
    enforced that way is invisible from here. That is why the label is
    the file name rather than "managed settings": a check that cannot
    see two of the three delivery paths must not answer for the tier.
    Claude Code itself is the authority (`/status` names the managed
    source in force); ccm does not re-derive it.
    """
    yield (MANAGED_SOURCE_LABEL,
           MANAGED_SETTINGS_FILES.get(sys.platform, MANAGED_SETTINGS_DEFAULT))
    for project in projects or []:
        directory = os.path.expanduser(getattr(project, "dir", "") or "")
        if not directory:
            continue
        name = getattr(project, "name", "") or "?"
        yield (f"{name}'s local settings",
               os.path.join(directory, ".claude", "settings.local.json"))
        if shared:
            yield (f"{name}'s settings",
                   os.path.join(directory, ".claude", "settings.json"))
    yield ("user settings", _user_settings_path())


def _user_settings_path():
    return CLAUDE_SETTINGS_FILE or ccm_claude_home.user_settings_file()


def unreadable_settings(projects=None, managed_only=False):
    """Labels of the settings files that are there but could not be
    read as settings — not valid JSON, not an object, no permission.

    A file that is absent sets nothing, and that is an answer. A file
    that is present and unreadable is not: whatever it says, this
    side did not see it, so "the flag is not set" is not something
    the scan can say about it. Overlapping writers can leave
    `~/.claude/settings.json` cut off mid-object.
    """
    labels = []
    for label, path in _settings_sources(projects):
        if managed_only and label != MANAGED_SOURCE_LABEL:
            continue
        if os.path.lexists(path) and _read_settings_file(path) is None:
            labels.append(label)
    return labels


def _managed_hooks_lock(value) -> bool:
    """Managed boolean lock parsing in Claude Code 2.1.282.

    Quoted booleans are converted, null is absent, and other invalid
    values fail closed. disableAllHooks is explicitly excluded from
    this upstream parser and must not use this rule.
    """
    return value is not None and value is not False and value != "false"


def _flag_source(flag, projects=None, *, shared=True) -> str:
    """Label of the first file enabling a flag, including managed locks.
    `shared` as in `_settings_sources`."""
    for label, path in _settings_sources(projects, shared=shared):
        data = _read_settings_file(path)
        if not data or flag not in data:
            continue
        value = data[flag]
        if (value is True or
                (label == MANAGED_SOURCE_LABEL and
                 flag == "allowManagedHooksOnly" and _managed_hooks_lock(value))):
            return label
    return ""


def _managed_nonboolean_warning(flag) -> str:
    """Explain malformed managed values without claiming literal true."""
    for label, path in _settings_sources():
        if label != MANAGED_SOURCE_LABEL:
            continue
        data = _read_settings_file(path)
        if not data or flag not in data or isinstance(data[flag], bool):
            return ""
        if flag == "allowManagedHooksOnly":
            if not _managed_hooks_lock(data[flag]):
                return ""
            effect = ("Claude Code 2.1.282 reads it as true, so all "
                      "user-scope hooks (including every ccm hook) are blocked.")
        else:
            effect = "This value is ignored by Claude Code 2.1.282."
        return (f"Claude Code `{flag}` has a non-boolean value in {label}. "
                f"{effect} Ask your administrator to correct the setting; "
                "check /status for the managed policy in force.")
    return ""


def _user_hooks_flag():
    """The `disableAllHooks` value in the user's own settings."""
    return (_read_settings_file(_user_settings_path()) or {}).get(
        "disableAllHooks")


def disable_all_hooks_warning(projects=None) -> str:
    """Warn about enabled disableAllHooks or an invalid managed value.

    Per Claude Code's docs, this setting disables ALL hooks AND any
    custom statusLine — ccm's entire fast-path signal goes dark with
    no error. Same class of silent failure as the hooks.log bloat
    canary.

    Scope: administrator settings, the user's own file, and the
    settings of every project passed in. Pass `projects` to include
    the per-project files — without them only the first two are read,
    which is what the callers that have no project list get.

    What stays out of reach is a session started with an explicit
    `--permission-mode` or a settings file belonging to a directory
    ccm does not manage. Those cannot be enumerated from here.
    """
    source = _flag_source("disableAllHooks", projects)
    if source and _user_hooks_flag() is False:
        # An explicit false in the user's file wins over a project's
        # shared file from Claude Code 2.1.353 on, and over no other.
        shared = source
        source = _flag_source("disableAllHooks", projects, shared=False)
        if not source:
            return (
                f"Claude Code `disableAllHooks` is true in {shared} and "
                "false in your user settings. Of these two, Claude Code "
                "2.1.353 and later follow your user settings; earlier "
                "versions follow the project's, which disables ALL hooks "
                "AND any custom `statusLine` command there. After "
                "updating Claude Code, restart any sessions that were "
                "already running."
            )
    if source:
        return (
            f"Claude Code `disableAllHooks: true` is set in {source} — "
            "this disables ALL hooks AND any custom `statusLine` "
            "command. ccm state detection falls back to JSONL polling "
            "and process tree only, and any embedded statusLine you "
            "configured will stop rendering. Remove the setting to "
            "restore real-time hook signals."
        )
    return _managed_nonboolean_warning("disableAllHooks")


def managed_hooks_only_warning(projects=None) -> str:
    """Warn about a managed allowManagedHooksOnly lock, including
    non-boolean values interpreted as true by Claude Code 2.1.282.

    Per Claude Code's docs, when this is set in *managed* settings,
    every user-scope hook (which is exactly where ccm installs all
    14 of its hooks) is silently blocked with no error.
    The result looks identical to a broken Claude Code install from
    ccm's perspective: no hooks fire, ever.

    Only the administrator's file counts. Claude Code documents this
    as a managed setting, so the same key in a project's or the user's
    own file is ignored — warning about one would send the reader to
    delete a line that was never doing anything, while their hooks go
    on working. `projects` is accepted for a uniform signature.
    """
    del projects  # deliberately not scanned; see above
    malformed = _managed_nonboolean_warning("allowManagedHooksOnly")
    if malformed:
        return malformed
    source = _flag_source("allowManagedHooksOnly")
    if source == MANAGED_SOURCE_LABEL:
        return (
            f"Claude Code `allowManagedHooksOnly: true` is set in "
            f"{source} — all user-scope hooks (including every ccm "
            "hook) are blocked. Remove the setting or move ccm hooks "
            "to managed scope to restore real-time signals."
        )
    return ""


# ─── Cluster-SHELL-transition detection ───
# When Claude Code dies repeatedly (most commonly the macOS silent-
# exit regression, anthropics/claude-code#48069), ccm observes a
# rapid SHELL → (user or ccm re-attach) → BUSY → IDLE → SHELL loop.
# Each SHELL transition is recorded in a per-window tmux option
# `@ccm_shell_history`; a warning fires if the count in the last
# `SHELL_CLUSTER_WINDOW` exceeds `SHELL_CLUSTER_COUNT`.

_SHELL_HISTORY_OPT = "@ccm_shell_history"


def _parse_shell_history_raw(raw: str) -> list:
    """Parse a raw `@ccm_shell_history` value (comma-separated unix
    timestamps) into a list of ints, newest first, with entries
    older than `SHELL_CLUSTER_WINDOW` filtered out. Shared by the
    per-window read and the batch read.
    """
    if not raw:
        return []
    horizon = int(time.time()) - SHELL_CLUSTER_WINDOW
    out = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            ts = int(item)
        except ValueError:
            continue
        if ts >= horizon:
            out.append(ts)
    return out


def _read_shell_history(win_target: str) -> list:
    """Read the SHELL transition timestamp history for a single window.

    Used by the rare write path (`_push_shell_transition`). The hot
    read path (`shell_cluster_warnings`) goes through
    `_read_all_shell_histories` to amortise the subprocess cost
    across windows.
    """
    raw = ccm_core.tmux_cmd(
        "show-option", "-wqv", "-t", win_target, _SHELL_HISTORY_OPT
    )
    return _parse_shell_history_raw(raw)


def _read_all_shell_histories() -> dict:
    """Return `{window_id: history_list}` for every window in one
    `tmux list-windows -a` subprocess instead of one show-option
    per window. Keeps `shell_cluster_warnings` O(1) subprocess
    regardless of project count.
    """
    raw = ccm_core.tmux_cmd(
        "list-windows", "-a",
        "-F", "#{window_id}\t#{" + _SHELL_HISTORY_OPT + "}",
    )
    histories = {}
    if not raw:
        return histories
    for line in raw.splitlines():
        if "\t" not in line:
            continue
        window_id, _, history_raw = line.partition("\t")
        histories[window_id] = _parse_shell_history_raw(history_raw)
    return histories


def _push_shell_transition(win_target: str) -> None:
    """Record a new SHELL transition for a window.

    Prepends the current timestamp to `@ccm_shell_history`, trims
    entries older than `SHELL_CLUSTER_WINDOW` via
    `_read_shell_history`, and caps the stored size at
    2 × `SHELL_CLUSTER_COUNT` entries (or a floor of 6) to prevent
    unbounded growth of the tmux option. Every push writes back a
    capped, trimmed history so even pre-existing oversized values
    converge on the cap.
    """
    existing = _read_shell_history(win_target)
    now = int(time.time())
    max_entries = max(SHELL_CLUSTER_COUNT * 2, 6)

    # Deduplicate same-second pushes so two code paths hitting
    # apply_actions for the same scan cycle don't double-count one
    # transition. The capped history is still written back so
    # pre-existing oversized values are normalised.
    if existing and existing[0] == now:
        updated = existing
    else:
        updated = [now] + existing

    updated = updated[:max_entries]
    ccm_core.tmux_cmd(
        "set-option", "-wt", win_target, _SHELL_HISTORY_OPT,
        ",".join(str(t) for t in updated),
    )


def _format_cluster_warning(history_len: int, project_name: str) -> str:
    """Say what was seen — repeated transitions into SHELL — and list
    the causes that look identical from here. The upstream issue is
    one of them, offered as a lead; the wording must not promise a
    cause, nor that `claude --continue` restores the conversation."""
    label = f"{project_name}: " if project_name else ""
    return (
        f"{label}Claude left the pane {history_len}+ times in "
        f"{SHELL_CLUSTER_WINDOW // 60} min — an update relaunching, manual "
        f"exits, or unexpected exits look the same here. If unintended, "
        f"see `ccm doctor`; one known cause of unexpected exits is "
        f"{SHELL_CLUSTER_ISSUE} ({SHELL_CLUSTER_ISSUE_NOTE})."
    )


def shell_cluster_warning(win_target: str, project_name: str = "") -> str:
    """Single-window read path. One subprocess per call. Most callers
    should prefer `shell_cluster_warnings` which batches across all
    project windows in one subprocess.
    """
    history = _read_shell_history(win_target)
    if len(history) < SHELL_CLUSTER_COUNT:
        return ""
    return _format_cluster_warning(len(history), project_name)


def shell_cluster_warnings(projects) -> list:
    """Return a list of one-line warning strings for every project
    whose SHELL transition history meets the cluster threshold.
    Reads all per-window histories in a single batched subprocess.
    """
    histories = _read_all_shell_histories()
    out = []
    for p in projects:
        history = histories.get(p.window_id, []) if p.window_id else []
        if len(history) < SHELL_CLUSTER_COUNT:
            continue
        out.append(_format_cluster_warning(len(history), p.name))
    return out


# ─── Hook-silence canary (opt-in) ───
#
# Detects the upstream failure mode where a session's hook event log
# stops updating while the conversation is demonstrably still active —
# the #16047-class regression where hooks silently stop firing
# mid-session. When that happens ccm's precise event-log path goes
# blind and detection falls back to the coarser raw+JSONL heuristics,
# where false BUSY/IDLE become possible. Surfacing this tells the
# operator "detection is degraded for project X, and it's upstream, not
# ccm".
#
# Signature: fresh JSONL real-activity (the session is working right
# now) whose timestamp is well AHEAD of the newest hook event (the hook
# log never recorded that activity). Requiring the event log to EXIST
# and to lag by a wide margin keeps this clear of the benign look-alikes:
#   - long tool run  → JSONL freezes at tool-start too (tool_result is
#                       written on completion), so jsonl_age exceeds the
#                       freshness gate and this abstains
#   - slash command  → already filtered out of JSONL activity upstream
#                       in _parse_jsonl_tail, so it never looks fresh
#   - startup        → no event log yet (no hook has fired), so the
#                       "event log exists" requirement excludes it
#   - idle session   → no fresh JSONL activity, freshness gate excludes
#
# Default OFF: a mis-tuned threshold can then only mislead someone who
# opted in with `@ccm-hook-silence on`, never a default user.

HOOK_SILENCE_FRESH = int(os.environ.get("CCM_HOOK_SILENCE_FRESH", "90"))
HOOK_SILENCE_GAP = int(os.environ.get("CCM_HOOK_SILENCE_GAP", "120"))
_HOOK_SILENCE_OPT = "@ccm-hook-silence"

# ─── Firing log ───
# Warnings alone leave no trace, so every firing appends one JSON
# line that survives dashboard restarts and reboots. The log lives
# under the persistent data dir (NOT $TMPDIR — macOS purges that
# within days) and is deliberately
# separate from errors.log so firings can't trip the
# `errors_log_burst_warning` canary or drown real silent-catch
# records.
#
# Rate limit: the warning surfaces re-poll every ~2 s while an
# episode is live; a per-project marker file caps the log at one
# record per `HOOK_SILENCE_LOG_INTERVAL` so a 30-minute episode
# reads as a handful of lines (episode duration stays inferable),
# not a thousand.
HOOK_SILENCE_LOG_INTERVAL = int(
    os.environ.get("CCM_HOOK_SILENCE_LOG_INTERVAL", "600")
)
HOOK_SILENCE_LOG_MAX_BYTES = int(
    os.environ.get("CCM_HOOK_SILENCE_LOG_MAX_BYTES", str(1 * 1024 * 1024))
)


def hook_silence_log_path() -> str:
    """Resolve the firing-log path at call time so tests (and users)
    can redirect it via CCM_HOOK_SILENCE_LOG without reload tricks."""
    return os.environ.get(
        "CCM_HOOK_SILENCE_LOG",
        os.path.join(ccm_core.CCM_DATA_DIR, "state", "hook-silence.log"),
    )


def _log_hook_silence_firing(project_name, project_dir, state,
                             jsonl_age, lag_sec, now) -> None:
    """Append one JSON evidence record for a canary firing,
    rate-limited per project.

    Best-effort throughout: evidence logging must never break the
    warning surface it observes, so every failure path is swallowed.
    Rotation mirrors `log_caught_exception` (rename to `.1` at the
    size cap) though at one record per interval the cap is ~decades
    away — it exists so a pathological loop still cannot eat disk.
    """
    try:
        log_path = hook_silence_log_path()
        # Rate-limit markers live NEXT TO the log (`<log>.markers/`),
        # not under $TMPDIR: one path knob isolates both in tests,
        # and marker mtimes survive reboots so an episode spanning a
        # dashboard restart is not double-logged.
        marker_dir = log_path + ".markers"
        os.makedirs(marker_dir, exist_ok=True)
        marker = os.path.join(
            marker_dir, ccm_core.md5_hash(project_dir or project_name))
        try:
            if now - os.path.getmtime(marker) < HOOK_SILENCE_LOG_INTERVAL:
                return
        except OSError:
            pass  # no marker yet → first firing for this project

        try:
            if os.path.getsize(log_path) >= HOOK_SILENCE_LOG_MAX_BYTES:
                os.replace(log_path, log_path + ".1")
        except OSError:
            pass
        record = {
            "ts": int(now),
            "project": project_name,
            "state": state,
            "jsonl_age": int(jsonl_age),
            "gap": int(lag_sec),
        }
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        with open(marker, "w", encoding="utf-8") as f:
            f.write(str(int(now)))
    except Exception:
        pass


def hook_silence_log_count() -> int:
    """Number of firing records in the active log (rotated `.1` not
    counted), shown by `ccm doctor`. Returns 0 when the log is
    absent or unreadable."""
    try:
        with open(hook_silence_log_path(), encoding="utf-8") as f:
            return sum(1 for line in f if line.strip())
    except OSError:
        return 0


def hook_silence_enabled() -> bool:
    """Whether the opt-in hook-silence canary is turned on. Reads the
    global `@ccm-hook-silence` tmux option; anything in the truthy set
    enables it, everything else (including absent) leaves it off."""
    val = (ccm_core.tmux_cmd("show-option", "-gqv", _HOOK_SILENCE_OPT)
           or "").strip().lower()
    return val in ("on", "always", "1", "true", "yes")


def hook_silence_suspect(state, jsonl_age, jsonl_ts, event_ts, now,
                         fresh=None, gap=None) -> bool:
    """Pure predicate: does this project's hook event log look silent?

    True iff a live session shows fresh JSONL real-activity whose
    timestamp leads the newest hook event by at least `gap` seconds —
    i.e. real work the hook log never recorded.

    Arguments (all plain values — no I/O, fully testable):
        state:      committed ccm state string. Only BUSY/IDLE/PERMIT
                    qualify; SHELL/DOWN have no live session to track.
        jsonl_age:  seconds since newest JSONL real-activity, or -1/None
                    when the JSONL has no activity record.
        jsonl_ts:   unix ts of that activity (0/None if none).
        event_ts:   unix ts of the newest hook event (0/None when the
                    event log is absent or empty — the exclusion that
                    keeps startup and hook-less sessions quiet).
        now:        current unix time.
        fresh/gap:  thresholds; default to the module constants.
    """
    fresh = HOOK_SILENCE_FRESH if fresh is None else fresh
    gap = HOOK_SILENCE_GAP if gap is None else gap
    if state not in ("BUSY", "IDLE", "PERMIT"):
        return False
    if jsonl_age is None or jsonl_age < 0 or jsonl_age > fresh:
        return False          # no fresh activity for hooks to have missed
    if not jsonl_ts or not event_ts:
        return False          # need both anchors; absent event log excluded
    return (jsonl_ts - event_ts) >= gap


def _read_all_session_ids() -> dict:
    """Return `{window_id: session_id}` for every window in one
    `tmux list-windows -a` subprocess. Empty session_id values are
    dropped so callers can treat "present in map" as "resolved"."""
    raw = ccm_core.tmux_cmd(
        "list-windows", "-a",
        "-F", "#{window_id}\t#{@ccm_session_id}",
    )
    out = {}
    if not raw:
        return out
    for line in raw.splitlines():
        if "\t" not in line:
            continue
        window_id, _, sid = line.partition("\t")
        sid = sid.strip()
        if sid:
            out[window_id] = sid
    return out


def _format_hook_silence_warning(project_name: str, lag_sec: int) -> str:
    label = f"{project_name}: " if project_name else ""
    lag_min = max(1, lag_sec // 60)
    return (
        f"{label}hooks appear silent — event log frozen ~{lag_min}m behind "
        f"live activity; detection on JSONL fallback (upstream #16047-class)"
    )


def hook_silence_warnings(projects, enabled=None, now=None) -> list:
    """Return one-line warning strings for every live project whose
    hook event log looks silent. Opt-in: returns [] unless
    `@ccm-hook-silence` is on (override with `enabled=` in tests).

    Read-only and off the detection hot path — called only from the
    status / doctor / dashboard-footer surfaces. The per-project JSONL
    and event-log reads hit the same mtime+size caches the detection
    cycle just populated, so the extra cost is a cache lookup, not a
    re-read.
    """
    if enabled is None:
        enabled = hook_silence_enabled()
    if not enabled:
        return []
    # Absent hooks → absent event logs are expected, not a regression.
    if not ccm_core.hooks_configured():
        return []

    # Function-local imports: ccm_jsonl / ccm_signals both import
    # ccm_core, which top-level-imports this module — importing them at
    # module scope would close that cycle. Deferring to call time keeps
    # the import graph acyclic (and costs nothing after first load).
    import ccm_jsonl
    import ccm_signals

    if now is None:
        now = int(time.time())
    sid_map = _read_all_session_ids()
    out = []
    for p in projects:
        sid = sid_map.get(p.window_id) if p.window_id else None
        if not sid:
            continue
        # Scope the JSONL read to the TRACKED session, not newest-by-
        # mtime. Otherwise a CCM_IGNORE'd sidekick sharing this cwd (a
        # split-pane second session) whose JSONL is freshly written
        # would be paired against the tracked session's (possibly idle)
        # event log — the two belong to different sessions — and the
        # canary would misfire "hooks silent". Same session on both
        # sides keeps the comparison honest.
        jsonl_age, _stop = ccm_jsonl.read_jsonl_tail_info_for_session(
            p.dir, sid)
        jsonl_ts = (now - jsonl_age) if (jsonl_age is not None
                                         and jsonl_age >= 0) else 0
        events = ccm_signals.read_events_tail(p.dir, session_id=sid)
        event_ts = 0
        if events:
            last = events[-1]
            if isinstance(last, dict):
                event_ts = last.get("ts", 0) or 0
        if hook_silence_suspect(p.state, jsonl_age, jsonl_ts, event_ts, now):
            lag = jsonl_ts - event_ts
            out.append(_format_hook_silence_warning(p.name, lag))
            _log_hook_silence_firing(
                p.name, p.dir, p.state, jsonl_age, lag, now)
    return out
