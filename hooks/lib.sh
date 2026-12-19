#!/usr/bin/env bash
# ccm hook library — shared functions for all hook scripts

# State icon table is shared with the Python detector via
# state_meta.sh. Both notification-path call sites
# (`ccm_write_signal`, `_ccm_instant_notify`) source it from here.
# `BASH_SOURCE` resolves to hooks/lib.sh, so its sibling lib/
# directory holds state_meta.sh via ../lib.
# The directory of this file, without a dirname process (hooks run on
# every tool call, and each process they start is time Claude waits).
_ccm_src="${BASH_SOURCE[0]}"
[[ "$_ccm_src" == */* ]] || _ccm_src="./$_ccm_src"
_CCM_HOOK_LIB_DIR="$(cd "${_ccm_src%/*}" && pwd)"
# shellcheck source=../lib/state_meta.sh
source "${_CCM_HOOK_LIB_DIR}/../lib/state_meta.sh"
# shellcheck source=../lib/ccm_notify_transport.sh
source "${_CCM_HOOK_LIB_DIR}/../lib/ccm_notify_transport.sh"

# Run the boilerplate preamble common to every on-*.sh hook: sets up
# HOOK_DIR, consumes Claude Code's JSON payload from stdin into
# `INPUT`, extracts `CWD` (still useful for project-name lookup) and
# `SESSION_ID`, and uses session_id as the file `KEY`. All variables
# are set in the caller's scope. Returns 0 on success and 1 when the
# payload lacks a session id — hook scripts should
# `ccm_hook_init || exit 0` to short-circuit.
#
# session_id is the primary key for hook artefacts:
#   - stable for the lifetime of a Claude Code session (UUID per
#     session, written by the runtime)
#   - distinct across sessions, so a fresh `claude --continue` cannot
#     read state left by a prior session in the same cwd
#   - unaffected by `cd` mid-session
#
# Reads stdin exactly once. If a script needs additional fields from
# the payload, parse them from "$INPUT" after calling ccm_hook_init.
# Stamp the two ignore markers on the current pane so ccm skips it:
#   1. the `@ccm_ignore` tmux pane option — read by the Python
#      detection layer straight out of its bulk `list-panes` query, so
#      the pane is dropped from state aggregation, session tracking,
#      `ccm send` delivery, and idle auto-exit;
#   2. a pane title (visible only when the user runs
#      `pane-border-status`, opt-in via `@ccm-ignore-pane-border on`).
# `$TMUX_PANE` is set by tmux in every pane's shell and inherited all
# the way down to the hook subprocess, so it is the reliable pane id
# here. No-op outside tmux. The per-session marker file (hook
# suppression) is written by the caller, which knows the session id.
_ccm_mark_ignored_pane() {
    [[ -n "${TMUX_PANE:-}" ]] || return 0
    tmux set-option -p -t "$TMUX_PANE" @ccm_ignore 1 2>/dev/null || true
    tmux select-pane -t "$TMUX_PANE" -T "⊘ ccm-ignored" 2>/dev/null || true
    # Opt-in: reveal the pane title by turning on tmux's pane border.
    # This IS a global layout change, so it happens only when the user
    # explicitly asked for it — otherwise ccm never touches their
    # tmux chrome (dashboard marker remains the cross-user cue).
    if [[ "$(tmux show-option -gqv @ccm-ignore-pane-border 2>/dev/null)" == "on" ]]; then
        tmux set-option -g pane-border-status top 2>/dev/null || true
    fi
    return 0
}

# Forward the current hook payload to the sidekick-attention adapter
# as agent "claude". Called ONLY from ccm_hook_init's ignore branches —
# a tracked session's permission waits surface as real PERMIT and need
# no marker. Fire-and-forget: attention is garnish, the suppression
# path must stay as cheap and unbreakable as a plain early-exit.
_ccm_route_sidekick_attention() {
    [[ -n "${TMUX_PANE:-}" ]] || return 0
    local script="${_CCM_HOOK_LIB_DIR}/sidekick-attention.sh"
    [[ -x "$script" ]] || return 0
    printf '%s' "$INPUT" | "$script" claude 2>/dev/null || true
    return 0
}

# Background work a Stop reports (`background_tasks`, `session_crons`).
# Claude Code also lists its own upkeep there (memory consolidation
# "dream", the auto-mode scan, a memory import): nothing a user started,
# waits on or stops, so it is not counted toward the `(bg)` note or
# against the completion notice. The kinds of everything reported are
# kept on the stop event, so a count can be traced to what made it.
# `type` is Claude Code's display label for the task kind.
#
# A published Artifact keeps a connection open for its comments and
# viewers, for as long as the conversation lives and again after it is
# resumed. Claude Code lists it as a "monitor" whose description names
# the artifact, without the MCP server and tool a monitor of a tool
# carries; it is recorded as "artifact watch" and not counted either.
_CCM_BG_JQ_DEFS='
    def ccm_bg_artifact_watch:
        type == "object" and .type == "monitor" and .server == null and .tool == null
        and ((.description // "") | type == "string"
             and (startswith("live updates for artifact ") or startswith("presence on artifact ")));
    def ccm_bg_kind:
        if ccm_bg_artifact_watch then "artifact watch"
        elif type == "object" then ((.type // "unknown") | tostring)
        else "unknown" end;
    def ccm_bg_counted_tasks:
        [(.background_tasks // [])[] | select(ccm_bg_artifact_watch | not)
         | select(ccm_bg_kind as $k | ["dream", "auto-mode scan", "memory import"]
                  | any(. == $k) | not)];
    def ccm_bg_counted:
        (ccm_bg_counted_tasks | length) + ((.session_crons // []) | length);
    def ccm_bg_kinds:
        [((.background_tasks // [])[] | ccm_bg_kind), ((.session_crons // [])[] | "cron")]
        | join(",");
    def ccm_bg_text:
        if type == "string" then gsub("[\u0000-\u001f\u007f]+"; " ") else "" end;
    def ccm_bg_field($k): if type == "object" then (.[$k] | ccm_bg_text) else "" end;
    def ccm_bg_secretish:
        test("://[^/\\s@]+:[^/\\s@]*@")
        or test("(?i)(?<![a-z0-9_-])([a-z0-9]+[_-])*(pass(word|wd)?|secrets?|tokens?|api[_-]?keys?|credentials?|authorization)[\"\u0027]?\\s*[=:]")
        or test("(?i)(?<![a-z0-9_])--?([a-z0-9]+-)*(pass(word|wd)?|secret|token|api-?key|auth[a-z]*)(?![a-z0-9_])")
        or test("(?i)(?<![a-z0-9_])bearer\\s+\\S{8,}")
        or test("(?<![A-Za-z0-9_-])(ghp_|gho_|ghs_|ghu_|github_pat_|glpat-|sk-|xox[abprs]-|AKIA|ASIA)[A-Za-z0-9_-]{8,}")
        or test("(?<![A-Za-z0-9_+-])(?=[A-Za-z_+-]*[0-9])(?=[0-9_+-]*[A-Za-z])[A-Za-z0-9_+-]{24,}");
    def ccm_bg_task_list($now; $prev; $starts):
        ([$prev | try fromjson catch null
          | if type == "object" and (.tasks | type) == "array" then .tasks[] else empty end
          | select(type == "object" and (.id | type) == "string" and .id != ""
                   and (.since | type) == "number")]) as $old
        | [ (ccm_bg_counted_tasks[]
             | {id: ccm_bg_field("id")[0:64], kind: ccm_bg_kind[0:40],
                label: (ccm_bg_field("description")
                        | if ccm_bg_secretish then "" else .[0:200] end)}),
            ((.session_crons // [])[]
             | {id: ccm_bg_field("id")[0:64], kind: "cron", label: ""}) ]
        | .[0:20]
        | map(. as $t
              | . + {since: (first($old[] | select(.id == $t.id and .kind == $t.kind
                                                    and $t.id != "") | .since)
                              // ($starts[$t.id] | if type == "number" and . > 0 and . <= $now
                                                   then floor else null end)
                              // $now)});
'

ccm_hook_init() {
    HOOK_DIR="${TMPDIR:-/tmp}/ccm-${UID}/hooks"
    # An untrusted temp root (another user's, a symlink) gets nothing
    # written into it; the hook does nothing rather than fail Claude.
    # shellcheck source=/dev/null
    source "${_CCM_HOOK_LIB_DIR}/../lib/ccm_tmp_root.sh" 2>/dev/null \
        && ccm_secure_tmp_root "${HOOK_DIR%/hooks}" || exit 0
    [[ -d "$HOOK_DIR" ]] || mkdir -p "$HOOK_DIR" 2>/dev/null || true

    IFS= read -r -d '' INPUT || true

    # CCM_IGNORE: launch-time opt-out (`CCM_IGNORE=1 claude`). Mark the
    # pane immediately — this only needs $TMUX_PANE, so it works even
    # if the session id cannot be read below — then suppress the hook.
    if [[ -n "${CCM_IGNORE:-}" ]]; then
        _ccm_mark_ignored_pane
    fi

    # Foreign-harness gate. Grok Build reads `~/.claude/settings.json`
    # hooks BY DEFAULT for Claude Code compatibility (grok-build docs,
    # user-guide/10-hooks.md), so these scripts can be invoked by a
    # non-Claude agent with a payload that parses well enough to slip
    # through — camelCase `sessionId` is accepted below on purpose.
    # Left unguarded, a Grok sidekick would write BUSY signals under
    # its own session id, stamp `@ccm_prev_state` through the fast-path
    # spawn, and fire COMPLETED notifications for turns no Claude ran.
    # `workspaceRoot` is the discriminator: Grok sends it on every
    # event, Claude Code sends it on none.
    #
    # Every field the hooks read comes from one jq, since a jq per field
    # would be the larger part of a hook's cost: the
    # foreign-harness marker, session id, cwd, permission mode, event
    # name, tool name, the subagent id, and the background work a Stop reports
    # (its count and kinds, see `_CCM_BG_JQ_DEFS`),
    # NUL-separated. It gives what reading each field with `jq -r`
    # gives: a field that is an array or object (`jq -r` prints those
    # pretty, this would print them compact) fails the read, and trailing
    # newlines are dropped as `$(...)` drops them. If the read fails (no
    # jq, a payload that is not an object, such a field), each field is
    # read on its own.
    local _fields=() _field
    while IFS= read -r -d '' _field; do _fields+=("$_field"); done < <(
        printf '%s' "$INPUT" | jq -j "$_CCM_BG_JQ_DEFS"'
            def scalar: if type == "array" or type == "object"
                        then error("not a scalar") else tostring end;
            [ (has("workspaceRoot") | tostring),
              ((.session_id // .sessionId // "") | scalar),
              ((.cwd // "") | scalar),
              ((.permission_mode // "") | scalar),
              ((.hook_event_name // "") | scalar),
              ((.tool_name // "") | scalar),
              ((.agent_id // "") | scalar),
              ccm_bg_counted, ccm_bg_kinds ]
            | map(tostring) | join("\u0000") + "\u0000"' 2>/dev/null)
    _CCM_FIELDS_READ=""
    local _i
    for _i in 1 2 3 4 5 6; do
        while [[ "${_fields[$_i]:-}" == *$'\n' ]]; do _fields[$_i]="${_fields[$_i]%$'\n'}"; done
    done
    if (( ${#_fields[@]} == 9 )); then
        [[ "${_fields[0]}" == true ]] && return 1
        SESSION_ID="${_fields[1]}"
        _CCM_CWD="${_fields[2]}"
        PERMISSION_MODE="${_fields[3]}"
        HOOK_EVENT_NAME="${_fields[4]}"
        HOOK_TOOL_NAME="${_fields[5]}"
        HOOK_AGENT_ID="${_fields[6]}"
        HOOK_BG_REMAINING="${_fields[7]}"
        HOOK_BG_KINDS="${_fields[8]}"
        _CCM_FIELDS_READ=1
    else
        if printf '%s' "$INPUT" | jq -e 'has("workspaceRoot")' >/dev/null 2>&1; then
            return 1
        fi
        # session_id: the primary KEY. Try snake_case then camelCase —
        # upstream payload schema uses both depending on the field.
        SESSION_ID=$(printf '%s' "$INPUT" | jq -r '.session_id // .sessionId // empty' 2>/dev/null) || \
            SESSION_ID=$(printf '%s' "$INPUT" | grep -oE '"sessionI?d?_?i?d?" *: *"[^"]*"' | head -1 | sed 's/.*: *"//;s/"$//')
    fi
    # The id names files under the hook directory: only a plain token
    # (Claude's are UUIDs) is used, so a `/` or `..` cannot reach outside
    # it. ccm_core.is_safe_session_id applies the same rule.
    [[ "$SESSION_ID" =~ ^[A-Za-z0-9_-]+$ ]] || return 1
    KEY="$SESSION_ID"

    # Ignore gate. Two entry points converge on the same suppression:
    #   - launch-time `CCM_IGNORE` (drops the session marker now so
    #     later fires take the same path even if the env var is gone);
    #   - runtime `ccm ignore`, which wrote `$HOOK_DIR/<sid>.ignore`.
    # An ignored session writes no signal/event artefacts and fires no
    # desktop notifications — invisible to STATE detection. The one
    # thing that still escapes is the sidekick-attention marker: an
    # ignored Claude IS the documented Claude-as-sidekick arrangement,
    # and its permission dialog is precisely what the attention channel
    # exists to surface. The adapter keys by $TMUX_PANE and touches
    # nothing the state machine reads, so the ignore contract
    # ("aggregation, send delivery, auto-exit never see this session")
    # holds unchanged.
    if [[ -n "${CCM_IGNORE:-}" ]]; then
        : > "${HOOK_DIR}/${KEY}.ignore" 2>/dev/null || true
        _ccm_route_sidekick_attention
        return 1
    fi
    if [[ -f "${HOOK_DIR}/${KEY}.ignore" ]]; then
        _ccm_route_sidekick_attention
        return 1
    fi

    # cwd is used by `_ccm_instant_notify` to find the matching tmux
    # window for project-name lookup, and by the project-name cache
    # file. Best-effort extraction; a missing cwd is tolerable
    # (instant notification falls back to "ccm" as group name).
    if [[ -n "$_CCM_FIELDS_READ" ]]; then
        CWD="$_CCM_CWD"
    else
        CWD=$(printf '%s' "$INPUT" | jq -r '.cwd // empty' 2>/dev/null) || \
            CWD=$(printf '%s' "$INPUT" | grep -o '"cwd" *: *"[^"]*"' | head -1 | sed 's/.*: *"//;s/"$//')
    fi
    if [[ -n "$CWD" ]] && command -v realpath &>/dev/null && [[ -e "$CWD" ]]; then
        CWD=$(realpath "$CWD" 2>/dev/null) || true
    fi

    # permission_mode: optional common field on every hook payload.
    # `ccm_append_event` copies it onto the event record so the
    # dashboard / `ccm status` can surface each project's permission
    # mode. Best-effort: an absent field leaves it empty and the event
    # record omits it. Unlike the hard-coded event types this value
    # crosses from the upstream payload into our JSONL, so it is
    # sanitized to a conservative charset and length-capped — a mode
    # name will never need escaping downstream.
    if [[ -z "$_CCM_FIELDS_READ" ]]; then
        PERMISSION_MODE=$(printf '%s' "$INPUT" | jq -r '.permission_mode // empty' 2>/dev/null) || \
            PERMISSION_MODE=$(printf '%s' "$INPUT" | grep -o '"permission_mode" *: *"[^"]*"' | head -1 | sed 's/.*: *"//;s/"$//')
    fi
    PERMISSION_MODE="${PERMISSION_MODE//[^A-Za-z0-9_-]/}"
    PERMISSION_MODE="${PERMISSION_MODE:0:32}"

    # agent_id: present only when the hook fires inside a subagent
    # (Claude Code leaves it out for the main conversation). Only
    # whether it is there is used.
    if [[ -z "$_CCM_FIELDS_READ" ]]; then
        HOOK_AGENT_ID=$(printf '%s' "$INPUT" | jq -r '.agent_id // empty' 2>/dev/null) || HOOK_AGENT_ID=""
    fi

    return 0
}

# True when the hook fired inside a subagent rather than the main
# conversation. A subagent's work is not the main conversation's
# turn: background agents keep running after the main turn ends,
# and their tool calls must not mark the window BUSY.
ccm_hook_in_subagent() {
    [[ -n "${HOOK_AGENT_ID:-}" ]]
}

# A subagent's hook events are kept out of the event log and the
# signal file, which describe the main conversation: a background
# agent can outlast the main turn by many events, and the main
# conversation's own signal must not be overwritten or cleared by
# them. They have files of their own, written by subagent hooks alone:
#   <key>.agent-activity            the time of the newest tool or
#                                   lifecycle event of any subagent
#   <key>.agent-permit.<agent id>   that subagent's permission request
#                                   or denial, as a signal line, while
#                                   it waits for an answer
# A request is answered by its own agent's next event, which removes
# the file: the tool ran or failed, the agent went on after a denial,
# or it ended. Nothing the main conversation or another agent does
# answers it, and SessionEnd removes what is left. Both kinds are read
# by ccm_signals. The request carries no tool id, so an agent that
# starts another tool while one waits closes the waiting one early.

# The subagent's id as a file-name part: the id when it is a plain
# token, so it cannot reach outside the hook directory, else "unknown".
_ccm_agent_file_id() {
    if [[ "${HOOK_AGENT_ID:-}" =~ ^[A-Za-z0-9_-]{1,64}$ ]]; then
        printf '%s' "$HOOK_AGENT_ID"
    else
        printf 'unknown'
    fi
}

# A subagent asked for permission (or was denied).
# Args: $1=HOOK_DIR, $2=KEY, $3=CWD, $4=DETAIL
ccm_agent_permit() {
    local hook_dir="$1" key="$2" cwd="$3" detail="${4:-}"
    ccm_write_signal "$hook_dir" "$key" "PERMIT" "$cwd" "Subagent · $detail" \
        "${hook_dir}/${key}.agent-permit.$(_ccm_agent_file_id)"
}

# A subagent's tool or lifecycle event. No BUSY signal is written.
# Args: $1=HOOK_DIR, $2=KEY
ccm_agent_event() {
    printf '%s\n' "${EPOCHSECONDS:-$(date +%s)}" > "${1}/${2}.agent-activity" 2>/dev/null || true
    rm -f "${1}/${2}.agent-permit.$(_ccm_agent_file_id)" 2>/dev/null || true
    return 0
}

# Extract hook_event_name from Claude Code's hook payload.
# Expects `INPUT` in scope (populated by ccm_hook_init). Writes the
# event name to stdout (e.g., "PreToolUse", "Stop"); empty on failure.
# Used by on-pre-tool-use.sh (shared across 7 Claude Code events) and
# the event-log writer to dispatch on the authoritative upstream name
# rather than guessing from hook script identity.
ccm_hook_event_name() {
    local name
    if [[ -n "${_CCM_FIELDS_READ:-}" ]]; then
        printf '%s' "$HOOK_EVENT_NAME"
        return 0
    fi
    name=$(printf '%s' "$INPUT" | jq -r '.hook_event_name // empty' 2>/dev/null) || \
        name=$(printf '%s' "$INPUT" | grep -o '"hook_event_name" *: *"[^"]*"' | head -1 | sed 's/.*: *"//;s/"$//')
    printf '%s' "$name"
}

# Append a single event record to the per-project event log.
# This is the authoritative state timeline the Python detection
# layer reads; the signal files are written alongside it.
#
# Format: JSONL, append-only. One hook invocation = one line.
# Path: $HOOK_DIR/<session_id>.events.jsonl
# Schema: {"ts": <unix_seconds>, "type": "<normalized>"[, "mode": "<permission_mode>"][, "bg": <count>][, "bgk": "<kinds>"][, "cp": "<pre|post>:<trigger>"]}
#
# `type` is restricted to the normalized vocabulary:
#   prompt, pretool, posttool, subagent, compact, compacted, stop,
#   permit_req, notify_permit, notify_idle, session_end,
#   agent, agent_permit (written by earlier versions for a subagent's
#     events, which are now kept in files of their own; still read)
# (call sites use hard-coded values, so no escaping needed.)
#
# `mode` rides along when the payload carried `permission_mode`
# (extracted and sanitized by ccm_hook_init in the caller's scope).
# `bg` rides along on a `stop` when Claude Code reported background
# work still outstanding (background tasks and scheduled crons); it
# is left out when there is none. `cp` rides along on a `compact`
# (and on `compacted`, the end of a manual compaction):
# which side of the compaction it marks and what started it
# (`pre:manual`, `post:auto`, ...).
# Fields other than "type" are opaque to the detection layer —
# `derive_state_from_events` keys on "type" only; display readers use
# `ccm_signals.read_latest_permission_mode` to surface the mode badge.
#
# Atomicity: POSIX O_APPEND makes writes <PIPE_BUF (4KB) atomic
# without flock. Errors are suppressed: a write failure must not
# prevent the legacy signal-file path from running.
#
# Args: $1=HOOK_DIR, $2=KEY (Claude Code session_id), $3=TYPE (normalized event type),
#       $4=OPTIONAL count of outstanding background work (digits only),
#       $5=OPTIONAL kinds of that work, $6=OPTIONAL compaction side and trigger
ccm_append_event() {
    local hook_dir="$1" key="$2" type="$3" bg="${4:-}" bg_kinds="${5:-}" cp="${6:-}"
    local ts events_file mode extra=""
    [[ -z "$hook_dir" || -z "$key" || -z "$type" ]] && return 0
    ts=${EPOCHSECONDS:-$(date +%s)}
    events_file="${hook_dir}/${key}.events.jsonl"
    mode="${PERMISSION_MODE:-}"
    [[ -n "$mode" ]] && extra=",\"mode\":\"${mode}\""
    [[ "$bg" =~ ^[1-9][0-9]{0,5}$ ]] && extra="${extra},\"bg\":${bg}"
    # C locale, so the character class means ASCII whatever the caller's.
    local LC_ALL=C
    bg_kinds="${bg_kinds//[^A-Za-z0-9 ,_-]/}"
    [[ -n "$bg_kinds" ]] && extra="${extra},\"bgk\":\"${bg_kinds:0:200}\""
    cp="${cp//[^a-z:_-]/}"
    [[ -n "$cp" ]] && extra="${extra},\"cp\":\"${cp:0:32}\""
    printf '{"ts":%s,"type":"%s"%s}\n' "$ts" "$type" "$extra" >> "$events_file" 2>/dev/null || true
    return 0
}

# Build a human-readable tool detail string from Claude Code's hook
# payload (the Permission* hooks use this to enrich their desktop
# notification, e.g. "Bash: rm -rf ..." or "Edit: ~/src/main.rs").
# Expects `INPUT` in scope (populated by ccm_hook_init). Writes the
# formatted string to stdout; empty output means "no tool info".
# Args: $1=OPTIONAL prefix (e.g. "Denied ") prepended to the result.
ccm_hook_format_tool_detail() {
    local prefix="${1:-}"
    local tool_name tool_detail detail=""

    if [[ -n "${_CCM_FIELDS_READ:-}" ]]; then
        tool_name="$HOOK_TOOL_NAME"
    else
        tool_name=$(printf '%s' "$INPUT" | jq -r '.tool_name // empty' 2>/dev/null) || \
            tool_name=$(printf '%s' "$INPUT" | grep -o '"tool_name" *: *"[^"]*"' | head -1 | sed 's/.*: *"//;s/"$//')
    fi

    if [[ -n "$tool_name" ]]; then
        case "$tool_name" in
            Bash|bash)
                tool_detail=$(printf '%s' "$INPUT" | jq -r '.tool_input.command // empty' 2>/dev/null | head -c 60)
                ;;
            Edit|Write|Read)
                tool_detail=$(printf '%s' "$INPUT" | jq -r '.tool_input.file_path // empty' 2>/dev/null)
                tool_detail="${tool_detail/#$HOME/\~}"
                ;;
        esac
        if [[ -n "$tool_detail" ]]; then
            detail="${tool_name}: ${tool_detail}"
        else
            detail="${tool_name}"
        fi
    fi

    if [[ -n "$prefix" && -n "$detail" ]]; then
        printf '%s%s' "$prefix" "$detail"
    elif [[ -n "$prefix" ]]; then
        # Drop trailing space when there is no tool info
        printf '%s' "${prefix% }"
    else
        printf '%s' "$detail"
    fi
}

# True when the Claude that fired this hook runs in the pane whose
# process is $1: the hook's nearest `claude` ancestor is that process or
# its child. A process that only inherited `$TMUX_PANE` (an IDE or a
# daemon started from the pane, or a `claude -p` run inside the pane's
# Claude) has another nearest Claude, or none. One `ps` call.
_ccm_hook_from_pane() {
    local pane_pid="$1"
    [[ "$pane_pid" =~ ^[0-9]+$ ]] || return 1
    ps -A -o pid=,ppid=,comm= 2>/dev/null | awk -v p="$$" -v pane="$pane_pid" '
        { name = $3; for (i = 4; i <= NF; i++) name = name " " $i
          n = split(name, part, "/"); name = part[n]; sub(/^-/, "", name)
          parent[$1] = $2; comm[$1] = name }
        END {
            while (p != "" && p > 1 && !(p in seen)) {
                seen[p] = 1
                if (comm[p] == "claude") exit !(p == pane || parent[p] == pane)
                p = parent[p]
            }
            exit 1
        }'
}

# The pid of the process in `$TMUX_PANE`, or nothing.
_ccm_hook_pane_pid() {
    [[ -n "${TMUX_PANE:-}" ]] || return 0
    tmux display-message -t "$TMUX_PANE" -p '#{pane_pid}' 2>/dev/null || true
}

# The window the firing session belongs to, as
# "<window id>\t<project>\t<prev_state>", or nothing. By id, so what
# the caller writes lands on this window even if it is renumbered.
# Args: $1=CWD, $2=KEY (the firing session's id).
#
# A matching `@ccm_dir` does not prove it: hooks are user-scope, so a
# Claude Desktop, IDE or other-terminal session opened on the same
# directory fires them too. A window that knows its session
# (`@ccm_session_id`) takes only that session. One that does not yet
# takes only the Claude running in one of its own panes: `$TMUX_PANE`
# names a pane of that window and that pane's Claude fired this hook
# (`_ccm_hook_from_pane`). Anything else reaches no window; the caller
# has already written the session's own signal and events. A failed
# tmux call leaves the window unknown, and so does a window whose id
# came back empty (a leading empty field would shift the caller's read).
ccm_hook_window() {
    local cwd="$1" key="$2" windows pane_info pane_window
    windows=$(tmux list-windows -a -F '#{window_id}	#{@ccm_dir}	#{@ccm_project}	#{@ccm_prev_state}	#{@ccm_session_id}' 2>/dev/null) \
        || return 0
    if [[ -n "$key" ]] && awk -F'\t' -v d="$cwd" -v k="$key" \
            '$1!="" && $2==d && $5==k {print $1"\t"$3"\t"$4; found=1; exit} END {exit !found}' <<< "$windows"; then
        return 0
    fi
    [[ -n "${TMUX_PANE:-}" ]] || return 0
    # A pane that is gone prints " " rather than failing.
    pane_info=$(tmux display-message -t "$TMUX_PANE" -p '#{window_id} #{pane_pid}' 2>/dev/null) \
        || return 0
    pane_window=${pane_info% *}
    [[ "$pane_window" == @?* ]] || return 0
    _ccm_hook_from_pane "${pane_info##* }" || return 0
    awk -F'\t' -v d="$cwd" -v w="$pane_window" \
        '$2==d && $5=="" && $1==w {print $1"\t"$3"\t"$4; exit}' <<< "$windows"
}

# Write signal to hook file AND directly update tmux window option
# for instant status bar reflection (no polling delay).
# Args: $1=HOOK_DIR, $2=KEY (session_id), $3=STATE (BUSY/PERMIT/SHELL), $4=CWD, $5=DETAIL (optional)
#       $6=FILE (optional): write the line to this file instead of the
#       signal file, whole (through a temporary file and a rename).
ccm_write_signal() {
    local hook_dir="$1" key="$2" state="$3" cwd="$4" detail="${5:-}" file="${6:-}"
    local line

    # Write signal file (for dashboard/inject-status polling)
    # Format: "<timestamp> <state>" or "<timestamp> <state> <detail>"
    if [[ -n "$detail" ]]; then
        printf -v line '%s %s %s' "${EPOCHSECONDS:-$(date +%s)}" "$state" "$detail"
    else
        printf -v line '%s %s' "${EPOCHSECONDS:-$(date +%s)}" "$state"
    fi
    if [[ -n "$file" ]]; then
        { printf '%s' "$line" > "${file}.$$" && mv -f "${file}.$$" "$file"; } 2>/dev/null || true
    else
        printf '%s' "$line" > "${hook_dir}/${key}"
    fi

    # Direct tmux update for instant status bar reflection, in the
    # window this session belongs to (`ccm_hook_window`). Its
    # @ccm_prev_state lets the push below fire only on a real
    # transition. With no such window the signal is still written;
    # only the instant update is skipped.
    local win_target project prev_state win_info
    win_info=$(ccm_hook_window "$cwd" "$key")
    if [[ -n "$win_info" ]]; then
        IFS=$'\t' read -r win_target project prev_state <<< "$win_info"
        # Update state option. These tmux calls are best-effort: the
        # signal file is already written, and a failure must not end
        # the hook under `set -e` (`refresh-client` exits 1 when no
        # client is attached, and Claude Code then reports the hook as
        # failed and skips the push below).
        # Any state but IDLE also drops the times an IDLE spell left
        # (the completion and the auto-exit clock), in the same command
        # list, as `_set_win_state` does on the Python side.
        if [[ "$state" == "IDLE" ]]; then
            tmux set-option -wt "$win_target" @ccm_prev_state "$state" 2>/dev/null || true
        else
            tmux set-option -wt "$win_target" @ccm_prev_state "$state" \; \
                set-option -u -wt "$win_target" @ccm_completed_at \; \
                set-option -u -wt "$win_target" @ccm_idle_since 2>/dev/null || true
        fi
        # Update window name icon for instant status bar change
        if [[ -n "$project" ]]; then
            local icon
            icon=$(ccm_state_icon "$state")
            tmux rename-window -t "$win_target" "${icon} ${project}" 2>/dev/null || true
        fi

        # Instant desktop notification for PERMIT
        # (eliminates up to 3s polling delay for critical states)
        if [[ "$state" == "PERMIT" && -n "$project" ]]; then
            _ccm_instant_permit_icon "$win_target" "$project" &
            _ccm_instant_notify "PERMIT" "$project" "$detail" "$cwd" &
        else
            # Non-PERMIT transitions also benefit from forcing an
            # immediate status redraw so BUSY ↔ IDLE flips appear at
            # once instead of waiting up to status-interval.
            # The PERMIT branch above already calls refresh-client via
            # `_ccm_instant_permit_icon`, so this `else` covers BUSY
            # signal writes (PreToolUse / PostToolUse / etc.) without
            # double-refreshing.
            tmux refresh-client -S 2>/dev/null || true
        fi

        # Push the freshly written state into the rendered status bar
        # NOW. The rename-window above updates window NAMES instantly,
        # but mode 0's status-right icon and mode 2's dedicated
        # line(s) are literal text baked by inject-status — a plain
        # refresh-client redraws the STALE bake, so those surfaces
        # otherwise lag one status-interval behind the hook.
        # `inject-status --fast` re-renders from @ccm_prev_state
        # (which this function just wrote) without running detection:
        # read-only, lock-tolerant, and backgrounded so
        # hook latency is unaffected. Gated on a real state
        # TRANSITION so BUSY→BUSY bursts (PreToolUse/PostToolUse
        # pairs during rapid tool sequences) spawn nothing.
        # CCM_BIN exists for tests to stub the spawn target.
        if [[ "$prev_state" != "$state" ]]; then
            ( "${CCM_BIN:-$_CCM_HOOK_LIB_DIR/../ccm}" inject-status --fast \
                </dev/null >/dev/null 2>&1 & ) 2>/dev/null
        fi
    fi
}

# Signal inject-status to prioritize PERMIT display on next cycle.
# Instead of modifying status-right directly (which races with inject-status),
# we set a tmux option flag that inject-status reads and clears.
# Combined with window rename (already done by ccm_write_signal), this gives
# instant visual feedback via window name + fast status-right update.
_ccm_instant_permit_icon() {
    local win_target="$1" project="$2"

    # Set the flag with the window id so the reader matches this one
    # window, whatever its number is by then.
    tmux set -g @ccm-permit-pending "${win_target}" 2>/dev/null || true

    # Force tmux to redraw status bar — this triggers #(ccm inject-status)
    # if status-interval has elapsed, giving faster pickup
    tmux refresh-client -S 2>/dev/null || true
}

# Schedule a COMPLETED notification after a short grace period.
# Addresses the multi-turn Stop hook pattern: Claude Code fires Stop
# at every turn boundary (including after a tool call, not just at the
# true end of a response). A naive "notify on Stop" design sends an
# alert at the FIRST turn boundary and then silently dedups all
# subsequent completions, including the real one — users see a
# premature notification during active work and no alert when Claude
# actually finishes.
#
# Fix: write a `<key>.pending` sentinel and schedule the notification
# asynchronously. If PreToolUse or UserPromptSubmit clears the
# sentinel within `grace_sec`, we treat the Stop as a turn boundary
# and cancel. If the sentinel survives, the Stop was genuine and the
# notification fires. idle_prompt (on-notification.sh) still calls
# `_ccm_instant_notify` directly — for a real completion its
# notification arrives before this delayed check, and per-project
# dedup suppresses the follow-up.
#
# Args: $1=HOOK_DIR, $2=KEY (session_id, for the .pending sentinel),
#       $3=CWD (for notification dedup keying), $4=PROJECT_NAME,
#       $5=TARGET (the window, checked again before sending),
#       $6=GRACE_SEC (default: CCM_COMPLETION_GRACE_SEC env, or 3)
_ccm_schedule_completed_notify() {
    local hook_dir="$1" key="$2" cwd="$3" project="$4" target="$5"
    local grace="${6:-${CCM_COMPLETION_GRACE_SEC:-3}}"
    local pending="${hook_dir}/${key}.pending"
    # The pane can be marked unread only when this session runs in it;
    # that is known now, while the hook is still the Claude's child.
    local mark=""
    if _ccm_pane_labels_on && _ccm_hook_from_pane "$(_ccm_hook_pane_pid)"; then
        mark=1
    fi

    printf '%s' "${EPOCHSECONDS:-$(date +%s)}" > "$pending" 2>/dev/null

    # Detach into its own process group so the sleep survives hook
    # exit (Claude Code gives hooks a few-second timeout; the bg
    # subshell must outlive that).
    (
        sleep "$grace"
        if [[ -f "$pending" ]]; then
            rm -f "$pending" 2>/dev/null
            # The window may have taken another session meanwhile.
            if _ccm_window_still_takes "$target" "$cwd" "$key"; then
                [[ -n "$mark" ]] && _ccm_mark_unread
                _ccm_instant_notify "COMPLETED" "$project" "" "$cwd"
            fi
        fi
    ) </dev/null >/dev/null 2>&1 &
    disown 2>/dev/null || true
}

# True while window $1 still has directory $2 and knows session $3 or
# none: what the completion notification is checked against when it is
# finally sent.
_ccm_window_still_takes() {
    local target="$1" cwd="$2" key="$3" windows
    windows=$(tmux list-windows -a -F '#{window_id}	#{@ccm_dir}	#{@ccm_project}	#{@ccm_prev_state}	#{@ccm_session_id}' 2>/dev/null) \
        || return 1
    awk -F'\t' -v t="$target" -v d="$cwd" -v k="$key" \
        '$1==t && $2==d && ($5=="" || $5==k) {found=1; exit} END {exit !found}' <<< "$windows"
}

# ─── Unread replies (opt-in: `@ccm-pane-labels on`) ───
# With several agents in split panes it stops being obvious which
# pane answered last. A pane is marked when a reply completes in it
# while the user is looking elsewhere, and unmarked when they focus
# it or when the next prompt goes in; the pane border shows the mark
# (ccm.tmux adds it to `pane-border-format`). "Focused" is the only
# stand-in for "read" that ccm has.
#
# The mark is a tmux pane option rather than a file because the
# border is drawn by tmux from its own state, and because a pane
# that closes takes its mark with it.
_ccm_pane_labels_on() {
    [[ "$(tmux show-option -gqv @ccm-pane-labels 2>/dev/null)" == "on" ]]
}

# True when the user is looking at $1: some client whose terminal has
# the focus is showing it as its active pane. Asked of each client,
# because a pane has no single answer — a window linked into two
# sessions is in front for one client and not for another, and
# resolving the pane on its own picks one of them arbitrarily.
# Without `focus-events on` tmux never reports a client as focused,
# and every completed reply is marked — the safe side for a mark
# that means "you may not have seen this".
#
# A popup drawn over the pane hides it while tmux goes on reporting
# the pane as the client's active one, and tmux exposes nothing that
# says a popup is up. ccm knows about its own: while the dashboard is
# open nothing under it counts as watched. Another tool's popup
# cannot be seen from here, and a reply finishing under one goes
# unmarked.
_ccm_pane_is_watched() {
    # The pid file is where the dashboard writes it, which follows
    # `CCM_TMP_DIR` when that is set. A pid left by a dashboard that
    # crashed may since belong to something else, so the process is
    # asked what it is, as the dashboard does before trusting the file.
    # Its second line names the tmux server the dashboard is open in.
    local pane="$1" pid sock pidfile
    local dir="${CCM_TMP_DIR:-${TMPDIR:-/tmp}/ccm-${UID}}"
    for pidfile in "$dir"/dashboard.pid "$dir"/dashboard-*.pid; do
        [[ -f "$pidfile" && "$pidfile" != */dashboard-dock* ]] || continue
        pid="" sock=""
        { read -r pid; read -r sock; } < "$pidfile" 2>/dev/null || true
        [[ -z "$sock" || "$sock" == "${TMUX%,*,*}" ]] || continue
        if [[ "$pid" =~ ^[0-9]+$ ]] \
                && ps -p "$pid" -o command= 2>/dev/null | grep -q 'dashboard\.py'; then
            return 1
        fi
    done
    tmux list-clients -F '#{pane_id} #{client_flags}' 2>/dev/null \
        | grep -Eq "^${pane} (.*,)?focused(,|\$)"
}

_ccm_mark_unread() {
    [[ -n "${TMUX_PANE:-}" ]] || return 0
    _ccm_pane_labels_on || return 0
    _ccm_pane_is_watched "$TMUX_PANE" && return 0
    tmux set-option -p -t "$TMUX_PANE" @ccm_unread "${EPOCHSECONDS:-$(date +%s)}" 2>/dev/null || true
}

_ccm_clear_unread() {
    [[ -n "${TMUX_PANE:-}" ]] || return 0
    _ccm_pane_labels_on || return 0
    # Only a prompt to the pane's own Claude answers its mark.
    _ccm_hook_from_pane "$(_ccm_hook_pane_pid)" || return 0
    tmux set-option -pu -t "$TMUX_PANE" @ccm_unread 2>/dev/null || true
    tmux set-option -pu -t "$TMUX_PANE" @ccm_unread_look 2>/dev/null || true
}

# Cancel any pending COMPLETED notification for a project — called
# from hooks that indicate ongoing work (PreToolUse, UserPromptSubmit,
# SubagentStart, PreCompact, etc.). If no pending sentinel exists,
# this is a no-op.
# Args: $1=HOOK_DIR, $2=KEY
_ccm_cancel_pending_completion() {
    local hook_dir="$1" key="$2"
    if [[ -e "${hook_dir}/${key}.pending" ]]; then
        rm -f "${hook_dir}/${key}.pending" 2>/dev/null || true
    fi
}

# Send desktop notification immediately for PERMIT or COMPLETED state.
# Writes a per-project marker so inject-status can skip the duplicate
# notification for the same project. The marker is keyed on md5(cwd)
# so a Claude restart in the same directory still hits the dedup
# window (session_id keying would treat the restarted session as
# brand new and miss legitimate duplicates). Per-project scoping
# prevents project A's notification from suppressing project B's.
# Must stay in sync with `read_project_notify_marker` in ccm_signals.py.
# Args: $1=STATE (PERMIT/COMPLETED), $2=PROJECT_NAME, $3=DETAIL, $4=CWD
_ccm_instant_notify() {
    local state="$1" project="$2" detail="${3:-}" cwd="${4:-}"

    local tmp_dir="${TMPDIR:-/tmp}/ccm-${UID}"
    local marker_dir="${tmp_dir}/notified"
    mkdir -p "$marker_dir" 2>/dev/null || true
    # Per-project marker keyed on md5(cwd). Fall back to the legacy
    # global path if no cwd was supplied so older hook scripts continue
    # to function during an in-place upgrade.
    local marker
    if [[ -n "$cwd" ]]; then
        local cwd_hash
        cwd_hash=$(printf '%s' "$cwd" | md5 -q 2>/dev/null) || \
            cwd_hash=$(printf '%s' "$cwd" | md5sum 2>/dev/null | cut -d' ' -f1)
        marker="${marker_dir}/${cwd_hash}"
    else
        marker="${tmp_dir}/hook-notified"
    fi

    # Dedup: skip if the same state was already notified within 10 seconds
    # FOR THIS PROJECT. Stop and Notification(idle_prompt) both fire
    # COMPLETED a few seconds apart for the same completion event; this
    # check avoids the duplicate. Cross-project dedup is intentionally
    # NOT done here — separate projects must be able to fire their own
    # notifications independently.
    if [[ -f "$marker" ]]; then
        local content prev_ts prev_state now_ts
        content=$(cat "$marker" 2>/dev/null) || true
        prev_ts="${content%% *}"
        prev_state="${content##* }"
        now_ts=${EPOCHSECONDS:-$(date +%s)}
        # Validate the stored ts is numeric before doing arithmetic on
        # it — a corrupt/truncated marker would otherwise evaluate as 0
        # in (( )), making the age look huge and silently disabling the
        # dedup (duplicate notifications) instead of failing visibly.
        if [[ "$prev_ts" =~ ^[0-9]+$ ]] && [[ "$prev_state" == "$state" ]] \
            && (( now_ts - prev_ts < 10 )) 2>/dev/null; then
            return 0
        fi
    fi

    # Write marker BEFORE sending so a concurrent invocation sees it.
    printf '%s %s' "${EPOCHSECONDS:-$(date +%s)}" "$state" > "${marker}" 2>/dev/null

    # Check notification setting
    local notify_setting
    notify_setting=$(tmux show-option -gqv @ccm-notify 2>/dev/null) || notify_setting=""
    notify_setting="${notify_setting:-permit,completed}"
    # Explicit `return 0` on every skip path. A bare `return` would
    # inherit the preceding command's exit status (e.g. a failed `[[ ]]`
    # test), making "we decided not to notify" indistinguishable from
    # an error at the call site.
    [[ "$notify_setting" == "off" ]] && return 0

    # Check if this state's notifications are enabled
    # bash 3.2 (stock macOS /bin/bash) has no `${var,,}` — use tr so
    # the hook does not die with "Bad substitution" on stock installs.
    # PERMIT→permit, COMPLETED→completed
    local state_lower
    state_lower=$(printf '%s' "$state" | tr '[:upper:]' '[:lower:]')
    case "$notify_setting" in
        all) ;;
        *"$state_lower"*) ;;
        *) return 0 ;;
    esac

    # (Marker already written above for both hook-vs-hook and hook-vs-inject dedup.)

    # Sound setting
    local sound_setting
    sound_setting=$(tmux show-option -gqv @ccm-notify-sound 2>/dev/null) || sound_setting=""
    sound_setting="${sound_setting:-off}"

    # Icon comes from the state-meta table; body text is notification-
    # specific (not part of state metadata) so it stays inline.
    local icon title body
    icon=$(ccm_state_icon "$state")
    case "$state" in
        PERMIT)
            if [[ -n "$detail" ]]; then
                body="Permission required: ${detail}"
            else
                body="Action required — respond to the permission prompt"
            fi
            ;;
        COMPLETED)
            body="Response complete"
            ;;
        *)
            body="State changed to ${state}"
            ;;
    esac
    title="ccm ${icon} ${project}"

    # Escape for AppleScript
    title="${title//\\/\\\\}" ; title="${title//\"/\\\"}"
    body="${body//\\/\\\\}" ; body="${body//\"/\\\"}"

    # Prefer terminal-notifier when available — `-group` makes
    # repeat notifications for the same project REPLACE rather
    # than accumulate in macOS Notification Center, which prevents
    # the WindowServer / NotificationCenter CPU drain that long-
    # running ccm sessions can otherwise produce.
    #
    # Notably we do NOT pass `-sender com.apple.Terminal`: the
    # notification would be delivered under Terminal.app's bundle
    # identity, and macOS silently drops it for every user not running Terminal.app
    # (iTerm2, WezTerm, kitty, ghostty, ...). Without the flag the
    # notification flows under terminal-notifier's own bundle id,
    # which the user authorises once and is independent of which
    # terminal emulator they actually use.
    if ccm_use_terminal_notifier; then
        local tn_args=(-message "$body" -title "$title"
                       -group "ccm-${project}")
        if [[ "$sound_setting" == "on" ]]; then
            local sound_name
            sound_name=$(tmux show-option -gqv @ccm-notify-sound-name 2>/dev/null) || sound_name=""
            tn_args+=(-sound "${sound_name:-Glass}")
        fi
        terminal-notifier "${tn_args[@]}" >/dev/null 2>&1 &
    elif command -v osascript &>/dev/null; then
        local sound_opt=""
        if [[ "$sound_setting" == "on" ]]; then
            local sound_name
            sound_name=$(tmux show-option -gqv @ccm-notify-sound-name 2>/dev/null) || sound_name=""
            sound_name="${sound_name:-Glass}"
            sound_opt=" sound name \"${sound_name}\""
        fi
        osascript -e "display notification \"${body}\" with title \"${title}\"${sound_opt}" 2>/dev/null &
    elif command -v notify-send &>/dev/null; then
        notify-send "$title" "$body" 2>/dev/null &
    fi
}
