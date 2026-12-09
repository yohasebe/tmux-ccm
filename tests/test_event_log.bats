#!/usr/bin/env bats
load helpers/tmux_guard.bash
# Tests for the event log writer. Each hook script appends one JSONL
# record to $HOOK_DIR/<session_id>.events.jsonl in addition to
# writing the signal file. This suite verifies both the event-log
# append path and the signal-file write.

CCM_ROOT="$(cd "$(dirname "$BATS_TEST_FILENAME")/.." && pwd)"

load helpers/mock_tmux.bash

# Synthetic session_id used in every hook payload. session_id is the
# primary key, so we pin a fixed UUID here and inject it into each
# payload via the `_payload` helper.
TEST_SESSION_ID="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

setup() {
    # The temp roots made below must be closed to others, as ccm makes them;
    # under umask 002 ccm would rightly move them aside.
    umask 077
    SANDBOX="$(mktemp -d)"
    export TMPDIR="${SANDBOX}/tmp"
    mkdir -p "$TMPDIR"

    setup_mocks
    # mock_tmux returns non-zero for list-windows when no windows file
    # exists; under `set -o pipefail` in hook scripts the pipeline then
    # aborts. An empty windows file makes the mock return 0 with empty
    # output (matches the real tmux behaviour in an empty session).
    : > "${MOCK_STATE_DIR}/windows"

    source "${CCM_ROOT}/hooks/lib.sh"

    KEY="$TEST_SESSION_ID"
    CWD="/x/test-project"
    HOOK_DIR="${TMPDIR}/ccm-${UID}/hooks"
    mkdir -p "$HOOK_DIR"
    EVENTS_FILE="${HOOK_DIR}/${KEY}.events.jsonl"
}

# Inject session_id into a JSON payload string. Used by every
# end-to-end hook test so payloads always carry the field hooks
# require for keying.
_with_session() {
    local payload="$1"
    # Strip the trailing `}` and append the session_id field
    printf '%s,"session_id":"%s"}' "${payload%\}}" "$TEST_SESSION_ID"
}

teardown() {
    teardown_mocks
    [[ -n "$SANDBOX" && -d "$SANDBOX" ]] && rm -rf "$SANDBOX"
}

# ─── ccm_append_event() direct unit tests ───

@test "append_event: writes a single JSONL record" {
    ccm_append_event "$HOOK_DIR" "$KEY" "prompt"
    [[ -f "$EVENTS_FILE" ]]
    run wc -l < "$EVENTS_FILE"
    [[ "$output" -eq 1 ]]
}

@test "append_event: record contains ts and type fields" {
    ccm_append_event "$HOOK_DIR" "$KEY" "stop"
    run jq -r '.type' "$EVENTS_FILE"
    [[ "$output" == "stop" ]]
    # ts is a unix-seconds integer
    run jq -r '.ts | type' "$EVENTS_FILE"
    [[ "$output" == "number" ]]
}

@test "append_event: multiple calls append in order" {
    ccm_append_event "$HOOK_DIR" "$KEY" "prompt"
    ccm_append_event "$HOOK_DIR" "$KEY" "pretool"
    ccm_append_event "$HOOK_DIR" "$KEY" "stop"
    run jq -r '.type' "$EVENTS_FILE"
    [[ "${lines[0]}" == "prompt" ]]
    [[ "${lines[1]}" == "pretool" ]]
    [[ "${lines[2]}" == "stop" ]]
}

@test "append_event: includes mode field when PERMISSION_MODE set" {
    PERMISSION_MODE="acceptEdits"
    ccm_append_event "$HOOK_DIR" "$KEY" "pretool"
    run jq -r '.mode' "$EVENTS_FILE"
    [[ "$output" == "acceptEdits" ]]
}

@test "append_event: omits mode field when PERMISSION_MODE empty" {
    PERMISSION_MODE=""
    ccm_append_event "$HOOK_DIR" "$KEY" "pretool"
    run jq -r 'has("mode")' "$EVENTS_FILE"
    [[ "$output" == "false" ]]
}

@test "hook_init: extracts and sanitizes permission_mode" {
    ccm_hook_init <<< '{"session_id":"'"$TEST_SESSION_ID"'","cwd":"/x","permission_mode":"bypassPermissions"}'
    [[ "$PERMISSION_MODE" == "bypassPermissions" ]]
    # Hostile value: everything outside [A-Za-z0-9_-] is stripped so
    # the value can be embedded into the JSONL record verbatim.
    ccm_hook_init <<< '{"session_id":"'"$TEST_SESSION_ID"'","cwd":"/x","permission_mode":"we\\ird{mo:de"}'
    [[ "$PERMISSION_MODE" == "weirdmode" ]]
}

@test "hook_init: permission_mode empty when field absent" {
    ccm_hook_init <<< '{"session_id":"'"$TEST_SESSION_ID"'","cwd":"/x"}'
    [[ -z "$PERMISSION_MODE" ]]
}

# ─── CCM_IGNORE: hide a session from ccm ───

@test "hook_init: CCM_IGNORE early-exits and writes the session marker" {
    export TMUX_PANE="%5"
    run env CCM_IGNORE=1 bash -c '
        source "'"${CCM_ROOT}"'/hooks/lib.sh"
        ccm_hook_init <<< "{\"session_id\":\"'"$TEST_SESSION_ID"'\",\"cwd\":\"/x\"}"
        echo "rc=$?"
    '
    [[ "$output" == *"rc=1"* ]]                       # suppressed
    [[ -f "${HOOK_DIR}/${TEST_SESSION_ID}.ignore" ]]  # marker written
}

@test "hook_init: CCM_IGNORE stamps the @ccm_ignore pane option" {
    export TMUX_PANE="%5"
    CCM_IGNORE=1 ccm_hook_init \
        <<< '{"session_id":"'"$TEST_SESSION_ID"'","cwd":"/x"}' || true
    # mock_tmux records `set-option -p -t %5 @ccm_ignore 1` under the
    # pane's options dir.
    [[ "$(cat "${MOCK_STATE_DIR}/options/%5/@ccm_ignore" 2>/dev/null)" == "1" ]]
}

@test "hook_init: pre-existing session marker suppresses the hook" {
    : > "${HOOK_DIR}/${TEST_SESSION_ID}.ignore"
    run ccm_hook_init <<< '{"session_id":"'"$TEST_SESSION_ID"'","cwd":"/x"}'
    [[ "$status" -eq 1 ]]   # runtime-ignored → suppressed
}

@test "hook_init: normal session (no ignore) returns 0" {
    run ccm_hook_init <<< '{"session_id":"'"$TEST_SESSION_ID"'","cwd":"/x"}'
    [[ "$status" -eq 0 ]]
}

# ─── Foreign-harness gate (Grok Build reads ~/.claude/settings.json) ───

@test "hook_init: Grok Build payload is rejected (workspaceRoot discriminator)" {
    # Verbatim field shape from grok-build user-guide/10-hooks.md: the
    # camelCase sessionId would pass the dual-case extraction below,
    # so without the gate this payload would key signals and events
    # under a Grok session id.
    run ccm_hook_init <<< '{"hookEventName":"pre_tool_use","sessionId":"abc-123","cwd":"/x","workspaceRoot":"/x","permissionMode":"default","timestamp":"2026-08-05T00:00:00Z"}'
    [[ "$status" -eq 1 ]]
}

@test "on-pre-tool-use.sh: Grok payload writes no signal and no event log" {
    printf '%s' '{"hookEventName":"pre_tool_use","sessionId":"abc-123","cwd":"/x/test-project","workspaceRoot":"/x/test-project"}' \
        | bash "${CCM_ROOT}/hooks/on-pre-tool-use.sh"
    [[ ! -f "${HOOK_DIR}/abc-123" ]]
    [[ ! -f "${HOOK_DIR}/abc-123.events.jsonl" ]]
}

@test "hook_init: workspaceRoot gate does not reject Claude payloads" {
    # A Claude payload never carries workspaceRoot; assert the gate is
    # keyed on that field and not on any coincidental shape, by running
    # the richest Claude-form payload we consume.
    run ccm_hook_init <<< '{"session_id":"'"$TEST_SESSION_ID"'","cwd":"/x","permission_mode":"acceptEdits","hook_event_name":"PreToolUse"}'
    [[ "$status" -eq 0 ]]
}

@test "on-pre-tool-use.sh: CCM_IGNORE'd session writes no event log" {
    export TMUX_PANE="%5"
    printf '%s' "$(_with_session '{"hook_event_name":"PreToolUse","cwd":"/x/test-project"}')" \
        | env CCM_IGNORE=1 bash "${CCM_ROOT}/hooks/on-pre-tool-use.sh"
    [[ ! -f "$EVENTS_FILE" ]]   # no event recorded for an ignored session
}

@test "append_event: empty args are a silent no-op" {
    run ccm_append_event "" "$KEY" "prompt"
    [[ "$status" -eq 0 ]]
    run ccm_append_event "$HOOK_DIR" "" "prompt"
    [[ "$status" -eq 0 ]]
    run ccm_append_event "$HOOK_DIR" "$KEY" ""
    [[ "$status" -eq 0 ]]
    [[ ! -f "$EVENTS_FILE" ]]
}

@test "append_event: write failure does not propagate error" {
    # Directory not writable → append must still return 0 so the
    # legacy signal-file path continues to run.
    chmod 000 "$HOOK_DIR"
    run ccm_append_event "$HOOK_DIR" "$KEY" "stop"
    chmod 755 "$HOOK_DIR"
    [[ "$status" -eq 0 ]]
}

# ─── ccm_write_signal() status-bar push ───
# On a real state TRANSITION, ccm_write_signal spawns
# `ccm inject-status --fast` (backgrounded) so mode-0/2 status
# surfaces re-render from the just-written @ccm_prev_state instead
# of lagging one status-interval. Gated on transition so BUSY→BUSY
# bursts (PreToolUse/PostToolUse pairs) spawn nothing. CCM_BIN
# points the spawn at a recording stub here.

_setup_push_stub() {
    CCM_STUB_LOG="${MOCK_STATE_DIR}/push-stub.log"
    CCM_BIN="${MOCK_DIR}/bin/ccm-push-stub"
    printf '#!/usr/bin/env bash\necho "$@" >> "%s"\n' "$CCM_STUB_LOG" > "$CCM_BIN"
    chmod +x "$CCM_BIN"
    export CCM_BIN CCM_STUB_LOG
}

_wait_for_stub_log() {
    local i
    for i in $(seq 1 20); do
        [[ -s "$CCM_STUB_LOG" ]] && return 0
        sleep 0.1
    done
    return 1
}

@test "write_signal: state transition spawns inject-status push" {
    _setup_push_stub
    printf '@1\t/x/test-project\ttest-project\tIDLE\t%s\n' "$KEY" \
        > "${MOCK_STATE_DIR}/windows"
    ccm_write_signal "$HOOK_DIR" "$KEY" "BUSY" "/x/test-project"
    _wait_for_stub_log
    grep -q -- "inject-status --fast" "$CCM_STUB_LOG"
}

@test "write_signal: same-state repeat does not spawn push" {
    _setup_push_stub
    printf '@1\t/x/test-project\ttest-project\tBUSY\t%s\n' "$KEY" \
        > "${MOCK_STATE_DIR}/windows"
    ccm_write_signal "$HOOK_DIR" "$KEY" "BUSY" "/x/test-project"
    sleep 0.5
    [[ ! -s "$CCM_STUB_LOG" ]]
}

@test "write_signal: no matching window spawns nothing" {
    _setup_push_stub
    : > "${MOCK_STATE_DIR}/windows"
    ccm_write_signal "$HOOK_DIR" "$KEY" "BUSY" "/x/test-project"
    sleep 0.5
    [[ ! -s "$CCM_STUB_LOG" ]]
}

@test "write_signal: foreign session id leaves the window untouched" {
    # Hooks are user-scope: a Claude Desktop / VS Code session opened
    # on the same directory fires them too. The window's cached
    # session id disagreeing with the firing session means the prompt
    # is not in this window — no state write, no push, no
    # notification. (2.1.233 made Notification hooks fire under
    # Desktop/VS Code, turning this from theoretical into routine.)
    _setup_push_stub
    printf '@1\t/x/test-project\ttest-project\tIDLE\tother-session-uuid\n' \
        > "${MOCK_STATE_DIR}/windows"
    ccm_write_signal "$HOOK_DIR" "$KEY" "PERMIT" "/x/test-project"
    sleep 0.5
    [[ ! -s "$CCM_STUB_LOG" ]]
    # The signal file itself IS written — keyed by the firing session,
    # which no tmux reader resolves to.
    [[ -f "${HOOK_DIR}/${KEY}" ]]
}

@test "write_signal: matching session id still updates the window" {
    _setup_push_stub
    printf '@1\t/x/test-project\ttest-project\tIDLE\t%s\n' "$KEY" \
        > "${MOCK_STATE_DIR}/windows"
    ccm_write_signal "$HOOK_DIR" "$KEY" "BUSY" "/x/test-project"
    _wait_for_stub_log
    grep -q -- "inject-status --fast" "$CCM_STUB_LOG"
}

@test "write_signal: a window listed without an id is not written to" {
    printf '\t/x/test-project\ttest-project\tIDLE\t%s\n' "$KEY" \
        > "${MOCK_STATE_DIR}/windows"
    run ccm_hook_window "/x/test-project" "$KEY"
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

# ─── which window a session's events reach ───
# A window that knows its session takes only that session; one that does
# not yet takes only the Claude running in one of its own panes. Which
# pane process the firing Claude runs under is stubbed here as
# OWN_PANE_PID; `_ccm_hook_from_pane` itself is tested below on real
# processes.

_own_pane() { _ccm_hook_from_pane() { [[ "$1" == "${OWN_PANE_PID:-}" ]]; }; }

@test "write_signal: an unresolved window takes a session in its own pane" {
    _setup_push_stub
    printf '@1\t/x/test-project\ttest-project\tIDLE\t\n' > "${MOCK_STATE_DIR}/windows"
    printf '%%5\t@1\t500\n' > "${MOCK_STATE_DIR}/panes"
    _own_pane; OWN_PANE_PID=500
    TMUX_PANE=%5 ccm_write_signal "$HOOK_DIR" "$KEY" "BUSY" "/x/test-project"
    _wait_for_stub_log
    run mock_get_option "@1" "@ccm_prev_state"
    [[ "$output" == "BUSY" ]]
}

@test "write_signal: leaving IDLE drops the times the IDLE spell left" {
    _setup_push_stub
    printf '@1\t/x/test-project\ttest-project\tIDLE\t\n' > "${MOCK_STATE_DIR}/windows"
    printf '%%5\t@1\t500\n' > "${MOCK_STATE_DIR}/panes"
    tmux set-option -wt @1 @ccm_completed_at 100
    tmux set-option -wt @1 @ccm_idle_since 100
    _own_pane; OWN_PANE_PID=500
    TMUX_PANE=%5 ccm_write_signal "$HOOK_DIR" "$KEY" "SHELL" "/x/test-project"
    _wait_for_stub_log
    run mock_get_option "@1" "@ccm_idle_since"
    [[ -z "$output" ]]
    run mock_get_option "@1" "@ccm_completed_at"
    [[ -z "$output" ]]
}

@test "write_signal: staying IDLE keeps the times" {
    _setup_push_stub
    printf '@1\t/x/test-project\ttest-project\tIDLE\t\n' > "${MOCK_STATE_DIR}/windows"
    printf '%%5\t@1\t500\n' > "${MOCK_STATE_DIR}/panes"
    tmux set-option -wt @1 @ccm_completed_at 100
    tmux set-option -wt @1 @ccm_idle_since 100
    _own_pane; OWN_PANE_PID=500
    TMUX_PANE=%5 ccm_write_signal "$HOOK_DIR" "$KEY" "IDLE" "/x/test-project"
    sleep 0.5
    run mock_get_option "@1" "@ccm_idle_since"
    [[ "$output" == "100" ]]
    run mock_get_option "@1" "@ccm_completed_at"
    [[ "$output" == "100" ]]
}

@test "write_signal: a process that only inherited the window's pane reaches no window" {
    _setup_push_stub
    printf '@1\t/x/test-project\ttest-project\tIDLE\t\n' > "${MOCK_STATE_DIR}/windows"
    printf '%%5\t@1\t500\n' > "${MOCK_STATE_DIR}/panes"
    _own_pane; OWN_PANE_PID=777
    TMUX_PANE=%5 ccm_write_signal "$HOOK_DIR" "$KEY" "PERMIT" "/x/test-project"
    sleep 0.5
    run mock_get_option "@1" "@ccm_prev_state"
    [[ -z "$output" ]]
}

@test "write_signal: an unresolved window ignores a session outside tmux" {
    _setup_push_stub
    printf '@1\t/x/test-project\ttest-project\tIDLE\t\n' > "${MOCK_STATE_DIR}/windows"
    printf '%%5\t@1\t500\n' > "${MOCK_STATE_DIR}/panes"
    ( unset TMUX_PANE; ccm_write_signal "$HOOK_DIR" "$KEY" "PERMIT" "/x/test-project" )
    sleep 0.5
    [[ ! -s "$CCM_STUB_LOG" ]]
    run mock_get_option "@1" "@ccm_prev_state"
    [[ -z "$output" ]]
    [[ -f "${HOOK_DIR}/${KEY}" ]]
}

@test "write_signal: an unresolved window ignores a session in another window's pane" {
    _setup_push_stub
    printf '@1\t/x/test-project\ttest-project\tIDLE\t\n' > "${MOCK_STATE_DIR}/windows"
    printf '%%9\t@2\t900\n' > "${MOCK_STATE_DIR}/panes"
    _own_pane; OWN_PANE_PID=900
    TMUX_PANE=%9 ccm_write_signal "$HOOK_DIR" "$KEY" "BUSY" "/x/test-project"
    sleep 0.5
    run mock_get_option "@1" "@ccm_prev_state"
    [[ -z "$output" ]]
}

@test "write_signal: of two windows on one directory, the session's own is updated" {
    _setup_push_stub
    printf '@1\t/x/test-project\tfirst\tIDLE\tother-session-uuid\n@2\t/x/test-project\tsecond\tIDLE\t%s\n' "$KEY" \
        > "${MOCK_STATE_DIR}/windows"
    ccm_write_signal "$HOOK_DIR" "$KEY" "BUSY" "/x/test-project"
    _wait_for_stub_log
    run mock_get_option "@2" "@ccm_prev_state"
    [[ "$output" == "BUSY" ]]
    run mock_get_option "@1" "@ccm_prev_state"
    [[ -z "$output" ]]
}

@test "write_signal: a gone pane reaches no window" {
    _setup_push_stub
    printf '@1\t/x/test-project\ttest-project\tIDLE\t\n' > "${MOCK_STATE_DIR}/windows"
    printf '%%5\t@1\t500\n' > "${MOCK_STATE_DIR}/panes"
    _own_pane; OWN_PANE_PID=900
    TMUX_PANE=%77 ccm_write_signal "$HOOK_DIR" "$KEY" "BUSY" "/x/test-project"
    sleep 0.5
    run mock_get_option "@1" "@ccm_prev_state"
    [[ -z "$output" ]]
}

@test "hook_window: a window that knows another session is not this session's" {
    printf '@1\t/x/test-project\ttest-project\t\tother-session-uuid\n' > "${MOCK_STATE_DIR}/windows"
    run ccm_hook_window "/x/test-project" "$KEY"
    [[ -z "$output" ]]
    run ccm_hook_window "/x/test-project" "other-session-uuid"
    [[ "$output" == $'@1\ttest-project\t' ]]
}

@test "on-stop.sh: no completion for a session outside the window" {
    printf '@1\t/x/test-project\ttest-project\t\tother-session-uuid\n' > "${MOCK_STATE_DIR}/windows"
    run _run_hook on-stop.sh '{"hook_event_name":"Stop","cwd":"/x/test-project"}'
    [[ "$status" -eq 0 ]]
    [[ ! -e "${HOOK_DIR}/${KEY}.pending" ]]
}

@test "hook_from_pane: on real processes, only the pane's own Claude counts" {
    # `claude` here is bash under that name, started from a "pane"
    # process whose pid is recorded; the check runs inside it.
    local fake="${BATS_TEST_TMPDIR}/fake" pid="${BATS_TEST_TMPDIR}/pane.pid"
    mkdir -p "$fake"
    ln -s "$(command -v bash)" "$fake/claude"
    local check='source "$1/hooks/lib.sh"; _ccm_hook_from_pane "$(cat "$2")" && echo yes || echo no'
    run bash -c 'echo $$ > "$2"; "$3/claude" -c "$4" _ "$1" "$2"; true' _ "$CCM_ROOT" "$pid" "$fake" "$check"
    [[ "$output" == "yes" ]]
    # A Claude started by the pane's Claude is not the pane's Claude
    # (`; true` keeps each bash from replacing itself with its command).
    run bash -c 'echo $$ > "$2"; "$3/claude" -c "\"$3/claude\" -c \"\$1\" _ \"\$2\" \"\$3\"; true" _ "$4" "$1" "$2"; true' \
        _ "$CCM_ROOT" "$pid" "$fake" "$check"
    [[ "$output" == "no" ]]
    # Another pane's process is not this Claude's pane.
    run bash -c 'echo 1 > "$2"; "$3/claude" -c "$4" _ "$1" "$2"; true' _ "$CCM_ROOT" "$pid" "$fake" "$check"
    [[ "$output" == "no" ]]
}

@test "completion: checked again when sent, against the window's session" {
    local sent="${BATS_TEST_TMPDIR}/sent"
    _ccm_instant_notify() { touch "$sent"; }
    printf '@1\t/x/test-project\ttest-project\t\t%s\n' "$KEY" > "${MOCK_STATE_DIR}/windows"
    _ccm_schedule_completed_notify "$HOOK_DIR" "$KEY" "/x/test-project" "test-project" "@1" 1
    local job=$!
    # The window takes a new session before the notification goes out.
    printf '@1\t/x/test-project\ttest-project\t\tnew-session\n' > "${MOCK_STATE_DIR}/windows"
    local i; for i in $(seq 1 50); do kill -0 "$job" 2>/dev/null || break; sleep 0.1; done
    [[ ! -e "$sent" ]]
    # Unchanged, it goes out.
    printf '@1\t/x/test-project\ttest-project\t\t%s\n' "$KEY" > "${MOCK_STATE_DIR}/windows"
    _ccm_schedule_completed_notify "$HOOK_DIR" "$KEY" "/x/test-project" "test-project" "@1" 0
    for i in $(seq 1 50); do [[ -e "$sent" ]] && break; sleep 0.1; done
    [[ -e "$sent" ]]
}

@test "on-pre-tool-use.sh: tmux calls that fail do not fail the hook" {
    # Real tmux: `refresh-client` exits 1 with no client attached.
    _setup_push_stub
    printf '@1\t/x/test-project\ttest-project\tIDLE\t%s\n' "$KEY" \
        > "${MOCK_STATE_DIR}/windows"
    printf 'refresh-client\nset-option\nrename-window\n' > "${MOCK_STATE_DIR}/fail"
    run _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PreCompact","cwd":"/x/test-project"}'
    [[ "$status" -eq 0 ]]
    _wait_for_stub_log
    grep -q -- "inject-status --fast" "$CCM_STUB_LOG"
}

@test "write_signal: a PERMIT with failing tmux calls still returns 0" {
    _setup_push_stub
    printf '@1\t/x/test-project\ttest-project\tIDLE\t%s\n' "$KEY" \
        > "${MOCK_STATE_DIR}/windows"
    printf 'refresh-client\nset-option\nset\nrename-window\n' > "${MOCK_STATE_DIR}/fail"
    run bash -c 'set -euo pipefail; source "$1/hooks/lib.sh"; _ccm_instant_notify() { :; }; ccm_write_signal "$2" "$3" PERMIT /x/test-project "Bash: ls"; wait; echo done' \
        _ "$CCM_ROOT" "$HOOK_DIR" "$KEY"
    [[ "$status" -eq 0 ]]
    [[ "$output" == *done* ]]
}

@test "on-pre-tool-use.sh: a failed window listing does not fail the hook" {
    printf 'list-windows\n' > "${MOCK_STATE_DIR}/fail"
    run _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PreCompact","cwd":"/x/test-project"}'
    [[ "$status" -eq 0 ]]
    [[ -f "${HOOK_DIR}/${KEY}" ]]
}

@test "on-permission-request.sh: a failed window listing does not fail the hook" {
    printf 'list-windows\n' > "${MOCK_STATE_DIR}/fail"
    run _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","tool_name":"Bash"}'
    [[ "$status" -eq 0 ]]
    run cat "${HOOK_DIR}/${KEY}"
    [[ "$output" == *PERMIT* ]]
}

@test "on-stop.sh: a failed window listing does not fail the hook" {
    printf 'list-windows\n' > "${MOCK_STATE_DIR}/fail"
    run _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project"}'
    [[ "$status" -eq 0 ]]
    run _latest_type
    [[ "$output" == "stop" ]]
}

@test "write_signal: a listing that fails after printing updates no window" {
    _setup_push_stub
    printf '@1\t/x/test-project\ttest-project\tIDLE\t%s\n' "$KEY" \
        > "${MOCK_STATE_DIR}/windows"
    : > "${MOCK_STATE_DIR}/windows-then-fail"
    ccm_write_signal "$HOOK_DIR" "$KEY" "BUSY" "/x/test-project"
    sleep 0.5
    [[ ! -s "$CCM_STUB_LOG" ]]
    run mock_get_option "@1" "@ccm_prev_state"
    [[ -z "$output" ]]
}

@test "hook_window: a listing that fails after printing gives no window" {
    printf '@1\t/x/test-project\ttest-project\t\t%s\n' "$KEY" \
        > "${MOCK_STATE_DIR}/windows"
    : > "${MOCK_STATE_DIR}/windows-then-fail"
    run ccm_hook_window "/x/test-project" "$KEY"
    [[ "$status" -eq 0 ]]
    [[ -z "$output" ]]
}

@test "instant_permit_icon: failing tmux calls still return 0" {
    printf 'set\nrefresh-client\n' > "${MOCK_STATE_DIR}/fail"
    run bash -c 'set -euo pipefail; source "$1/hooks/lib.sh"; _ccm_instant_permit_icon @1 test-project; echo done' \
        _ "$CCM_ROOT"
    [[ "$status" -eq 0 ]]
    [[ "$output" == *done* ]]
}

# ─── hook_event_name() helper ───

@test "hook_event_name: extracts from JSON payload" {
    INPUT='{"hook_event_name":"PreToolUse","cwd":"/x"}'
    run ccm_hook_event_name
    [[ "$output" == "PreToolUse" ]]
}

@test "hook_event_name: empty when field absent" {
    INPUT='{"cwd":"/x"}'
    run ccm_hook_event_name
    [[ -z "$output" ]]
}

# ─── End-to-end: each hook script emits the right event type ───
#
# Invoke each script with a minimal Claude Code-shaped JSON payload
# and verify the resulting event log line.

_run_hook() {
    local script="$1" payload="$2"
    # Hook scripts resolve TMPDIR and write under $TMPDIR/ccm-$UID/hooks,
    # so the sandbox TMPDIR from setup() is already in effect.
    # All payloads are augmented with the test session_id since hooks
    # key on it.
    printf '%s' "$(_with_session "$payload")" | bash "${CCM_ROOT}/hooks/${script}"
}

_latest_type() {
    jq -rs '.[-1].type' "$EVENTS_FILE"
}

@test "on-prompt-submit.sh: emits prompt event" {
    _run_hook on-prompt-submit.sh \
        '{"hook_event_name":"UserPromptSubmit","cwd":"/x/test-project"}'
    run _latest_type
    [[ "$output" == "prompt" ]]
}

@test "on-pre-tool-use.sh: PreToolUse -> pretool" {
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PreToolUse","cwd":"/x/test-project"}'
    run _latest_type
    [[ "$output" == "pretool" ]]
}

@test "on-pre-tool-use.sh: payload permission_mode lands on event record" {
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PreToolUse","cwd":"/x/test-project","permission_mode":"acceptEdits"}'
    run jq -rs '.[-1].mode' "$EVENTS_FILE"
    [[ "$output" == "acceptEdits" ]]
}

@test "on-pre-tool-use.sh: PostToolUse -> posttool" {
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostToolUse","cwd":"/x/test-project"}'
    run _latest_type
    [[ "$output" == "posttool" ]]
}

@test "on-pre-tool-use.sh: SubagentStart -> subagent" {
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"SubagentStart","cwd":"/x/test-project"}'
    run _latest_type
    [[ "$output" == "subagent" ]]
}

@test "on-pre-tool-use.sh: a subagent's tool event stays out of the log, no BUSY signal" {
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PreToolUse","cwd":"/x/test-project","agent_id":"a1"}'
    [[ ! -f "$EVENTS_FILE" ]]
    [[ ! -f "${HOOK_DIR}/${KEY}" ]]
}

@test "on-pre-tool-use.sh: a subagent's tool event records its time" {
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PreToolUse","cwd":"/x/test-project","agent_id":"a1"}'
    run cat "${HOOK_DIR}/${KEY}.agent-activity"
    [[ "$output" =~ ^[0-9]+$ ]]
}

@test "on-pre-tool-use.sh: a subagent's tool event leaves a Stop's cleared signal cleared" {
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project"}'
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostToolUse","cwd":"/x/test-project","agent_id":"a1"}'
    run _latest_type
    [[ "$output" == "stop" ]]
    [[ ! -f "${HOOK_DIR}/${KEY}" ]]
}

@test "subagent requests and events keep the main conversation's last event in the log" {
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project"}'
    for _ in 1 2 3 4 5 6 7 8 9 10 11 12; do
        _run_hook on-permission-request.sh \
            '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"a1"}'
        _run_hook on-pre-tool-use.sh \
            '{"hook_event_name":"PostToolUse","cwd":"/x/test-project","agent_id":"a1"}'
    done
    run wc -l < "$EVENTS_FILE"
    [[ "$output" -eq 1 ]]
}

@test "on-permission-request.sh: a subagent's request is written to its own file" {
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"a1","tool_name":"Bash"}'
    run cut -d' ' -f2- "${HOOK_DIR}/${KEY}.agent-permit.a1"
    [[ "$output" == "PERMIT Subagent · Bash" ]]
}

@test "on-permission-request.sh: a subagent's request stays out of the log and the signal" {
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"a1"}'
    [[ ! -f "$EVENTS_FILE" ]]
    [[ ! -f "${HOOK_DIR}/${KEY}" ]]
}

@test "on-permission-request.sh: a subagent's request still updates the window at once" {
    _setup_push_stub
    mkdir -p "${MOCK_STATE_DIR}/options/global"
    printf 'off' > "${MOCK_STATE_DIR}/options/global/@ccm-notify"
    printf '@1\t/x/test-project\ttest-project\tIDLE\t%s\n' "$KEY" > "${MOCK_STATE_DIR}/windows"
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"a1"}'
    run cat "${MOCK_STATE_DIR}/options/@1/@ccm_prev_state"
    [[ "$output" == "PERMIT" ]]
}

@test "on-permission-denied.sh: a subagent's denial is written to its own file" {
    _run_hook on-permission-denied.sh \
        '{"hook_event_name":"PermissionDenied","cwd":"/x/test-project","agent_id":"a1"}'
    run cut -d' ' -f2 "${HOOK_DIR}/${KEY}.agent-permit.a1"
    [[ "$output" == "PERMIT" ]]
    [[ ! -f "$EVENTS_FILE" ]]
}

@test "on-permission-request.sh: the main conversation's request stays permit_req" {
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project"}'
    run _latest_type
    [[ "$output" == "permit_req" ]]
    run find "$HOOK_DIR" -name "${KEY}.agent-permit*"
    [[ -z "$output" ]]
}

@test "on-pre-tool-use.sh: a subagent event keeps the main conversation's PERMIT signal" {
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project"}'
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"a1"}'
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PreToolUse","cwd":"/x/test-project","agent_id":"a1"}'
    run cut -d' ' -f2 "${HOOK_DIR}/${KEY}"
    [[ "$output" == "PERMIT" ]]
}

@test "on-pre-tool-use.sh: a subagent's event leaves a scheduled completion alone" {
    : > "${HOOK_DIR}/${KEY}.pending"
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostToolUse","cwd":"/x/test-project","agent_id":"a1"}'
    [[ -f "${HOOK_DIR}/${KEY}.pending" ]]
}

@test "on-pre-tool-use.sh: a main event cancels a scheduled completion" {
    : > "${HOOK_DIR}/${KEY}.pending"
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostToolUse","cwd":"/x/test-project"}'
    [[ ! -f "${HOOK_DIR}/${KEY}.pending" ]]
}

@test "on-permission-request.sh: a subagent's request leaves no temporary file" {
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"a1"}'
    run find "$HOOK_DIR" -name "${KEY}.agent-permit.a1.*"
    [[ -z "$output" ]]
}

@test "on-pre-tool-use.sh: the same subagent's next event answers its request" {
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"a1"}'
    [[ -f "${HOOK_DIR}/${KEY}.agent-permit.a1" ]]
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostToolUse","cwd":"/x/test-project","agent_id":"a1"}'
    [[ ! -f "${HOOK_DIR}/${KEY}.agent-permit.a1" ]]
}

@test "on-pre-tool-use.sh: the same subagent's end answers its request" {
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"a1"}'
    [[ -f "${HOOK_DIR}/${KEY}.agent-permit.a1" ]]
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"SubagentStop","cwd":"/x/test-project","agent_id":"a1"}'
    [[ ! -f "${HOOK_DIR}/${KEY}.agent-permit.a1" ]]
}

@test "on-pre-tool-use.sh: another subagent's event leaves the request waiting" {
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"a1"}'
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostToolUse","cwd":"/x/test-project","agent_id":"b2"}'
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"SubagentStop","cwd":"/x/test-project","agent_id":"b2"}'
    [[ -f "${HOOK_DIR}/${KEY}.agent-permit.a1" ]]
}

@test "two subagents' requests wait side by side" {
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"a1"}'
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"b2"}'
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostToolUse","cwd":"/x/test-project","agent_id":"b2"}'
    [[ -f "${HOOK_DIR}/${KEY}.agent-permit.a1" ]]
    [[ ! -f "${HOOK_DIR}/${KEY}.agent-permit.b2" ]]
}

@test "the main conversation going on leaves a subagent's request waiting" {
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"a1"}'
    _run_hook on-prompt-submit.sh \
        '{"hook_event_name":"UserPromptSubmit","cwd":"/x/test-project"}'
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostToolUse","cwd":"/x/test-project"}'
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project"}'
    [[ -f "${HOOK_DIR}/${KEY}.agent-permit.a1" ]]
}

@test "on-session-end.sh: removes the subagent requests left waiting" {
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"a1"}'
    printf '1 PERMIT' > "${HOOK_DIR}/${KEY}.agent-permit"
    printf '1 PERMIT' > "${HOOK_DIR}/other.agent-permit.a1"
    _run_hook on-session-end.sh \
        '{"hook_event_name":"SessionEnd","cwd":"/x/test-project"}'
    [[ ! -f "${HOOK_DIR}/${KEY}.agent-permit.a1" ]]
    [[ ! -f "${HOOK_DIR}/${KEY}.agent-permit" ]]
    [[ -f "${HOOK_DIR}/other.agent-permit.a1" ]]
}

@test "on-permission-request.sh: an agent id that is not a plain token names no path" {
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"../x"}'
    [[ -f "${HOOK_DIR}/${KEY}.agent-permit.unknown" ]]
    run find "$HOOK_DIR/.." -maxdepth 1 -name "x"
    [[ -z "$output" ]]
}

@test "on-permission-request.sh: a subagent's request is filed by agent without the one-jq field read too" {
    jq() {
        if [[ "$*" == *'join("\u0000")'* ]]; then return 1; fi
        command jq "$@"
    }
    export -f jq
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","agent_id":"a1"}'
    unset -f jq
    [[ -f "${HOOK_DIR}/${KEY}.agent-permit.a1" ]]
}

@test "on-pre-tool-use.sh: subagent id is read without the one-jq field read too" {
    jq() {
        if [[ "$*" == *'join("\u0000")'* ]]; then return 1; fi
        command jq "$@"
    }
    export -f jq
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PreToolUse","cwd":"/x/test-project","agent_id":"a1"}'
    unset -f jq
    [[ ! -f "$EVENTS_FILE" ]]
    [[ -f "${HOOK_DIR}/${KEY}.agent-activity" ]]
}

@test "on-pre-tool-use.sh: PreCompact -> compact" {
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PreCompact","cwd":"/x/test-project"}'
    run _latest_type
    [[ "$output" == "compact" ]]
}

@test "on-pre-tool-use.sh: a compaction records its side and trigger" {
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PreCompact","cwd":"/x/test-project","trigger":"manual"}'
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostCompact","cwd":"/x/test-project","trigger":"auto"}'
    run jq -r '.cp' "$EVENTS_FILE"
    [[ "$output" == $'pre:manual\npost:auto' ]]
}

@test "on-pre-tool-use.sh: an unknown compaction trigger reads as unknown" {
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostCompact","cwd":"/x/test-project","trigger":"auto2"}'
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostCompact","cwd":"/x/test-project","trigger":["manual"]}'
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostCompact","cwd":"/x/test-project","trigger":"auto\n"}'
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PreCompact","cwd":"/x/test-project"}'
    run jq -r '.cp' "$EVENTS_FILE"
    [[ "$output" == $'post:unknown\npost:unknown\npost:unknown\npre:unknown' ]]
}

@test "on-pre-tool-use.sh: other events carry no compaction field" {
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PreToolUse","cwd":"/x/test-project","trigger":"manual"}'
    run jq -r 'has("cp")' "$EVENTS_FILE"
    [[ "$output" == "false" ]]
}

@test "on-pre-tool-use.sh: the end of a manual compaction is compacted and BUSY" {
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostCompact","cwd":"/x/test-project","trigger":"manual"}'
    run jq -r '.type + " " + .cp' "$EVENTS_FILE"
    [[ "$output" == "compacted post:manual" ]]
    run cat "${HOOK_DIR}/${KEY}"
    [[ "$output" == *BUSY* ]]
}

@test "on-pre-tool-use.sh: other compaction sides keep compact and BUSY" {
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PreCompact","cwd":"/x/test-project","trigger":"manual"}'
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostCompact","cwd":"/x/test-project","trigger":"auto"}'
    _run_hook on-pre-tool-use.sh \
        '{"hook_event_name":"PostCompact","cwd":"/x/test-project"}'
    run jq -r '.type' "$EVENTS_FILE"
    [[ "$output" == $'compact\ncompact\ncompact' ]]
    run cat "${HOOK_DIR}/${KEY}"
    [[ "$output" == *BUSY* ]]
}

@test "on-stop.sh: emits stop event and removes signal file" {
    # Pre-populate the signal file so we can observe the stop-path
    # delete behaviour alongside the event append.
    printf '0 BUSY' > "${HOOK_DIR}/${KEY}"
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project"}'
    run _latest_type
    [[ "$output" == "stop" ]]
    [[ ! -f "${HOOK_DIR}/${KEY}" ]]
}

@test "on-stop.sh: a stop reporting background work carries its count" {
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","permission_mode":"auto","background_tasks":[{"id":"t1","type":"shell"}],"session_crons":[{"id":"c1"}]}'
    run jq -c '.' "$EVENTS_FILE"
    [[ "$output" =~ ^\{\"ts\":[0-9]+,\"type\":\"stop\",\"mode\":\"auto\",\"bg\":2,\"bgk\":\"shell,cron\"\}$ ]]
}

@test "on-stop.sh: Claude Code's own upkeep is recorded but not counted" {
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[{"id":"d1","type":"dream"},{"id":"a1","type":"auto-mode scan"},{"id":"m1","type":"memory import"}]}'
    run jq -r 'has("bg")' "$EVENTS_FILE"
    [[ "$output" == "false" ]]
    run jq -r '.bgk' "$EVENTS_FILE"
    [[ "$output" == "dream,auto-mode scan,memory import" ]]
    run cat "${HOOK_DIR}/${KEY}.stop-bg"
    [[ "$output" == "0" ]]
}

@test "on-stop.sh: upkeep beside real work counts only the real work" {
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[{"id":"d1","type":"dream"},{"id":"s1","type":"subagent"}]}'
    run jq -r '.bg' "$EVENTS_FILE"
    [[ "$output" == "1" ]]
    run jq -r '.bgk' "$EVENTS_FILE"
    [[ "$output" == "dream,subagent" ]]
}

@test "on-stop.sh: a published Artifact's watch is recorded but not counted" {
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[{"id":"w1","type":"monitor","status":"running","description":"live updates for artifact https://claude.ai/artifact/abc (auto-armed on publish)"},{"id":"w2","type":"monitor","status":"running","description":"presence on artifact https://claude.ai/artifact/abc"}]}'
    run jq -r 'has("bg")' "$EVENTS_FILE"
    [[ "$output" == "false" ]]
    run jq -r '.bgk' "$EVENTS_FILE"
    [[ "$output" == "artifact watch,artifact watch" ]]
    run cat "${HOOK_DIR}/${KEY}.stop-bg"
    [[ "$output" == "0" ]]
}

@test "on-stop.sh: a monitor that only resembles an Artifact's watch still counts" {
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[{"id":"m1","type":"monitor","description":"live updates for artifact x","server":"srv","tool":"watch"},{"id":"m2","type":"monitor","description":"tail the build log"},{"id":"m3","type":"shell","description":"live updates for artifact y"},{"id":"m4","type":"monitor"},{"id":"m5","type":"monitor","description":"live updates for artifact z","server":"srv"},{"id":"m6","type":"monitor","description":"presence on artifact z","tool":"watch"},{"id":"m7","type":"monitor","description":["live updates for artifact z"]},{"id":"m8","type":"artifact watch"}]}'
    run jq -r '.bg' "$EVENTS_FILE"
    [[ "$output" == "8" ]]
    run jq -r '.bgk' "$EVENTS_FILE"
    [[ "$output" == "monitor,monitor,shell,monitor,monitor,monitor,monitor,artifact watch" ]]
}

@test "on-stop.sh: a kind outside the recorded characters is cut to them" {
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[{"id":"x","type":"we\"ird}"}]}'
    run jq -r '.bg' "$EVENTS_FILE"
    [[ "$output" == "1" ]]
    run jq -r '.bgk' "$EVENTS_FILE"
    [[ "$output" == "weird" ]]
}

@test "on-stop.sh: work without a kind is recorded as unknown, in ASCII only" {
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[{"id":"x"},"y",{"id":"z","type":"é shell"}]}'
    run jq -r '.bg' "$EVENTS_FILE"
    [[ "$output" == "3" ]]
    run jq -r '.bgk' "$EVENTS_FILE"
    [[ "$output" == "unknown,unknown, shell" ]]
}

@test "ccm_append_event: kinds keep ASCII only under a UTF-8 locale, in any bash" {
    # bash 3.2 (macOS /bin/bash) lets a UTF-8 locale widen [^A-Za-z];
    # check every bash at hand, not only the one running the tests.
    local sh out
    for sh in /bin/bash "$(command -v bash)"; do
        [[ -x "$sh" ]] || continue
        rm -f "$EVENTS_FILE"
        LC_ALL=en_US.UTF-8 "$sh" -c 'source "$1/hooks/lib.sh"; ccm_append_event "$2" "$3" stop 1 "é shell"' \
            _ "$CCM_ROOT" "$HOOK_DIR" "$KEY"
        out=$(jq -r '.bgk' "$EVENTS_FILE")
        [[ "$out" == " shell" ]] || { echo "$sh: $out"; return 1; }
    done
}

@test "on-stop.sh: keeps the newest count beside the log" {
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[{"id":"t1"}]}'
    run cat "${HOOK_DIR}/${KEY}.stop-bg"
    [[ "$output" == "1" ]]
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[]}'
    run cat "${HOOK_DIR}/${KEY}.stop-bg"
    [[ "$output" == "0" ]]
}

@test "on-stop.sh: lists the counted work for the dashboard" {
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[{"id":"t1","type":"shell","description":"Wait for the review","command":"until x; do sleep 120; done"},{"id":"t2","type":"shell","description":"","command":"npm\nrun dev"},{"id":"d1","type":"dream","description":"dreaming"},{"id":"w1","type":"monitor","description":"live updates for artifact a (auto-armed on publish)"}],"session_crons":[{"id":"c1","prompt":"check CI"}]}'
    local f="${HOOK_DIR}/${KEY}.stop-bg-tasks"
    run jq -c '[.tasks[] | [.id, .kind, .label]]' "$f"
    [[ "$output" == '[["t1","shell","Wait for the review"],["t2","shell",""],["c1","cron",""]]' ]]
    run jq -r '[.tasks[].since | type == "number" and . > 1700000000] | all' "$f"
    [[ "$output" == "true" ]]
}

@test "on-stop.sh: a description that may carry a secret is not kept" {
    local d colon=":" at="@"
    # The URL is put together here so the file never holds the shape.
    for d in "Fetch https://alice${colon}hunter2${at}example.test/status" \
             'Run deploy --password shortsecret' \
             'Use {"password":"jsonsecret"}' \
             'Deploy password="correct horse battery staple" now' \
             'curl -H Bearer eyJhbGciOiJIUzI1NiJ9xyz' \
             'Use ghp_ABCdef1234567890 here' \
             'sha 9f86d081884c7d659a2feaa0c55ad015' \
             'Authorization: Basic xyz' \
             'Deploy API_TOKEN=shortsecret' \
             'Run --client-secret shortsecret' \
             "Use {'password': 'hunter2'}" \
             'Set access_token=shortsecret' \
             'Run --access-token shortsecret'; do
        _run_hook on-stop.sh "$(jq -nc --arg d "$d" \
            '{hook_event_name: "Stop", cwd: "/x/test-project",
              background_tasks: [{id: "t1", type: "shell", description: $d, command: "x"}]}')"
        run jq -r '.tasks[0].label' "${HOOK_DIR}/${KEY}.stop-bg-tasks"
        [[ "$output" == "" ]] || { echo "kept: $d"; return 1; }
    done
}

@test "on-stop.sh: an ordinary description is kept as written" {
    local d
    for d in 'Run basic tests for login' 'Run task-runner tests' \
             'Check bypass: enabled' 'Run the auth tests for token refresh' \
             'Fix token handling: retry on 401' 'Run npm run dev at http://localhost:3000' \
             'Set tokenizer=fast'; do
        _run_hook on-stop.sh "$(jq -nc --arg d "$d" \
            '{hook_event_name: "Stop", cwd: "/x/test-project",
              background_tasks: [{id: "t1", type: "shell", description: $d}]}')"
        run jq -r '.tasks[0].label' "${HOOK_DIR}/${KEY}.stop-bg-tasks"
        [[ "$output" == "$d" ]] || { echo "changed: $d -> $output"; return 1; }
    done
}

@test "on-stop.sh: a task reported again keeps the time it was first reported" {
    local f="${HOOK_DIR}/${KEY}.stop-bg-tasks"
    printf '%s\n' '{"v":1,"tasks":[{"id":"t1","kind":"shell","label":"old","since":100},{"id":"t2","kind":"subagent","label":"x","since":200}]}' > "$f"
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[{"id":"t1","type":"shell","description":"new"},{"id":"t2","type":"shell","description":"same id, other kind"},{"id":"t3","type":"shell"}]}'
    run jq -r '.tasks[0].since' "$f"
    [[ "$output" == "100" ]]
    run jq -r '.tasks[0].label' "$f"
    [[ "$output" == "new" ]]
    run jq -r '.tasks[1].since > 200 and .tasks[2].since > 200' "$f"
    [[ "$output" == "true" ]]
}

@test "on-stop.sh: a new task's age starts at its launch in the transcript" {
    local t="${SANDBOX}/transcript.jsonl"
    printf '%s\n' '{"type":"user","timestamp":"2026-01-01T01:00:00.500Z","toolUseResult":{"backgroundTaskId":"t1"}}' > "$t"
    printf '%s\n' '{"type":"user","timestamp":"2026-01-01T02:00:00.000Z","toolUseResult":{"agentId":"t2"}}' >> "$t"
    printf '%s\n' '{"type":"user","timestamp":"2999-01-01T00:00:00.000Z","toolUseResult":{"backgroundTaskId":"t3"}}' >> "$t"
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","transcript_path":"'"$t"'","background_tasks":[{"id":"t1","type":"shell"},{"id":"t2","type":"subagent"},{"id":"t3","type":"shell"},{"id":"t4","type":"shell"}]}'
    local f="${HOOK_DIR}/${KEY}.stop-bg-tasks"
    run jq -r '.tasks[0].since' "$f"
    [[ "$output" == "1767229200" ]]
    run jq -r '.tasks[1].since' "$f"
    [[ "$output" == "1767232800" ]]
    run jq -r '.tasks[2].since < 2000000000 and .tasks[2].since > 1700000000' "$f"
    [[ "$output" == "true" ]]
    run jq -r '.tasks[3].since > 1767232800' "$f"
    [[ "$output" == "true" ]]
}

@test "on-stop.sh: a task already listed keeps its time over the transcript" {
    local t="${SANDBOX}/transcript.jsonl"
    printf '%s\n' '{"type":"user","timestamp":"2026-01-01T01:00:00.000Z","toolUseResult":{"backgroundTaskId":"t1"}}' > "$t"
    local f="${HOOK_DIR}/${KEY}.stop-bg-tasks"
    printf '%s\n' '{"v":1,"tasks":[{"id":"t1","kind":"shell","label":"x","since":100}]}' > "$f"
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","transcript_path":"'"$t"'","background_tasks":[{"id":"t1","type":"shell"}]}'
    run jq -r '.tasks[0].since' "$f"
    [[ "$output" == "100" ]]
}

@test "on-stop.sh: a line naming the task without a readable timestamp is passed over" {
    local t="${SANDBOX}/transcript.jsonl"
    printf '%s\n' '{"type":"queue-operation","content":"t1"}' > "$t"
    printf '%s\n' '{"type":"queue-operation","content":"\"t1\""}' >> "$t"
    printf '%s\n' '{"type":"queue-operation","content":"t1","timestamp":null}' >> "$t"
    printf '%s\n' '{"type":"queue-operation","content":"t1","timestamp":"yesterday"}' >> "$t"
    printf '%s\n' '{"type":"progress","data":{"id":"t1","timestamp":"2025-01-01T00:00:00.000Z"}}' >> "$t"
    printf '%s\n' '{"type":"user","timestamp":"2026-01-01T01:00:00.000Z","toolUseResult":{"backgroundTaskId":"t1"}}' >> "$t"
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","transcript_path":"'"$t"'","background_tasks":[{"id":"t1","type":"shell"}]}'
    run jq -r '.tasks[0].since' "${HOOK_DIR}/${KEY}.stop-bg-tasks"
    [[ "$output" == "1767229200" ]]
}

@test "on-stop.sh: a line too long to be a launch result is skipped" {
    local t="${SANDBOX}/transcript.jsonl"
    jq -nc '{type: "user", timestamp: "2025-01-01T00:00:00.000Z", id: "t1", pad: ("x" * 200000)}' > "$t"
    printf '%s\n' '{"type":"user","timestamp":"2026-01-01T01:00:00.000Z","toolUseResult":{"backgroundTaskId":"t1"}}' >> "$t"
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","transcript_path":"'"$t"'","background_tasks":[{"id":"t1","type":"shell"}]}'
    run jq -r '.tasks[0].since' "${HOOK_DIR}/${KEY}.stop-bg-tasks"
    [[ "$output" == "1767229200" ]]
}

@test "on-stop.sh: a line just over the limit is skipped wherever it falls" {
    local t="${SANDBOX}/transcript.jsonl" pre n
    for pre in 0 1000 40000; do
        for n in 65537 70000 131072; do
            : > "$t"
            if (( pre > 0 )); then
                jq -nc --argjson n "$pre" '{type: "x", pad: ("y" * ($n - 23))}' >> "$t"
            fi
            jq -nc --argjson n "$n" \
                '{type: "user", timestamp: "2025-01-01T00:00:00.000Z", id: "t1"} as $o
                 | $o + {pad: ("x" * ($n - ($o | tojson | length) - 10))}' >> "$t"
            printf '%s\n' '{"type":"user","timestamp":"2026-01-01T01:00:00.000Z","toolUseResult":{"backgroundTaskId":"t1"}}' >> "$t"
            rm -f "${HOOK_DIR}/${KEY}.stop-bg-tasks"
            _run_hook on-stop.sh \
                '{"hook_event_name":"Stop","cwd":"/x/test-project","transcript_path":"'"$t"'","background_tasks":[{"id":"t1","type":"shell"}]}'
            run jq -r '.tasks[0].since' "${HOOK_DIR}/${KEY}.stop-bg-tasks"
            [[ "$output" == "1767229200" ]] || { echo "pre=$pre n=$n since=$output"; return 1; }
        done
    done
}

@test "on-stop.sh: tasks already listed are not looked up again" {
    local t="${SANDBOX}/transcript.jsonl"
    printf '%s\n' '{"type":"user","timestamp":"2026-01-01T01:00:00.000Z","toolUseResult":{"backgroundTaskId":"t2"}}' > "$t"
    printf '%s\n' '{"v":1,"tasks":[{"id":"t1","kind":"shell","label":"x","since":100}]}' > "${HOOK_DIR}/${KEY}.stop-bg-tasks"
    mkdir -p "${SANDBOX}/bin"
    local real_perl
    real_perl=$(command -v perl)
    printf '#!/bin/sh\nprintf "%%s\\n" "$*" >> "%s"\nexec "%s" "$@"\n' "${SANDBOX}/perl.log" "$real_perl" > "${SANDBOX}/bin/perl"
    chmod +x "${SANDBOX}/bin/perl"
    PATH="${SANDBOX}/bin:${PATH}" _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","transcript_path":"'"$t"'","background_tasks":[{"id":"t1","type":"shell"}]}'
    [[ ! -e "${SANDBOX}/perl.log" ]]
    PATH="${SANDBOX}/bin:${PATH}" _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","transcript_path":"'"$t"'","background_tasks":[{"id":"t1","type":"shell"},{"id":"t2","type":"shell"}]}'
    run cat "${SANDBOX}/perl.log"
    [[ "$output" == *" t2" ]]
    [[ "$output" != *" t1"* ]]
    run jq -r '.tasks[1].since' "${HOOK_DIR}/${KEY}.stop-bg-tasks"
    [[ "$output" == "1767229200" ]]
}

@test "on-stop.sh: an unreadable earlier list starts the times afresh" {
    local f="${HOOK_DIR}/${KEY}.stop-bg-tasks"
    printf 'not json' > "$f"
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[{"id":"t1","type":"shell"}]}'
    run jq -r '.tasks | length' "$f"
    [[ "$output" == "1" ]]
    run jq -r '.tasks[0].since > 1700000000' "$f"
    [[ "$output" == "true" ]]
}

@test "on-stop.sh: the list goes when no counted work is left" {
    local f="${HOOK_DIR}/${KEY}.stop-bg-tasks"
    printf '%s\n' '{"v":1,"tasks":[{"id":"t1","kind":"shell","label":"x","since":100}]}' > "$f"
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[{"id":"d1","type":"dream"}]}'
    [[ ! -e "$f" ]]
    run bash -c "ls '${HOOK_DIR}' | grep -c 'stop-bg-tasks\.'"
    [[ "$output" == "0" ]]
}

@test "on-stop.sh: a task list it cannot remove still lets the busy signal go" {
    mkdir -p "${HOOK_DIR}/${KEY}.stop-bg-tasks/stuck"
    printf '1 BUSY\n' > "${HOOK_DIR}/${KEY}"
    : > "${HOOK_DIR}/${KEY}.busy"
    run _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[]}'
    [ "$status" -eq 0 ]
    [[ ! -e "${HOOK_DIR}/${KEY}" ]]
    [[ ! -e "${HOOK_DIR}/${KEY}.busy" ]]
}

@test "on-session-end.sh: a task list it cannot remove still writes SHELL" {
    mkdir -p "${HOOK_DIR}/${KEY}.stop-bg-tasks/stuck"
    run _run_hook on-session-end.sh \
        '{"hook_event_name":"SessionEnd","cwd":"/x/test-project"}'
    [ "$status" -eq 0 ]
    run cat "${HOOK_DIR}/${KEY}"
    [[ "$output" == *" SHELL"* ]]
}

@test "on-session-end.sh: removes the task list" {
    printf '{}\n' > "${HOOK_DIR}/${KEY}.stop-bg-tasks"
    _run_hook on-session-end.sh \
        '{"hook_event_name":"SessionEnd","cwd":"/x/test-project"}'
    [[ ! -e "${HOOK_DIR}/${KEY}.stop-bg-tasks" ]]
}

@test "on-session-end.sh: removes the kept count" {
    printf '1\n' > "${HOOK_DIR}/${KEY}.stop-bg"
    _run_hook on-session-end.sh \
        '{"hook_event_name":"SessionEnd","cwd":"/x/test-project"}'
    [[ ! -e "${HOOK_DIR}/${KEY}.stop-bg" ]]
}

@test "on-stop.sh: a scheduled cron alone counts as background work" {
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[],"session_crons":[{"id":"c1"}]}'
    run jq -r '.bg' "$EVENTS_FILE"
    [[ "$output" == "1" ]]
}

@test "on-stop.sh: a stop with no background work has no count" {
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project","background_tasks":[]}'
    run jq -r 'has("bg")' "$EVENTS_FILE"
    [[ "$output" == "false" ]]
}

@test "on-stop.sh: a stop without the fields has no count" {
    _run_hook on-stop.sh \
        '{"hook_event_name":"Stop","cwd":"/x/test-project"}'
    run jq -r 'has("bg")' "$EVENTS_FILE"
    [[ "$output" == "false" ]]
}

@test "ccm_append_event: a count that is not plain digits is left out" {
    ccm_append_event "$HOOK_DIR" "$KEY" "stop" '1,"x":1'
    ccm_append_event "$HOOK_DIR" "$KEY" "stop" "01"
    run jq -r 'has("bg")' "$EVENTS_FILE"
    [[ "$output" == $'false\nfalse' ]]
}

@test "on-notification.sh: permission_prompt -> notify_permit" {
    _run_hook on-notification.sh \
        '{"hook_event_name":"Notification","notification_type":"permission_prompt","cwd":"/x/test-project"}'
    run _latest_type
    [[ "$output" == "notify_permit" ]]
}

@test "on-notification.sh: idle_prompt -> notify_idle" {
    _run_hook on-notification.sh \
        '{"hook_event_name":"Notification","notification_type":"idle_prompt","cwd":"/x/test-project"}'
    run _latest_type
    [[ "$output" == "notify_idle" ]]
}

# ─── idle_prompt BUSY-signal age guard ───
# idle_prompt is delivered 10-60s+ late (anthropics/claude-code#5186),
# so a BUSY signal written a few seconds ago (PreToolUse of a session
# that is actively working) must survive. Only a BUSY signal OLDER
# than CCM_IDLE_PROMPT_GUARD_SEC (default 60) may be cleared — an
# older one necessarily predates the point where Claude decided the
# session was idle. A guard that protected only signals from the same
# second would delete a 5-second-old legitimate BUSY signal and drop a
# working session to IDLE (which feeds auto-exit's kill path).

_run_idle_prompt() {
    printf '%s' "$(_with_session \
        '{"hook_event_name":"Notification","notification_type":"idle_prompt","cwd":"/x/test-project"}')" \
        | env "$@" bash "${CCM_ROOT}/hooks/on-notification.sh"
}

@test "on-notification.sh: idle_prompt keeps a fresh BUSY signal" {
    # BUSY written ~now (e.g. a PreToolUse from ongoing work that
    # started after Claude queued the delayed idle_prompt).
    printf '%s BUSY' "$(date +%s)" > "${HOOK_DIR}/${KEY}"
    _run_idle_prompt
    [[ -f "${HOOK_DIR}/${KEY}" ]]
    run cat "${HOOK_DIR}/${KEY}"
    [[ "$output" == *"BUSY"* ]]
}

@test "on-notification.sh: idle_prompt clears a stale BUSY signal" {
    # BUSY written 120s ago — older than the maximum documented
    # idle_prompt delay, so it genuinely belongs to the idle period.
    printf '%s BUSY' "$(( $(date +%s) - 120 ))" > "${HOOK_DIR}/${KEY}"
    _run_idle_prompt
    [[ ! -f "${HOOK_DIR}/${KEY}" ]]
}

@test "on-notification.sh: CCM_IDLE_PROMPT_GUARD_SEC=0 restores clear-on-arrival" {
    # Operators who run a Claude Code build without the idle_prompt
    # delay can opt out of the guard entirely.
    printf '%s BUSY' "$(date +%s)" > "${HOOK_DIR}/${KEY}"
    _run_idle_prompt CCM_IDLE_PROMPT_GUARD_SEC=0
    [[ ! -f "${HOOK_DIR}/${KEY}" ]]
}

@test "on-notification.sh: idle_prompt clears a corrupt BUSY signal" {
    # A non-numeric timestamp must fail OPEN (delete) rather than
    # silently disable the guard forever.
    printf 'garbage BUSY' > "${HOOK_DIR}/${KEY}"
    _run_idle_prompt
    [[ ! -f "${HOOK_DIR}/${KEY}" ]]
}

@test "on-permission-request.sh: emits permit_req event" {
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","tool_name":"Bash","tool_input":{"command":"ls"}}'
    run _latest_type
    [[ "$output" == "permit_req" ]]
}

@test "on-permission-denied.sh: emits permit_req event" {
    _run_hook on-permission-denied.sh \
        '{"hook_event_name":"PermissionDenied","cwd":"/x/test-project","tool_name":"Bash","tool_input":{"command":"ls"}}'
    run _latest_type
    [[ "$output" == "permit_req" ]]
}

@test "on-session-end.sh: emits session_end event" {
    _run_hook on-session-end.sh \
        '{"hook_event_name":"SessionEnd","cwd":"/x/test-project"}'
    run _latest_type
    [[ "$output" == "session_end" ]]
}

# ─── Legacy signal-file path ───

@test "on-prompt-submit.sh: still writes BUSY signal file" {
    _run_hook on-prompt-submit.sh \
        '{"hook_event_name":"UserPromptSubmit","cwd":"/x/test-project"}'
    [[ -f "${HOOK_DIR}/${KEY}" ]]
    run cat "${HOOK_DIR}/${KEY}"
    [[ "$output" == *"BUSY"* ]]
}

@test "on-permission-request.sh: still writes PERMIT signal file" {
    _run_hook on-permission-request.sh \
        '{"hook_event_name":"PermissionRequest","cwd":"/x/test-project","tool_name":"Bash","tool_input":{"command":"ls"}}'
    [[ -f "${HOOK_DIR}/${KEY}" ]]
    run cat "${HOOK_DIR}/${KEY}"
    [[ "$output" == *"PERMIT"* ]]
}
