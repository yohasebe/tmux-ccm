<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="assets/logo-light.png">
  <img alt="ccm — Claude Code Manager for tmux" src="assets/logo-light.png" width="380" align="left">
</picture>
<br clear="left">
<br>

[![tested](https://img.shields.io/badge/tested-Claude%20Code%20v2.1.357-brightgreen)](https://docs.anthropic.com/en/docs/claude-code)
[![license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![tmux](https://img.shields.io/badge/tmux-3.2%2B-blue)](https://github.com/tmux/tmux)

ccm is a tmux plugin for developers who run [Claude Code](https://docs.anthropic.com/en/docs/claude-code) across several projects at once. Each Claude session becomes a tagged tmux window with live state detection — so you stop tabbing through windows trying to remember which is mid-response, which is waiting for your approval, and which is idle.

It's effectively an **attention manager**: every project gets a state (BUSY / IDLE / waiting for permission), the dashboard sorts them by urgency, and one keystroke takes you to whichever needs you next.

A popup dashboard shows every project's state (busy / idle / waiting for permission) and git branch at a glance, and listening ports in its tree view. Snapshots restore project windows after a tmux restart. Desktop notifications surface only the projects that need attention.

ccm's value scales with parallelism: useful with 2–3 projects, daily infrastructure with 4+. Best fit for Max-tier users running agents across multiple projects in parallel.

## How ccm models your work

One **project** = one **folder** = one **tmux window**. A window holds any number of panes (Claude Code, a shell, a dev server, an Agent Teams teammate, …). The state of each Claude Code pane (PERMIT / BUSY / IDLE) aggregates up to its window, and ccm dashboard (`prefix + Tab`) switches between windows. This is the usual shape: two windows may also register the same folder, and each keeps its own state.

![ccm mental model: a tmux session contains windows (in the usual layout, each window = one project = one folder), every window holds Claude Code plus other panes, Claude Code state aggregates back to the window, and ccm switches between windows with prefix + Tab](assets/mental-model.svg)

**Dashboard** (`prefix + Tab`), with the [preview panel](#dashboard-preview-panel) turned on: every project with its state, the selected project's screen beside it, and the keys below.

![ccm dashboard: four projects with their Claude Code state (api-server waits for permission, recipe-blog and todo-react are busy, weather-cli is idle), and a preview of api-server's permission dialog](assets/dashboard.svg)

**When a project needs you**, its entry in the status bar turns to ⚠ and a desktop notification names it. `prefix + Tab` opens the dashboard with that project on top; select it and press `Enter` to reach the waiting dialog:

![From a waiting project to its dialog: the status bar marks api-server, a notification names it, the dashboard lists it first, and selecting it and pressing Enter opens its window with the permission dialog](assets/attention.svg)

## Features

- **Resource Management** — Idle Claude Code sessions auto-exit after 10 minutes to free memory and CPU; auto-restart and resume when you open the project with ccm
- **Dashboard** — Interactive popup with real-time Claude Code status (BUSY / IDLE / PERMIT)
- **Tree View** — Hierarchical session/window/pane display with navigation
- **Git Integration** — Per-project git branch
- **Port Detection** — Listening ports per project
- **Snapshots** — Save projects and restore their windows
- **Cross-Project Messaging** — `ccm send <project> <message>` delivers prompts between projects with state-based safety gating (PERMIT-safe), and queues for later delivery (store-and-forward) when the target is busy
- **Permission-Mode Visibility** — each project's Claude Code permission mode (manual / accept / plan / auto / bypass) shown in `ccm status` and the dashboard, so "this project never asks for permission" is never a mystery
- **Sidekick Support** — run a second agent CLI beside Claude in a split pane; ccm keeps it out of its own tracking and shows that it is there. See [Running a second model](docs/guide.md#running-a-second-model-as-a-sidekick-ccm_ignore) and [Relaying with a second agent CLI](docs/guide.md#relaying-with-a-second-agent-cli)
- **Auto-start** — Claude Code auto-launches when you attach to a project where it's not yet running
- **Status Line** — Inject active project status into tmux status bar
- **Multi-byte text** — CJK characters and emoji in project names align correctly across dashboard, status bar, and CLI tables
- **Agent Teams Compatible** — Works alongside Claude Code's [Agent Teams](https://code.claude.com/docs/en/agent-teams): manage projects with ccm while running parallel agents within each project

## Requirements

- tmux 3.2+
- Python 3.9+ (the `python3` on `PATH`; ccm remembers its real path in the runtime directory, `${TMPDIR:-/tmp}/ccm-<uid>/python`, so a version manager's shim is not run on every start. Delete that file to make ccm pick up a different Python.)
- [TPM](https://github.com/tmux-plugins/tpm) (or manual install)
- jq
- fzf
- [Claude Code](https://docs.anthropic.com/en/docs/claude-code) **v2.1.107+**
  (tested against v2.1.357 — see the badge at the top of this page)

## Installation

### With TPM (recommended)

Add to your `~/.tmux.conf`:

```tmux
set -g @plugin 'yohasebe/tmux-ccm'
```

Reload tmux and press `prefix + I` to install.

> ccm uses the standard plugin entry point, so any TPM-compatible
> plugin manager works — [TPM](https://github.com/tmux-plugins/tpm)
> or a drop-in replacement such as
> [tpack](https://github.com/tmuxpack/tpack). No ccm-specific
> configuration is needed either way.

### Manual

```bash
git clone https://github.com/yohasebe/tmux-ccm.git ~/.tmux/plugins/tmux-ccm
```

Add to your `~/.tmux.conf`:

```tmux
source-file ~/.tmux/plugins/tmux-ccm/ccm.tmux.conf
```

### Add to PATH

For CLI usage (`ccm add`, `ccm status`, etc.), add the plugin directory to your PATH:

```bash
# In your .zshrc or .bashrc
export PATH="$HOME/.tmux/plugins/tmux-ccm:$PATH"
```

### Zsh Completion (optional)

```bash
# In your .zshrc (before compinit)
fpath=($HOME/.tmux/plugins/tmux-ccm/completions $fpath)
```

## First-Time Setup

If you haven't used Claude Code before, complete the initial authentication first:

```bash
claude
```

This opens an interactive setup where you choose your plan (subscription or API key) and authenticate via browser. Once authenticated, run the setup wizard:

```bash
ccm init
```

This guides you through hooks installation, auto-restore, and status bar configuration in one step.

> [!NOTE]
> Hooks are automatically installed on plugin load (via TPM) and kept up to date on plugin updates. If you prefer manual control, use `ccm setup-hooks` and `ccm remove-hooks`.

## Usage

### Keybindings

| Key | Action | Default |
|-----|--------|---------|
| `prefix + Tab` | Toggle dashboard popup | Enabled |
| `prefix + T` | Toggle tree view popup | Disabled (opt-in) |
| `prefix + C` | Open ccm menu | Disabled (opt-in) |

Of ccm's own keys, only the dashboard's is bound by default, to avoid conflicts with other plugins. Tree view and menu are also accessible from within the dashboard by pressing `t` or `m`. ccm also sets `prefix + w` to tmux's session tree (`choose-tree -Zs`) and opens the dashboard when you click a ccm entry in the status bar.

To override the dashboard keybinding or enable the optional bindings, add to `~/.tmux.conf`:

> [!IMPORTANT]
> The options the plugin reads when it loads — `@ccm-key-*`, `@ccm-pane-labels` and `@ccm-auto-restore` — must be placed **before** the ccm plugin loads in `~/.tmux.conf`: before both the `source-file` line (manual install) and the TPM `run` line (TPM install). Placed after it, they are silently ignored. The other `@ccm-*` options are read each time they are used, so they also take effect when set later.

```tmux
set -g @ccm-key-dashboard "Tab"  # default; override to remap (e.g. "F12")
set -g @ccm-key-menu "C"         # optional: enable prefix + C for menu
set -g @ccm-key-tree "T"         # optional: enable prefix + T for tree view
set -g @ccm-key-search "/"       # optional: enable prefix + / to open the dashboard
                                  # directly in live-filter search (Unicode-safe,
                                  # type to narrow, Enter to attach, Esc to cancel)
```

> [!TIP]
> For even quicker access, bind a single key (no prefix) to toggle the dashboard via `@ccm-key-dashboard-noprefix`. For example, to use `F1`:
>
> ```tmux
> # Must come BEFORE the ccm plugin load line (see IMPORTANT above).
> set -g @ccm-key-dashboard-noprefix "F1"
> ```
>
> Press `F1` to open, `F1` again to close. The coloured ccm logo on the popup title is preserved (writing your own `bind-key -n F1 display-popup …` works mechanically but loses the logo unless you replicate the full `-T` format string).

> [!TIP]
> To keep the dashboard on screen while you work, dock it as a pane instead of a popup:
>
> ```tmux
> set -g @ccm-dashboard-dock top        # or bottom; off (default) keeps the popup
> set -g @ccm-dashboard-dock-size 40    # height in percent of the window (default 40)
> set -g @ccm-dashboard-dock-close-on-open on   # optional: close it after opening a project
> ```
>
> `prefix + Tab` then opens a full-width dashboard pane in the current window and closes it again. It follows you when you switch windows, and opening a project from it keeps it open; the window it leaves gets its layout back. See [the guide](docs/guide.md#docked-dashboard).

### Desktop Notifications

ccm can send desktop notifications (macOS and Linux) when project states change:

```tmux
set -g @ccm-notify "permit,completed"     # notify on PERMIT and completion
```

| Value | Behavior |
|-------|----------|
| `permit,completed` (default) | Notify on permission prompt and completion |
| `permit` | Notify when permission is needed |
| `completed` | Notify on completion (Claude finished responding) |
| `all` | All state changes |
| `off` | No notifications |

An idle session that ccm exits and a queued message that expires are announced under every value except `off`. [Sidekick attention](docs/guide.md#sidekick-attention-knowing-when-it-needs-you) has its own setting.

Enable notification sound:

```tmux
set -g @ccm-notify-sound "on"     # default: off (plays "Glass" sound on macOS)
set -g @ccm-notify-sound-name "Ping"  # optional: customize sound (macOS only)
```

#### macOS — install `terminal-notifier` (recommended)

By default ccm uses `osascript` for macOS notifications. Each notification is added to Notification Center and stays there until the user dismisses it. On a long-running multi-project setup this can accumulate hundreds of stale notifications and drive WindowServer / NotificationCenter to high CPU.

Installing `terminal-notifier` resolves this — ccm sends per-project group IDs (`-group ccm-<project>`) so a fresh notification for the same project **replaces** the previous one in Notification Center rather than stacking.

```bash
brew install terminal-notifier
```

ccm auto-detects it on `PATH` and uses it preferentially. No configuration needed.

> [!IMPORTANT]
> The first time `terminal-notifier` sends a notification, macOS may show a permission dialog — accept it. If you don't see ccm notifications afterwards, open `System Settings → Notifications → terminal-notifier` and confirm "Allow Notifications" is on. Notifications are delivered under terminal-notifier's own bundle id (independent of which terminal emulator you use), so the grant is one-time and works the same on Terminal.app / iTerm2 / WezTerm / kitty / ghostty.

If macOS never lets `terminal-notifier` post (it cannot get notification permission), have ccm send through `osascript` instead:

```tmux
set -g @ccm-notify-transport "osascript"   # default: auto (terminal-notifier when installed)
```

To bulk-clear ccm notifications from Notification Center (requires `terminal-notifier`):

```bash
ccm clear-notifications
```

This only removes notifications whose group id is prefixed with `ccm-` — notifications from your other terminal-notifier-using scripts (deploy alerts, monitoring, …) are left intact. The command reports the count it removed.

If you cannot install `terminal-notifier` and notice the accumulation problem, set `@ccm-notify "permit"` to skip the more-frequent COMPLETED notifications.

#### Linux — `notify-send`

ccm uses `notify-send` on Linux. There is no per-project dedup equivalent of macOS's `-group`, so set `@ccm-notify "permit"` to limit volume on long-running sessions.

`ccm clear-notifications` is macOS-only; on Linux there is no command-line API to enumerate or remove existing notifications, so the command reports "terminal-notifier is not installed" and exits.

### Status Bar

ccm shows active project status in the tmux status bar. Configure the display mode:

```tmux
set -g @ccm-status-line 2     # default
```

| Value | Mode | Description |
|-------|------|-------------|
| `0` | Icon | Priority icon with window indices appended to status-right (most conservative — does not change tmux's existing chrome) |
| `1` | Full | Replaces the window list with ccm-style colored entries |
| `2` | Dedicated line (default) | Adds dedicated status line(s) below the main bar with branch / port details for all projects |

Mode 2 is the default. Mode 0 is the most conservative choice if you want to leave your existing tmux theme untouched.

![The status bar in modes 0, 1 and 2 with the same four projects](assets/statusbar.svg)

Modes 1 and 2 hide tmux's window list and show ccm's projects instead, so
windows ccm does not manage do not appear in the bar. Choose mode 0 if you keep
ordinary tmux work in the same session — it leaves the window list alone.

#### Showing only running sessions

With many registered projects, most are `SHELL` most of the time and the one
that needs you is easy to miss. Modes 1 and 2 can list only the windows that
host a Claude session:

```tmux
set -g @ccm-status-line-hide-shell on
```

`IDLE` projects stay visible — the session is alive and waiting for you.
Only `SHELL` is hidden. Note that idle sessions auto-exit after `CCM_IDLE_EXIT_TIMEOUT`, so a
project you leave alone will drop off the bar once its session ends; it
returns when you attach and Claude restarts. The setting does not change the
dashboard or `ccm status`. Both list one row per folder; `ccm status --json`
lists every registered window.

#### Placing mode 1's entries on the left

Mode 1 writes into `status-right`, which tmux draws right-aligned, so the
entries sit next to your clock and the highest-priority one is rightmost —
that side survives when the bar runs out of room. To read them left to right
instead:

```tmux
set -g @ccm-status-line-position left
```

The entries move to the far side of the bar, highest priority first, filling
the space a blanked window list leaves empty. Nothing is written to
`status-left`; the padding that moves them lives in `status-right`, so your
theme's left segment is untouched. When the bar is too narrow to place them
without sliding under that segment, ccm keeps the right-hand layout rather
than clipping the entry you most need to see.

#### Mode 0 — Icon with indices

Appends a priority icon with window indices to your existing status-right. Your clock, battery, etc. are preserved. When active projects exist, window numbers are shown (e.g., `5: PERMIT ⚠`). When all are IDLE, a single `≡` icon is shown:

```
 ... your existing status-right ...   5: PERMIT ⚠   14:32
                                      └────────────┘
                                  window# + highest-priority state
```

| Priority | Condition | Icon | Color |
|----------|-----------|------|-------|
| 1 (highest) | Any project has PERMIT | `⚠` | Yellow |
| 2 | Any project has BUSY | `◉` | Orange |
| 3 (lowest) | All projects are IDLE | `≡` | Gray |

Click the icon to open the dashboard for full details.

#### Mode 1 — Full (ccm-style window list)

Replaces the standard tmux window list with ccm-style colored entries showing project name and status icon. Your existing status-right (clock, etc.) is preserved. A window whose sidekick waits for you gets a yellow `▸` after its icon (`todo-react:◉▸`); mode 2 shows sidekick names and working indicators.

```
 weather-cli:● │ todo-react:◉ │ recipe-blog [2]:◉ │ api-server:⚠ │ 14:32
```

#### Mode 2 — Dedicated status line

Adds one or more tmux status lines below the main bar. Shows all projects including idle ones, with git branch and port details when available. The main bar keeps its left and right segments; its window list is hidden.

```
 [demo]  (window list hidden)                                                  14:32
 ───────────────────────────────────────────────────────────────────────── (gutter)
 5:api-server (main):⚠  ·  3:recipe-blog (drafts) [2]:◉  ·  4:todo-react:◉  ·  2:weather-cli (main):●
```

| State | Icon | Color |
|-------|------|-------|
| PERMIT | `⚠` | Yellow |
| BUSY | `◉` | Orange |
| IDLE | `●` | Blue |
| SHELL | `■` | Dark gray |

Lines auto-expand based on terminal width and project count, up to three project lines; entries that do not fit are left out.

Override the default colour palette via tmux options if the dark-grey gutter clashes with your theme:

```tmux
set -g @ccm-status-bg         "#262626"   # entry-row background
set -g @ccm-status-gutter-bg  "#1a1a1a"   # one-row gutter between main bar and entries
set -g @ccm-status-fg         "#9E9E9E"   # default foreground
set -g @ccm-status-fg-dim     "#5a5a5a"   # separators / hints
set -g @ccm-status-current-bg "#505050"   # current project's background (modes 1 and 2)
```

In modes 1 and 2, the current project has a distinct background, including one space on each side, so it is easier to locate without widening the status entries.

Accepted values: hex (`#RGB` / `#RRGGBB`), `colour123` palette indices, or named colours (`red`, `blue`, `default`, …). Invalid values fall back to the default.

> [!NOTE]
> Mode 2 draws up to five status lines: the main bar, one gutter row and up to three project lines. It sets `status-format` slots 1–4 for them and clears the slots above, up to slot 16. If other plugins also use those indices, conflicts may occur.

### Dashboard Controls

| Key | Action |
|-----|--------|
| `↑↓` / `jk` | Navigate projects |
| `Enter` | Attach to selected project |
| `s` | Save snapshot |
| `p` | Preview pane content (`c` to copy) |
| `a` | Add new project |
| `n` | Rename selected project |
| `g` | Register existing window |
| `r` | Remove — choose [u]nregister (keep window) or [d]elete (close it; asks y/N). Also in the menu |
| `i` | Toggle ignore — hide/restore the project (see [Running a second model](docs/guide.md#running-a-second-model-as-a-sidekick-ccm_ignore)) |
| `x` | Review names and states, then exit Claude with screen checks; keep windows |
| `/` | Search projects |
| `t` | Switch to tree view |
| `u` | Review undelivered messages: resend or discard expired ones, check and discard held ones |
| `w` | Toggle sidekick attention — highlight a sidekick that is waiting for you (see [Sidekick attention](docs/guide.md#sidekick-attention-knowing-when-it-needs-you)) |
| `b` | Toggle [background-sessions section](#background-sessions-section-agent-view-coexistence) |
| `?` / `m` | Menu of actions and settings, including: prepare for logout, continue restore, choose/delete checkpoints, reset and exit Claude |
| `q` / `Esc` / `F1` | Close |

`ccm exit <name>` exits Claude while keeping its window; `ccm stop <name>` closes the window. Exit refuses BUSY/PERMIT unless `-y` is supplied. In PERMIT, Escape rejects the pending tool call. Menu actions provide confirmation and readable results; see the [guide](docs/guide.md#logout-restoration-and-recovery).

### CLI Commands

```
ccm add <dir> [name]              Add project (creates window + starts Claude). If <dir>
                                  doesn't exist, prompts to create it (parent must exist).
ccm open <dir>                    Start Claude in current pane (split-pane use)
ccm register <window> [name]      Register existing window as ccm project
ccm unregister <name>             Unregister window from ccm (keep window)
ccm rename <name> <new_name>      Rename a project
ccm remove <name>                 Remove project window (kill window)
ccm attach <name|number>          Switch to project window
ccm list                          List managed projects
ccm status                        Show projects with status, permission mode, branch, ports
ccm status --json [name|self]     Window and sidekick states as JSON, for agents and scripts
ccm tree                          Show session/window/pane hierarchy
ccm ports                         Show listening ports per project
ccm capture [--copy] <name|index> Capture pane content (--copy: clipboard)
ccm dashboard [--search]          Open interactive dashboard in this terminal (the key opens it in a popup)
ccm search                        Open the dashboard in live-filter search mode
ccm menu                          Interactive menu (for keybinding)
ccm snapshot save|load|list|delete  Manage snapshots
ccm roles [target] [--clear]      Inspect or release restored pane roles
ccm prepare-logout [-y|--cancel]   Save, protect or unseal a checkpoint
ccm finish-restore [-y]            End an incomplete restore with what is restored
ccm start <snapshot>              Restore from snapshot
ccm exit <name> [-y]              Exit Claude; keep window and sidekicks
ccm stop <name>|--all             Close project window (--all saves _autosave first, then closes this
                                  session's project windows; nothing closes unless a snapshot holds them)
ccm send <name> <msg> [flags]     Send a prompt to another project's Claude session
                                  flags: --file --stdin --no-enter --now --force --start -y --
ccm sidekick-send <msg> [flags]   Send a prompt to the sidekick agent CLI in this window
ccm spool list|cancel|clear-expired|clear-held|show|discard|resend
                                  Inspect / withdraw / acknowledge / resend queued (store-and-forward) messages
ccm bg list                       List external Claude Code agent-view sessions (read-only)
ccm init                          Interactive setup wizard (hooks, restore, status bar)
ccm setup-hooks                   Install Claude Code hooks (improved state detection)
ccm remove-hooks                  Uninstall ccm hooks from Claude Code settings
ccm setup-claude-md               Add ccm section to ~/.claude/CLAUDE.md
ccm remove-claude-md              Remove ccm section from ~/.claude/CLAUDE.md
ccm statusline                    Print one-line status (used by tmux status bar)
ccm inject-status                 Update tmux status bar (called internally)
ccm debug trace <target> [interval] [--max-time SECONDS] Live state-detection trace; target is a project, tmux pane/window, or session:index (read-only)
ccm errors [--clear]              View / clear the silent-exception log
ccm reset <name>                  Clear stuck runtime state (last-resort recovery)
ccm ignore [project]              Hide a pane (default: current) or project from ccm
ccm unignore [project]            Restore an ignored pane/project to ccm
ccm doctor [--verbose]            Show issues; --verbose includes all diagnostic details
ccm clear-notifications           Remove ccm notifications from macOS Notification Center
```

> [!TIP]
> Most commands have short aliases: `ls` (list), `st` (status), `a` (attach), `rm` (remove), `d` (dashboard), `reg` (register), `unreg` (unregister), `mv` (rename), `cap` (capture), `snap` (snapshot), `sl` (statusline).

### Status Icons

![How a project moves between states: SHELL, IDLE, BUSY and PERMIT, with what moves it from one to the next](assets/states.svg)

| Icon | State | Description |
|------|-------|-------------|
| ⚠ | PERMIT | Waiting for user permission |
| ◉ | BUSY | Claude is processing |
| ● | IDLE | Waiting for input |
| `* <elapsed>` | IDLE (recently completed) | Transient marker (asterisk green, time dim) shown on the dashboard for 30 s after BUSY/PERMIT → IDLE |
| `(bg)` | IDLE | Claude waits for your input, but work it started is still running (a background agent or command, a scheduled loop, a leftover process). Drawn in BUSY's colour beside Claude's state, ahead of any sidekick badge; auto-exit leaves the window alone. On the dashboard and in `ccm status`, `(bg 9h)` says about how long the oldest recorded task has run, and the dashboard preview lists each one |
| `[N]` | (any state, multi-pane window) | Pane count marker (brackets dim, digit cyan) when a window has more than one pane |
| `⊘` | (any state) | Hidden-pane marker (dim): the window has a pane excluded from ccm via `CCM_IGNORE` |
| `▸ <name>` | (any state) | Sidekick marker: a pane in the window is running an external agent CLI. Dim while it sits there; yellow `▸ <name> ⚠` while it waits for you (with sidekick hooks installed, or read from the screen for Codex and Antigravity `agy`); for those two also `▸ <name> ◉` in BUSY's colour while it works. With several sidekicks, each name carries its own state (`▸ codex ◉,agy ⚠`). Status bar mode 1 shows only the wait, as a yellow `▸`. The window's own state is unaffected |
| ■ | SHELL | Shell active, Claude not running |
| ○ | DOWN | Window not available |
| ⊘ | IGNORED | Every Claude pane in the window is hidden via `CCM_IGNORE` — ccm deliberately cannot see the window's Claude, so it claims no state. `ccm send` is refused and points at `ccm unignore` |

### Claude Code Hooks (Recommended)

For more accurate state detection, install Claude Code hooks:

```bash
ccm setup-hooks
```

This adds hooks to `~/.claude/settings.json` that signal state changes:
- **UserPromptSubmit** → BUSY when you submit a prompt (detects text generation)
- **PreToolUse / PostToolUse / PostToolUseFailure** → BUSY across tool execution
- **SubagentStart / SubagentStop** → BUSY when the event comes from the main conversation; events from a subagent itself are recorded apart and do not hold the window BUSY, so a subagent still running after the turn ends leaves it IDLE
- **PreCompact / PostCompact** → BUSY (context compaction is busy work)
- **Stop / StopFailure** → clears BUSY signal when Claude finishes responding
- **PermissionRequest** → PERMIT when a tool requires permission
- **Notification** → PERMIT (permission_prompt / elicitation_dialog) or clears signal (idle_prompt)
- **SessionEnd** → SHELL when Claude Code session ends (/exit, Ctrl+D, etc.)
- **PermissionDenied** → PERMIT when auto mode denies an action (check `/permissions` to retry)

When `CLAUDE_CONFIG_DIR` is set to an absolute path in the shell you run them from, `ccm setup-hooks`, `ccm remove-hooks`, `ccm setup-claude-md` and `ccm remove-claude-md` edit `settings.json` and `CLAUDE.md` in that directory instead of `~/.claude`, as Claude Code does, and refuse a value that is empty or relative. `ccm doctor` checks the same two files, and warns about such a value and checks `~/.claude` instead. Session history, transcripts and `hooks.log` are still read from `~/.claude`. The hooks are installed automatically from tmux's environment, which usually does not have the variable: run `ccm setup-hooks` yourself with the value your Claude sessions use, and again after updating ccm.

A subagent's permission request also shows as PERMIT, including a background agent's, even while you carry on in the main conversation. Claude Code does not tell ccm when you approve a request, so after you approve a long command, PERMIT can remain until the command finishes and the agent's next tool or lifecycle hook arrives. By default, a request more than 10 minutes old stops counting while the screen is idle. When another tool's hook answers permission requests outside the terminal, the dialog may not be on screen at all; answer it where that tool asks. If that tool publishes which sessions have a subagent request waiting for you there, set its directory with `set -g @ccm-approval-dir "<absolute path>"`. ccm then keeps the window PERMIT while the tool reports a waiting request, including one the tool held before ccm's hook saw it, and shows the tool's name after PERMIT (`⚠ PERMIT · <tool>`) when ccm's latest full detection pass found no dialog on screen and no PERMIT of the main conversation. Answering in the tool does not end a PERMIT that ccm's own hook recorded: that one still ends at the agent's next hook. See [External approval tools](docs/guide.md#external-approval-tools).

If you press Esc before the first reply text appears, ccm may receive neither a Stop hook nor an interruption record. With the default settings, the window can then stay BUSY for about a minute.

ccm has hook-independent fallbacks so detection keeps working when Claude Code stops firing hooks mid-session:

- **JSONL session-log heartbeat**: a fresh user/assistant record in the project's `~/.claude/projects/<project>/<session-id>.jsonl` confirms the session is alive (housekeeping records are filtered out).
- **Permission dialog footer match**: the permission footer (`Esc to cancel · Tab to amend`, in either order) is detected directly from the visible pane.
- **`~/.claude/hooks.log` size canary**: ccm warns when this file exceeds 100 MB — a known cause of silent hook failure. Save a copy first, then clear it with `: > ~/.claude/hooks.log`.

Hook status is shown in the dashboard footer (Hooks: ON/OFF). `ccm status` shows Hooks: OFF when hooks are unavailable and retains diagnostic warnings; the normal Hooks: ON line is omitted. If hooks are already installed, `ccm setup-hooks` will skip re-installation. If ccm moves to a different path, the hooks are installed again from the new path; hooks left from the old path are listed, and you delete them from the settings file by hand.

To remove: `ccm remove-hooks`

### Snapshots

Save your projects and load their windows later:

```bash
ccm snapshot save my-workspace
ccm snapshot list
ccm start my-workspace
```

The `_autosave` checkpoint is checked every 2 minutes and after project operations. Identical or protected content is left intact. Use `ccm prepare-logout` to save and protect it; `ccm prepare-logout --cancel` releases protection. Saving supports one managed session. v2 restores splits, cwd and roles in your login shell; shell startup files run normally. Before logout run `ccm prepare-logout`; after login run `ccm start _autosave`. Open the windows you need to resume Claude in their reserved primary panes, or eligible shells when readable roles contain no primary; resume sidekicks manually using `ccm roles` guidance. Do not also restore this environment with tmux-resurrect.

```bash
ccm start _autosave   # restore previous session
```

#### Auto-Restore on tmux Start

Automatically restore the last `_autosave` snapshot when tmux starts:

```tmux
set -g @ccm-auto-restore "on"    # default: off
```

When enabled, ccm loads the `_autosave` snapshot via TPM on tmux startup (only if no ccm projects are already loaded, and no other running tmux server is the one `_autosave` is saved from).

### Idle Auto-Exit

Claude Code sessions that remain idle are automatically exited to free system resources; the window you are looking at is left alone. When you open an exited project with ccm (`ccm attach`, or Enter in the dashboard or tree view), Claude Code restarts with `--continue` and resumes the conversation.

```tmux
set -g @ccm-idle-timeout "10"    # minutes (default: 10, 0 to disable)
```

### Codex sidekick notifications

Persist the all-window default in `~/.tmux.conf`, then reload it. Install and trust the Codex hooks separately. Window overrides win over `set -gw`, then `set -g`; without a setting, notifications are off. Window-only exceptions are not saved in snapshots. See the [guide](docs/guide.md#sidekick-completion-v1) for delivery and approval handling.

```tmux
set -g @ccm-sidekick-notify on
set -g @ccm-sidekick-notify-limit 20
set -g @ccm-sidekick-notify-excerpt on
```

### Dashboard Preview Panel

Show a live preview of the selected project's terminal content alongside the project list:

```tmux
set -g @ccm-preview "on"              # default: off
set -g @ccm-preview-position "right"  # or "bottom"
set -g @ccm-lang "en"               # en / ja
```

The preview updates when you move the cursor and refreshes automatically. ANSI colors (256-color and RGB) are rendered. Requires terminal width ≥ 80 columns (right position) or height ≥ 20 rows (bottom position). Can also be toggled from the dashboard menu (`m`).

### Auto-Start Claude Code

When you open a project whose Claude Code has exited (SHELL state) with `ccm attach`, the dashboard or the tree view, ccm automatically restarts it with `--continue` to resume the conversation (always `--continue` for an existing shell; only `ccm add` types plain `claude`, and only when ccm can see that the directory has no conversation yet. Nothing is chained behind `--continue`, so a failure to resume stays on screen instead of silently starting a new conversation). Right before typing the command it re-reads the window: nothing is typed if a pane already hosts Claude by then (for example after an update relaunched it in place), or if no pane can be verified as a shell prompt.

```tmux
set -g @ccm-auto-start "on"     # default: on (set to "off" to disable)
```

Also configurable from the dashboard menu (`m`).

### Background-Sessions Section (agent-view coexistence)

Claude Code 2.1.139 introduced an agent view (`claude agents`, `claude --bg`, `claude attach`) that runs sessions under a per-user supervisor daemon. ccm can surface these external sessions as a read-only section below the project list, so a single dashboard shows both ccm-managed project windows and out-of-tmux background sessions.

```tmux
set -g @ccm-bg-section "always"   # default: off
```

Off by default — window-as-project workflows are unaffected. Press `b` in the dashboard to toggle on demand without persisting the setting, or set `always` (also reachable from the dashboard menu `m`) to keep it visible across opens. Pressing `Enter` on a bg row opens a fresh tmux window (not a ccm project) and runs `claude attach <short>`; when this session already has one window attached to that conversation, `Enter` switches to it instead. The attach window is not a ccm project, so auto-start does not act on it. ccm only observes the daemon's `roster.json` and per-session `state.json`; dispatch and stop stay with the `claude` CLI itself. Outside the dashboard, `ccm bg list` prints the same data. When a project's newest conversation was handed to a background session with `/bg` and the CLI still counts that session as live, `claude --continue` starts fresh there; ccm says so — on the dashboard, in `ccm status` / `ccm doctor`, and right after it types the launch command on attach — and names the `claude attach` / `claude stop` exits.

### Anti-Flicker

ccm automatically sets `CLAUDE_CODE_NO_FLICKER=1` to reduce UI flicker when running Claude Code inside tmux. No user configuration needed.

## Tips

### Make Claude Code Aware of Other Projects

By default, each Claude Code session is isolated and unaware of your other projects. `ccm setup-claude-md` changes that by adding a ccm section to your global Claude Code instructions (`~/.claude/CLAUDE.md`):

```bash
ccm setup-claude-md     # add ccm section to ~/.claude/CLAUDE.md
ccm remove-claude-md    # remove it
```

That section teaches every Claude Code session two things.

**Discovering and inspecting sibling projects** — `ccm list`, `ccm status`, and `ccm capture`. A session can then check how a library is used in another project, or read another project's `CLAUDE.md`. `ccm capture` covers split windows too: it captures every pane, labelled with what is running in it, so pointing it at the session's *own* project is how a Claude session reads the pane beside it.

**Sending prompts with `ccm send`** — worth knowing before you run the command, because this one *writes*: it types a prompt into another project's Claude session. The instructions include the state policy that keeps it safe, above all that a session showing a permission dialog is never typed into, even with `--force`.

`ccm setup-claude-md` prints the full text and asks for confirmation before writing anything, so you can read exactly what will be added. When the file already has a ccm section with another text, such as one an earlier version added, it shows the difference and asks before replacing that section; `ccm doctor` reports such a section.

### Organize Projects by Category with tmux Sessions

Use separate tmux sessions to group projects by context (e.g., work, OSS, hobby). `ccm add` creates project windows in your current session, while the dashboard and status bar show projects from all sessions.

```bash
tmux new-session -s work       # Work projects
tmux new-session -s oss        # Open source projects

# In each session, add projects as usual:
ccm add ~/code/auth-service
ccm add ~/code/dashboard-ui

# Switch between sessions:
tmux switch-client -t oss      # Standard tmux session switching
```

> [!TIP]
> This pairs well with snapshots. Snapshot saving supports one managed session and refuses inventories spanning multiple managed sessions.

## How It Works

- Projects are tmux windows tagged with `@ccm_project` and `@ccm_dir`
- Claude Code state is detected via hook signals + process tree inspection (with prompt pattern matching as supplement)
- Completion marker (`* <elapsed>`) is shown on the dashboard for 30s after BUSY/PERMIT → IDLE transitions
- Works with any tmux theme — ccm auto-detects theme changes to status-right

## Uninstall

> [!IMPORTANT]
> Do step 1 **first**, while ccm is still installed. It undoes changes ccm made to Claude Code's own configuration, and once the plugin directory is gone the commands that undo them are gone too.

1. Detach ccm from Claude Code:
   ```bash
   ccm remove-hooks        # remove ccm's hooks from ~/.claude/settings.json
   ccm remove-claude-md    # remove the ccm section from ~/.claude/CLAUDE.md
   # Only if you installed sidekick attention hooks (guide feature):
   ccm remove-sidekick-hooks kimi
   ccm remove-sidekick-hooks grok
   ccm remove-sidekick-hooks codex
   ```
   The hooks are registered with absolute paths into the plugin directory, so leaving them behind means Claude Code keeps trying to run scripts that no longer exist on every event. The `CLAUDE.md` section would likewise keep instructing sessions to use commands you have removed.

2. Remove from `~/.tmux.conf`:
   ```tmux
   # Delete this line:
   set -g @plugin 'yohasebe/tmux-ccm'
   # Or if using source-file:
   # source-file ~/.tmux/plugins/tmux-ccm/ccm.tmux.conf
   ```

3. The status lines, key bindings and tmux hooks that ccm set stay in a tmux server that is already running until that server next exits; reloading `~/.tmux.conf` does not remove them. A server started afterwards has none of them.

4. Remove ccm's files:
   ```bash
   # Temp files
   rm -rf "${TMPDIR:-/tmp}/ccm-$(id -u)"

   # Runtime data, including your snapshots. Skip this to keep them
   rm -rf ~/.local/share/ccm
   ```

## Documentation

- [User Guide](docs/guide.md) — setup, everyday use, and handling sends and notifications
- [Diagnostics reference](docs/diagnostics.md) — detection, environment variables, logs, and detailed investigation
- [日本語版 README](README.ja.md) / [ユーザーガイド](docs/guide.ja.md)

## License

MIT
