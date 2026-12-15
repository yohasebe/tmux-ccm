#!/usr/bin/env bash
# ccm - common functions and constants
# This file provides bash-only helpers for: init wizard, hook setup/removal,
# dependency checks, and output formatting.
# All session management, snapshots, and state detection are in Python (lib/ccm_core.py).

# Runtime data directory (overridable for isolated test/demo environments)
CCM_DATA_DIR="${CCM_DATA_DIR:-${HOME}/.local/share/ccm}"
CCM_SNAPSHOT_DIR="${CCM_SNAPSHOT_DIR:-${CCM_DATA_DIR}/snapshots}"
CCM_STATE_DIR="${CCM_STATE_DIR:-${CCM_DATA_DIR}/state}"

_ccm_lib="${BASH_SOURCE[0]%/*}"
[[ "$_ccm_lib" == "${BASH_SOURCE[0]}" ]] && _ccm_lib=.
# shellcheck source=lib/ccm_tmp_root.sh
source "${_ccm_lib}/ccm_tmp_root.sh"
# CCM_TMP_DIR, the reconcile interval and its gate.
# shellcheck source=lib/ccm_reconcile_gate.sh
source "${_ccm_lib}/ccm_reconcile_gate.sh"

# Hook signal directory
CCM_HOOK_DIR="${CCM_HOOK_DIR:-${CCM_TMP_DIR}/hooks}"
# Timeout for hook commands in Claude Code settings, in SECONDS: Claude
# Code multiplies the field by 1000, and its own default is 60. Earlier
# versions of ccm set 5000 here meaning milliseconds, which Claude Code
# read as 5000 seconds. This is the only default; `ccm_setup_hooks`
# reads the variable and does not supply one of its own.
CCM_HOOK_CMD_TIMEOUT="${CCM_HOOK_CMD_TIMEOUT:-5}"

# Colors for terminal output (using $'...' for real escape characters)
COLOR_RED=$'\033[0;31m'
COLOR_GREEN=$'\033[0;32m'
COLOR_YELLOW=$'\033[1;33m'
COLOR_BLUE=$'\033[0;34m'
COLOR_CYAN=$'\033[0;36m'
COLOR_BOLD=$'\033[1m'
COLOR_DIM=$'\033[2m'
COLOR_RESET=$'\033[0m'

# Ensure runtime directories exist

# The Python interpreter. A version manager's shim (pyenv, asdf, mise)
# runs a script before every start, which costs 0.1-0.3 s; the
# dashboard, the status poll and every hook-driven redraw pay it. So
# `python3` is resolved through PATH once, its real path kept in the
# temp root, and run directly from then on. Re-resolved when that path
# is no longer an executable file. Never taken from the environment.
CCM_PYTHON=python3
ccm_resolve_python() {
    local cache="${CCM_TMP_DIR}/python" p=""
    if [[ -f "$cache" && ! -L "$cache" ]]; then
        read -r p < "$cache" 2>/dev/null || p=""
    fi
    if [[ "$p" != /* || ! -f "$p" || ! -x "$p" ]]; then
        p=$(python3 -c 'import sys; print(sys.executable)' 2>/dev/null) || p=""
        [[ "$p" == /* && -f "$p" && -x "$p" ]] || return 0
        # Failing to keep it only costs the next start a resolve.
        { printf '%s\n' "$p" > "${cache}.$$" && mv -f "${cache}.$$" "$cache"; } 2>/dev/null \
            || rm -f "${cache}.$$" 2>/dev/null || true
    fi
    CCM_PYTHON="$p"
}

ccm_init_dirs() {
    ccm_secure_tmp_root "$CCM_TMP_DIR" || ccm_die "Refusing to use $CCM_TMP_DIR: it must be a directory owned by you, not a symlink. Remove it, or set TMPDIR to a directory only you can use."
    mkdir -p "$CCM_SNAPSHOT_DIR" "$CCM_STATE_DIR" "$CCM_TMP_DIR" "$CCM_HOOK_DIR" \
             "${CCM_TMP_DIR}/port-cache" "${CCM_TMP_DIR}/git-cache" 2>/dev/null
}

# Housekeeping, separate from directory creation: the hook-driven
# `inject-status --fast` runs on every state transition and needs the
# directories, not a sweep of them. The periodic poll (already
# rate-limited by the reconcile gate) is the place for the sweep.
ccm_gc_tmp() {
    # Age out disposable caches only. Everything else under the tmp
    # dir is either control state whose age means nothing (the
    # dashboard pid marker, the inject lock, the popup-session file —
    # an idle dashboard's marker is over an hour old and still the
    # thing that keeps periodic polls from racing it) or per-session
    # hook files that outlive their session on purpose. A blanket
    # sweep deleted the dashboard marker, and with it the guard.
    local cache_dir
    for cache_dir in git-cache port-cache notified; do
        find "${CCM_TMP_DIR}/${cache_dir}" -mindepth 1 -maxdepth 1 -type f -mmin +60 -delete 2>/dev/null || true
    done
}

# Whether this invocation sweeps the caches (`ccm_gc_tmp`). The
# periodic poll is the place for it: the hook-driven `--fast` path runs
# on every state transition, and opening the dashboard or its search
# should not wait on find(1) walks the next poll makes anyway.
ccm_sweeps_caches() {
    case "${1:-}" in
        dashboard|dash|d|search) return 1 ;;
    esac
    [[ "$*" != *--fast* ]]
}

# Print an error message and exit
ccm_die() {
    printf '%s\n' "${COLOR_RED}Error: $1${COLOR_RESET}" >&2
    exit 1
}

# Print a warning message
ccm_warn() {
    printf '%s\n' "${COLOR_YELLOW}Warning: $1${COLOR_RESET}" >&2
}

# Print an info message
ccm_info() {
    printf '%s\n' "${COLOR_GREEN}$1${COLOR_RESET}"
}

# Check dependencies
ccm_check_deps() {
    local missing=()
    for cmd in tmux python3 jq fzf claude; do
        if ! command -v "$cmd" &>/dev/null; then
            missing+=("$cmd")
        fi
    done
    if [[ ${#missing[@]} -gt 0 ]]; then
        ccm_die "Missing dependencies: ${missing[*]}"
    fi
}

# Read the value of a tmux option from a config file.
#
# The option name must appear as a whole whitespace-delimited token, and
# must be followed by a value: one option name can be a prefix of another
# (`@ccm-status-line` and `@ccm-status-line-position`), and a substring
# test would report the wrong setting's value — or, when several lines
# match, splice the values of all of them into one string.
_ccm_conf_option_value() {
    local key="$1"
    local conf="${2:-$HOME/.tmux.conf}"
    [[ -f "$conf" ]] || return 0
    # `$NF` is the value only while the line ends with it, which is
    # what ccm writes. A hand-added trailing comment would be read
    # as the value.
    awk -v k="$key" '
        $1 ~ /^#/ { next }
        { for (i = 1; i < NF; i++) if ($i == k) { print $NF; next } }
    ' "$conf" | tail -1
}

# Drop every line of a config file that sets $key.
#
# Matches the option name as a whole token, for the same reason: a
# substring delete removes the longer option while saving the shorter
# one, silently, from the user's own config file — so an unrelated
# change through the wizard makes a setting stop working.
_ccm_conf_drop_key() {
    local conf="$1"
    local key="$2"
    [[ -f "$conf" ]] || return 0
    local tmp
    tmp=$(mktemp "${TMPDIR:-/tmp}/ccm-conf.XXXXXX") || return 1
    if awk -v k="$key" '
            { for (i = 1; i <= NF; i++) if ($i == k) next }
            { print }
        ' "$conf" > "$tmp"; then
        # Truncate in place rather than mv, so the file keeps its
        # permissions and inode (mktemp would hand us 0600).
        cat "$tmp" > "$conf"
    fi
    rm -f "$tmp"
}

# Write a setting to ~/.tmux.conf, placed BEFORE the ccm/TPM load lines
# so the plugin sees it at startup.
_ccm_save_tmux_conf() {
    local setting="$1"
    local conf="${2:-$HOME/.tmux.conf}"
    local key
    key=$(printf '%s\n' "$setting" | awk '{print $3}')
    [[ -n "$key" ]] || return 1
    _ccm_conf_drop_key "$conf" "$key"
    local insert_line=""
    local ccm_source
    ccm_source=$(grep -n 'source-file.*ccm' "$conf" 2>/dev/null | head -1 | cut -d: -f1)
    local tpm_run
    tpm_run=$(grep -n '^run.*tpm' "$conf" 2>/dev/null | head -1 | cut -d: -f1)
    if [[ -n "$ccm_source" && -n "$tpm_run" ]]; then
        insert_line=$(( ccm_source < tpm_run ? ccm_source : tpm_run ))
    elif [[ -n "$ccm_source" ]]; then
        insert_line="$ccm_source"
    elif [[ -n "$tpm_run" ]]; then
        insert_line="$tpm_run"
    fi
    if [[ -n "$insert_line" ]]; then
        sed -i.bak "${insert_line}i\\
${setting}
" "$conf" 2>/dev/null
    else
        echo "$setting" >> "$conf"
    fi
    rm -f "${conf}.bak" 2>/dev/null
}

# Interactive initial setup wizard
# Works both inside and outside tmux (tmux-dependent steps show manual instructions)
ccm_init() {
    local in_tmux=0
    [[ -n "${TMUX:-}" ]] && in_tmux=1

    echo ""
    echo "  ${COLOR_BOLD}ccm — Claude Code Manager Setup${COLOR_RESET}"
    echo ""

    if [[ $in_tmux -eq 0 ]]; then
        echo "  ${COLOR_YELLOW}Note:${COLOR_RESET} Not inside tmux. Some settings (auto-restore, status bar)"
        echo "  can only be applied interactively inside a tmux session."
        echo "  ${COLOR_DIM}For the full setup experience: tmux → ccm init${COLOR_RESET}"
        echo ""
        echo -n "  Continue anyway? [Y/n] "
        local cont
        read -r cont
        if [[ -n "$cont" && ! "$cont" =~ ^[Yy] ]]; then
            return 0
        fi
        echo ""
    fi

    # Step 1: Dependency check
    echo "  ${COLOR_BOLD}[1/4] Checking dependencies${COLOR_RESET}"
    local all_ok=1
    for cmd in tmux python3 jq fzf claude; do
        if command -v "$cmd" &>/dev/null; then
            echo "    ${COLOR_GREEN}✔${COLOR_RESET} $cmd"
        else
            echo "    ${COLOR_RED}✘${COLOR_RESET} $cmd — not found"
            all_ok=0
        fi
    done
    if [[ $all_ok -eq 0 ]]; then
        echo ""
        echo "  ${COLOR_RED}Please install missing dependencies and re-run 'ccm init'.${COLOR_RESET}"
        return 1
    fi
    echo ""

    # Step 2: Claude Code hooks
    echo "  ${COLOR_BOLD}[2/4] Claude Code hooks${COLOR_RESET}"
    echo "    Hooks improve state detection accuracy (BUSY/PERMIT/IDLE)."
    if ccm_hooks_configured; then
        echo "    ${COLOR_GREEN}✔${COLOR_RESET} Already installed"
    else
        echo -n "    Install hooks? [Y/n] "
        local answer
        read -r answer
        if [[ -z "$answer" || "$answer" =~ ^[Yy] ]]; then
            # Run setup-hooks in a subshell so its `ccm_die`-on-error
            # path does not kill the wizard. Show stderr live (the user
            # needs to see "Claude Code too old" / "claude not on PATH"
            # if it happens) and route stdout to /dev/null to keep the
            # wizard's progress output uncluttered.
            if ( ccm_setup_hooks >/dev/null ); then
                echo "    ${COLOR_GREEN}✔${COLOR_RESET} Installed"
            else
                echo "    ${COLOR_RED}✘${COLOR_RESET} Hook install failed — see message above. Continuing with the wizard; rerun 'ccm setup-hooks' once resolved."
            fi
        else
            echo "    ${COLOR_DIM}Skipped (you can run 'ccm setup-hooks' later)${COLOR_RESET}"
        fi
    fi
    echo ""

    # Step 3: Auto-restore
    echo "  ${COLOR_BOLD}[3/4] Auto-restore on tmux start${COLOR_RESET}"
    echo "    Automatically load the last workspace when tmux starts."
    if grep -q '@ccm-auto-restore on' ~/.tmux.conf 2>/dev/null; then
        echo "    ${COLOR_GREEN}✔${COLOR_RESET} Already enabled in ~/.tmux.conf"
    else
        echo -n "    Enable auto-restore? [Y/n] "
        local answer
        read -r answer
        if [[ -z "$answer" || "$answer" =~ ^[Yy] ]]; then
            [[ $in_tmux -eq 1 ]] && tmux set -g @ccm-auto-restore on 2>/dev/null
            _ccm_save_tmux_conf "set -g @ccm-auto-restore on"
            echo "    ${COLOR_GREEN}✔${COLOR_RESET} Saved to ~/.tmux.conf"
        else
            echo "    ${COLOR_DIM}Skipped${COLOR_RESET}"
        fi
    fi
    echo ""

    # Step 4: Status bar mode
    echo "  ${COLOR_BOLD}[4/4] Status bar mode${COLOR_RESET}"
    echo "    0 = Icon in status-right (minimal)"
    echo "    1 = Replace window list with ccm entries"
    echo "    2 = Dedicated status line with full details (default)"
    local current_mode
    if [[ $in_tmux -eq 1 ]]; then
        current_mode=$(tmux show-option -gqv @ccm-status-line 2>/dev/null)
    else
        current_mode=$(_ccm_conf_option_value '@ccm-status-line')
    fi
    current_mode="${current_mode:-2}"
    echo "    Current: mode ${current_mode}"
    echo -n "    Choose mode [0/1/2] (Enter to keep current): "
    local mode_answer
    read -r mode_answer
    if [[ "$mode_answer" =~ ^[012]$ && "$mode_answer" != "$current_mode" ]]; then
        [[ $in_tmux -eq 1 ]] && tmux set -g @ccm-status-line "$mode_answer" 2>/dev/null
        _ccm_save_tmux_conf "set -g @ccm-status-line ${mode_answer}"
        echo "    ${COLOR_GREEN}✔${COLOR_RESET} Mode ${mode_answer} saved to ~/.tmux.conf"
    else
        echo "    ${COLOR_DIM}Keeping mode ${current_mode}${COLOR_RESET}"
    fi
    echo ""

    # Summary
    echo "  ${COLOR_BOLD}Setup complete!${COLOR_RESET}"
    echo ""
    if [[ $in_tmux -eq 1 ]]; then
        echo "  ${COLOR_DIM}Quick start:${COLOR_RESET}"
        echo "    ccm add ~/your-project    Add a project"
        echo "    prefix + Tab              Open dashboard"
    else
        echo "  ${COLOR_DIM}Next steps:${COLOR_RESET}"
        echo "    tmux                         Start tmux"
        echo "    ccm add ~/your-project       Add a project"
        echo "    prefix + Tab                 Open dashboard"
    fi
    echo ""
}

# Remove ccm hook entries from a settings JSON string (helper)
# The hooks directory of the ccm this file belongs to (or of CCM_ROOT).
_ccm_hooks_dir() {
    printf '%s\n' "${CCM_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}/hooks"
}

# Claude Code's configuration home, where its user settings and the user
# CLAUDE.md are (lib/ccm_claude_home.py): $CLAUDE_CONFIG_DIR, or
# ~/.claude. Prints the reason and returns 1 for an unusable value.
ccm_claude_home() {
    "$CCM_PYTHON" "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/ccm_claude_home.py"
}

# lib/ccm_hook_owner.py holds the one definition of which hooks are ccm's,
# shared with `ccm doctor`; mutations use stdin and the installation
# probe passes a path for the common reader.
_ccm_hook_owner() {
    "$CCM_PYTHON" "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/ccm_hook_owner.py" "$@"
}

# Remove ccm's hooks from settings JSON on stdin, hook by hook: another
# tool's hook in the same matcher entry, and a script that only shares a
# ccm script's name, are left as they are. $1 is the hooks directory.
_ccm_strip_hooks() {
    _ccm_hook_owner strip "${1:-$(_ccm_hooks_dir)}"
}

# Set the `timeout` of ccm's own hooks to $2 in settings JSON on stdin,
# changing nothing else. $1 is the hooks directory.
_ccm_sync_hook_timeouts() {
    _ccm_hook_owner sync "$1" "$2"
}

# Print a warning naming hooks that share a ccm script's name but are not
# ccm's, so they were left in place. $1 is the hooks directory, $2 the
# settings JSON, $3 the settings file.
_ccm_warn_lookalike_hooks() {
    local lookalikes
    lookalikes=$(printf '%s' "$2" | _ccm_hook_owner lookalikes "$1" 2>/dev/null) || return 0
    [[ -n "$lookalikes" ]] || return 0
    ccm_warn "Left in place: hooks named like ccm's outside ${1}:"
    printf '%s\n' "$lookalikes" | sed 's/^/    /'
    echo "  ccm edits only hooks in its own directory. If these are left over from a ccm"
    echo "  that was moved or removed, delete them from ${3} by hand."
}

# Keep a copy of the settings about to be replaced. Called only once
# the replacement has been worked out, which it cannot be from a file
# that does not parse: copying first would overwrite the last good
# backup with the broken file it is there to recover from.
_ccm_backup_settings() {
    [[ -f "$1" ]] || return 0
    cp "$1" "$1.bak" 2>/dev/null || true
}

# Write JSON to settings file atomically
_ccm_write_settings() {
    local settings_file="$1"
    local content="$2"
    local tmp_file
    tmp_file=$(mktemp "${settings_file}.tmp.XXXXXX") || ccm_die "Failed to create temp file"
    printf '%s\n' "$content" > "$tmp_file" || { rm -f "$tmp_file"; ccm_die "Failed to write temp file"; }
    mv -f "$tmp_file" "$settings_file" || { rm -f "$tmp_file"; ccm_die "Failed to replace settings file"; }
}

# ─── Claude Code version detection ───
#
# ccm requires Claude Code v2.1.107+. The `elicitation_dialog`
# Notification matcher ccm registers is only accepted from that
# version onward.

CCM_MIN_CLAUDE_VERSION="2.1.107"

# Return the installed Claude Code version as an `X.Y.Z` string,
# or an empty string if `claude` is not on PATH or the output
# cannot be parsed. Format: `2.1.108 (Claude Code)`.
_ccm_claude_version() {
    local out
    out=$(claude --version 2>/dev/null) || return 0
    printf '%s' "$out" | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1
}

# Return 0 if version $1 >= $2 (only handles `MAJOR.MINOR.PATCH`).
_ccm_version_ge() {
    local a="$1" b="$2"
    [[ -z "$a" ]] && return 1
    [[ "$a" == "$b" ]] && return 0
    local smallest
    smallest=$(printf '%s\n%s\n' "$a" "$b" | sort -V | head -1)
    [[ "$smallest" == "$b" ]]
}

# Check if ccm hooks are installed in Claude Code settings
ccm_hooks_configured() {
    # Exit 0: complete, 1: incomplete, 2: unreadable. Read the path in
    # Python, so a pipe cannot block a shell-side cat before the probe.
    local home
    home=$(ccm_claude_home 2>/dev/null) || return 2
    _ccm_hook_owner configured "${home}/settings.json"
}

# Install Claude Code hooks for improved state detection
ccm_setup_hooks() {
    local home settings_file
    home=$(ccm_claude_home) || exit 1
    settings_file="${home}/settings.json"
    local hooks_dir="${CCM_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}/hooks"

    if [[ ! -f "${hooks_dir}/on-prompt-submit.sh" ]]; then
        ccm_die "Hook scripts not found at ${hooks_dir}/"
    fi

    # Hard-fail if the running Claude Code is below the minimum
    # supported version (introduces the elicitation_dialog matcher
    # ccm requires). An empty version string means `claude` is not
    # on PATH — that is fatal too; ccm cannot manage hooks for a
    # client it cannot interrogate.
    local claude_ver
    claude_ver=$(_ccm_claude_version)
    if [[ -z "$claude_ver" ]]; then
        ccm_die "Claude Code is not on PATH. Install it before running setup-hooks."
    fi
    if ! _ccm_version_ge "$claude_ver" "$CCM_MIN_CLAUDE_VERSION"; then
        ccm_die "Claude Code ${claude_ver} is too old; ccm requires v${CCM_MIN_CLAUDE_VERSION}+. Run: claude update"
    fi

    if ccm_hooks_configured; then
        local prompt_hook="${hooks_dir}/on-prompt-submit.sh"
        local stop_hook="${hooks_dir}/on-stop.sh"
        if grep -q "$prompt_hook" "$settings_file" 2>/dev/null && \
           grep -q "$stop_hook" "$settings_file" 2>/dev/null; then
            # Converge ccm's own entries on the current timeout: earlier
            # versions wrote 5000 meaning milliseconds, which Claude Code
            # reads as seconds. Only ccm's hook commands are edited, so
            # a peer tool's hooks — even in the same matcher entry — are
            # left exactly as they were.
            local current synced
            current=$(cat "$settings_file")
            synced=$(printf '%s' "$current" | _ccm_sync_hook_timeouts "$hooks_dir" "$CCM_HOOK_CMD_TIMEOUT") \
                || ccm_die "Could not read ${settings_file} to update hook timeouts"
            if [[ "$(printf '%s' "$current" | jq -S .)" != "$(printf '%s' "$synced" | jq -S .)" ]]; then
                _ccm_backup_settings "$settings_file"
                _ccm_write_settings "$settings_file" "$synced"
                ccm_info "Updated ccm's hook timeouts to ${CCM_HOOK_CMD_TIMEOUT}s in ${settings_file}."
            else
                ccm_info "Claude Code hooks are already installed in ${settings_file}."
                echo "  To reinstall: ccm remove-hooks && ccm setup-hooks"
            fi
            _ccm_warn_lookalike_hooks "$hooks_dir" "$synced" "$settings_file"
            return 0
        fi
        ccm_warn "ccm's hooks in ${hooks_dir} are incomplete or missing; installing them..."
    fi

    mkdir -p "$(dirname "$settings_file")" 2>/dev/null

    # A path that is there but cannot be read as a file — a symlink
    # whose target is gone, a directory — is not "no settings yet".
    # Starting from `{}` would replace whatever it is with a plain file.
    if [[ ! -f "$settings_file" && ( -e "$settings_file" || -L "$settings_file" ) ]]; then
        ccm_die "${settings_file} exists but is not a readable file (a broken symlink?)"
        return 1
    fi
    local existing="{}"
    if [[ -f "$settings_file" ]]; then
        existing=$(cat "$settings_file")
    fi

    local prompt_hook="${hooks_dir}/on-prompt-submit.sh"
    local stop_hook="${hooks_dir}/on-stop.sh"
    local pre_tool_hook="${hooks_dir}/on-pre-tool-use.sh"
    local notify_hook="${hooks_dir}/on-notification.sh"
    local perm_hook="${hooks_dir}/on-permission-request.sh"
    local perm_denied_hook="${hooks_dir}/on-permission-denied.sh"
    local session_end_hook="${hooks_dir}/on-session-end.sh"
    local timeout="$CCM_HOOK_CMD_TIMEOUT"

    local notification_matchers
    notification_matchers=$(jq -nc \
        --arg cmd "$notify_hook" --argjson timeout "$timeout" '[
            {"matcher": "permission_prompt", "hooks": [{"type": "command", "command": $cmd, "timeout": $timeout}]},
            {"matcher": "idle_prompt",       "hooks": [{"type": "command", "command": $cmd, "timeout": $timeout}]},
            {"matcher": "elicitation_dialog", "hooks": [{"type": "command", "command": $cmd, "timeout": $timeout}]}
        ]')

    # Strip first, on its own, and check it: in a pipeline its failure
    # is visible only under `pipefail`, and without that jq reads the
    # empty output of a failed strip, succeeds, and an empty settings
    # file gets written under a message saying the hooks went in.
    local stripped
    # `return` after each `ccm_die`: nothing below may run once the
    # new content could not be worked out, whatever `ccm_die` does.
    stripped=$(printf '%s' "$existing" | _ccm_strip_hooks "$hooks_dir") \
        || { ccm_die "Failed to update settings JSON"; return 1; }
    [[ -n "$stripped" ]] || { ccm_die "Failed to update settings JSON"; return 1; }

    local new_settings
    new_settings=$(printf '%s' "$stripped" | jq \
        --arg prompt_cmd "$prompt_hook" \
        --arg stop_cmd "$stop_hook" \
        --arg pre_tool_cmd "$pre_tool_hook" \
        --arg notify_cmd "$notify_hook" \
        --arg perm_cmd "$perm_hook" \
        --arg perm_denied_cmd "$perm_denied_hook" \
        --arg session_end_cmd "$session_end_hook" \
        --argjson notification_matchers "$notification_matchers" \
        --argjson timeout "$timeout" '
        .hooks //= {} |
        .hooks.UserPromptSubmit //= [] |
        .hooks.Stop //= [] |
        .hooks.StopFailure //= [] |
        .hooks.PreToolUse //= [] |
        .hooks.PostToolUse //= [] |
        .hooks.PostToolUseFailure //= [] |
        .hooks.SubagentStart //= [] |
        .hooks.SubagentStop //= [] |
        .hooks.PreCompact //= [] |
        .hooks.PostCompact //= [] |
        .hooks.PermissionRequest //= [] |
        .hooks.PermissionDenied //= [] |
        .hooks.Notification //= [] |
        .hooks.SessionEnd //= [] |
        .hooks.UserPromptSubmit += [{"hooks": [{"type": "command", "command": $prompt_cmd, "timeout": $timeout}]}] |
        .hooks.Stop += [{"hooks": [{"type": "command", "command": $stop_cmd, "timeout": $timeout}]}] |
        .hooks.StopFailure += [{"hooks": [{"type": "command", "command": $stop_cmd, "timeout": $timeout}]}] |
        .hooks.PreToolUse += [{"hooks": [{"type": "command", "command": $pre_tool_cmd, "timeout": $timeout}]}] |
        .hooks.PostToolUse += [{"hooks": [{"type": "command", "command": $pre_tool_cmd, "timeout": $timeout}]}] |
        .hooks.PostToolUseFailure += [{"hooks": [{"type": "command", "command": $pre_tool_cmd, "timeout": $timeout}]}] |
        .hooks.SubagentStart += [{"hooks": [{"type": "command", "command": $pre_tool_cmd, "timeout": $timeout}]}] |
        .hooks.SubagentStop += [{"hooks": [{"type": "command", "command": $pre_tool_cmd, "timeout": $timeout}]}] |
        .hooks.PreCompact += [{"hooks": [{"type": "command", "command": $pre_tool_cmd, "timeout": $timeout}]}] |
        .hooks.PostCompact += [{"hooks": [{"type": "command", "command": $pre_tool_cmd, "timeout": $timeout}]}] |
        .hooks.PermissionRequest += [{"hooks": [{"type": "command", "command": $perm_cmd, "timeout": $timeout}]}] |
        .hooks.PermissionDenied += [{"hooks": [{"type": "command", "command": $perm_denied_cmd, "timeout": $timeout}]}] |
        .hooks.Notification += $notification_matchers |
        .hooks.SessionEnd += [{"hooks": [{"type": "command", "command": $session_end_cmd, "timeout": $timeout}]}]
    ') || { ccm_die "Failed to update settings JSON"; return 1; }
    [[ -n "$new_settings" ]] || { ccm_die "Failed to update settings JSON"; return 1; }

    _ccm_backup_settings "$settings_file"
    _ccm_write_settings "$settings_file" "$new_settings"
    ccm_info "Claude Code hooks installed successfully."
    _ccm_warn_lookalike_hooks "$hooks_dir" "$new_settings" "$settings_file"
    echo "  Settings: ${settings_file}"
    if [[ -n "$claude_ver" ]]; then
        echo "  Claude Code: ${claude_ver}"
    else
        echo "  Claude Code: version unknown (claude CLI not found)"
    fi
    echo "  Hooks: UserPromptSubmit → BUSY, PreToolUse → BUSY, PostToolUse → BUSY"
    echo "         PostToolUseFailure → BUSY, SubagentStart/Stop → BUSY, Stop/StopFailure → clear signal"
    echo "         PreCompact/PostCompact → BUSY (compaction is busy work)"
    echo "         Notification → PERMIT (permission/elicitation) / clear signal (idle)"
    echo "         PermissionDenied → PERMIT, SessionEnd → SHELL"
    echo ""
    echo "  Restart Claude Code to activate the hooks."
    echo "  To remove: ccm remove-hooks"
}

# Remove ccm hooks from Claude Code settings
ccm_remove_hooks() {
    local home settings_file
    home=$(ccm_claude_home) || exit 1
    settings_file="${home}/settings.json"

    if [[ ! -f "$settings_file" && ( -e "$settings_file" || -L "$settings_file" ) ]]; then
        ccm_die "${settings_file} exists but is not a readable file (a broken symlink?)"
        return 1
    fi
    if [[ ! -f "$settings_file" ]]; then
        ccm_warn "No settings file found at ${settings_file}"
        return 0
    fi

    local new_settings
    local hooks_dir
    hooks_dir=$(_ccm_hooks_dir)
    new_settings=$(_ccm_strip_hooks "$hooks_dir" < "$settings_file") \
        || { ccm_die "Failed to update settings JSON"; return 1; }
    [[ -n "$new_settings" ]] || { ccm_die "Failed to update settings JSON"; return 1; }

    _ccm_backup_settings "$settings_file"
    _ccm_write_settings "$settings_file" "$new_settings"
    ccm_info "ccm hooks removed from ${settings_file}."
    _ccm_warn_lookalike_hooks "$hooks_dir" "$new_settings" "$settings_file"
    echo "  Restart Claude Code to apply changes."
}

# ─── CLAUDE.md integration ───

# lib/ccm_claude_md.py holds the section's text and markers and reads
# an installed section, shared with `ccm doctor`.
_ccm_claude_md() {
    "$CCM_PYTHON" "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/ccm_claude_md.py" "$@"
}

_ccm_claude_md_section() {
    _ccm_claude_md section
}

ccm_setup_claude_md() {
    local home
    home=$(ccm_claude_home) || exit 1
    mkdir -p "$home"
    _ccm_claude_md setup "${home}/CLAUDE.md"
}

ccm_remove_claude_md() {
    local home
    home=$(ccm_claude_home) || exit 1
    _ccm_claude_md remove "${home}/CLAUDE.md"
}
