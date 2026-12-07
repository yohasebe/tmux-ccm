#!/usr/bin/env bash
# ccm hook: Claude Code PreToolUse / SubagentStart → write BUSY signal
# Solves multi-turn gap: re-asserts BUSY when Stop fired at turn boundary.
# Installed by: ccm setup-hooks
set -euo pipefail

_ccm_src="${BASH_SOURCE[0]}"; [[ "$_ccm_src" == */* ]] || _ccm_src="./$_ccm_src"
SCRIPT_DIR="$(cd "${_ccm_src%/*}" && pwd)"
source "${SCRIPT_DIR}/lib.sh"

ccm_hook_init || exit 0

# A subagent's events are kept apart from the main conversation's
# and write no BUSY signal: a background agent runs on after the main
# turn has ended, and the conversation is then waiting for the user.
# For the same reason they leave a scheduled COMPLETED notification
# alone.
if ccm_hook_in_subagent; then
    ccm_agent_event "$HOOK_DIR" "$KEY"
    exit 0
fi

# Cancel any COMPLETED notification scheduled by a recent Stop at a
# turn boundary — a new tool call means Claude is still working.
_ccm_cancel_pending_completion "$HOOK_DIR" "$KEY"

# This script is shared across 7 Claude Code events. Dispatch event
# type from hook_event_name (authoritative upstream signal) so the
# event log captures the actual upstream event rather than a single
# blended "pretool" bucket.

_event_name=$(ccm_hook_event_name)
case "$_event_name" in
    PreToolUse)                       _event_type="pretool"  ;;
    PostToolUse|PostToolUseFailure)   _event_type="posttool" ;;
    SubagentStart|SubagentStop)       _event_type="subagent" ;;
    PreCompact|PostCompact)           _event_type="compact"  ;;
    *)                                _event_type="pretool"  ;;
esac
# Which side of a compaction this is and what started it (manual
# /compact or automatic), kept on the event for observation.
_compact=""
if [[ "$_event_type" == compact ]]; then
    _side=pre; [[ "$_event_name" == PostCompact ]] && _side=post
    # Compared inside jq, so only the exact values count: the shell
    # would drop a trailing newline before any test could see it.
    _trigger=$(printf '%s' "$INPUT" | jq -r \
        'if .trigger == "manual" or .trigger == "auto" then .trigger else "unknown" end' \
        2>/dev/null) || _trigger=unknown
    [[ "$_trigger" == manual || "$_trigger" == auto ]] || _trigger=unknown
    _compact="${_side}:${_trigger}"
    # A manual /compact can finish without a Stop; its end is logged
    # apart for detection to weigh against the transcript. An automatic
    # one can end inside a turn that goes on.
    [[ "$_compact" == post:manual ]] && _event_type="compacted"
fi
ccm_append_event "$HOOK_DIR" "$KEY" "$_event_type" "" "" "$_compact"

ccm_write_signal "$HOOK_DIR" "$KEY" "BUSY" "$CWD"
