# State machine

Formal reference for the ccm detection pipeline. The implementation is split across [`lib/ccm_detection.py`](../lib/ccm_detection.py) (orchestrator: `build_detection_context`, `resolve_state_from_context`, `apply_actions`), [`lib/ccm_activity.py`](../lib/ccm_activity.py) (primary path: `derive_state_from_events`, `classify_activity`, `map_activity_to_state`), and [`lib/ccm_rules.py`](../lib/ccm_rules.py) (legacy `DETECTION_RULES` fallback table). This document describes the design contract those modules must respect.

## Design principle

States answer one question: **does the user need to take action right now?**

- `PERMIT` — yes, the user must approve / dismiss / answer a modal
- `BUSY` — no, claude has the ball; wait
- `IDLE` — no, the user has the ball, but no immediate action is required
- `SHELL` / `DOWN` — environmental (claude not running)
- `IGNORED` — unknowable by choice: every claude pane is hidden via
  `@ccm_ignore`, so ccm makes no claim about the window's claude
  (SHELL/DOWN would assert "claude is not running" on evidence ccm
  deliberately excluded)

Background activity (leftover dev servers, phantom upstream events, cron-triggered processes) is **informational, not action-actionable** — it goes into a parenthesised suffix (`(bg)`, `(Nm)`) rather than the state label. The state label is the one-glance answer to "do I need to do something?"; suffixes carry context for users who want the deeper picture.

When choosing between adding a new state, a new rule, or a new suffix, ask the principle question first. If the new condition does not change "what should the user do right now?", it belongs in a suffix or stays implicit — not in the state label.

## States

| State | Icon | Meaning |
|---|---|---|
| `SHELL` | `■` | No `claude` process in the pane (the user is at a plain shell prompt, or the window has not been started). |
| `DOWN` | `○` | No pane process at all (window deleted while ccm was running). |
| `IDLE` | `●` | Claude is running and waiting for the next user input (`❯` prompt visible). |
| `BUSY` | `◉` | Claude is processing — thinking, streaming a response, running a tool, or paused mid-turn for a tool result. Any state where the ball is on Claude's side. |
| `PERMIT` | `⚠` | A permission request or confirmation is waiting for the user, on screen or in an external approval tool. `ccm send` never types into it, even with `--force`: the message is queued and delivered once the window is IDLE with an empty input box, or refused with `--now` or `--no-enter`. A PERMIT that comes only from a subagent's request follows the IDLE or BUSY rule for the main screen instead ([guide](guide.md#sending-prompts-between-projects)). |
| `IGNORED` | `⊘` | Every pane hosting `claude` is excluded via `@ccm_ignore` and no visible pane hosts one. Not a rung of the ladder — a visibility verdict: ccm cannot answer. `ccm send` always refuses (never queued, never auto-started) and points at `ccm unignore`. |

`STATE_PRIORITY` (used for dashboard sorting and status-bar collapsed indicator): `PERMIT < BUSY < IDLE < SHELL < DOWN`. Smaller number = higher priority.

## Window-to-pane projection

A tmux window can host multiple panes, but ccm reports a single state per window (per project). The projection rule is **aggregation with sliver exclusion**:

1. Filter out panes shorter than `SLIVER_HEIGHT_THRESHOLD` (4 rows by default, `CCM_SLIVER_HEIGHT_THRESHOLD` overrides). Such panes cannot render Claude's `❯` prompt + accept-edits indicator + footer, so capture-pane–based prompt detection silently fails and the pane false-reads BUSY (children present, no prompt visible).
2. Aggregate the remaining panes by priority: `PERMIT > BUSY > IDLE > SHELL`. The window state is the most attention-needing pane's state.
3. If every pane is below the threshold (impossible in practice), bypass the filter — better to give a possibly-wrong answer than fall through to SHELL on a window full of slivers.
4. Visibility verdict, checked before SHELL/DOWN is allowed to stand: ignored panes never enter the aggregation, but they are still probed for a `claude` process (same `find_claude_pid` predicate, same `ps_lines` — no extra subprocess). If at least one ignored pane hosts claude and the aggregated answer would be SHELL (no visible claude) or DOWN (no visible pane at all), the window resolves to `IGNORED` instead: SHELL/DOWN claim "claude is not running", which ccm has no basis for while the only claude is deliberately unseen. Any visible claude answers normally — IGNORED never masks a PERMIT/BUSY/IDLE the user can actually see.

This rule satisfies two competing requirements simultaneously:

- **Multi-pane Agent Teams** (and any deliberate `prefix " ` / `prefix %` split): the user can see all panes at once and wants the window's reported state to surface attention-needing panes even when focus is on a different teammate. A single PERMIT teammate shows `⚠ PERMIT` for the whole window.
- **Sliver / orphan panes**: a 1-row pane holding a long-idle `claude --continue` falsely reads BUSY because the prompt cannot render in 1 row. Excluding it from aggregation prevents the invisible pane from infecting the visible window state.

Panes belong to a window by its tmux window id (`#{window_id}`), not its `session:index`. The detection pass, the hooks, auto-exit, window names, the dashboard and the status bar match windows and panes by id and write window options to the id, so a window renumbered between two listings keeps its own panes and state. A window linked into several sessions has its panes listed once per session; each pane counts once. A window whose id cannot be read is not detected, on the full or the fast pass: it keeps its previous state and nothing is written to it, and hooks do not write to it either. Auto-exit looks at each window once, however many sessions list it.

Work-clock history is stored in the window's `@ccm_work_clock` and
`@ccm_work_clock_ts` options. Periodic detection, send rechecks, spool readiness,
and auto-focus use the same reader and staleness rule. Unchanged clocks expire
after `SPINNER_STALE_RELEASE_SEC` (default 30 s); missing or malformed history
conservatively treats a visible clock as ticking. The clock is the footer's
parenthesised elapsed time (or a retry countdown). When a narrow pane drops the
elapsed time in favour of the thinking hint (`(deep in thought)`), there is no
clock to persist: the spinner glyph is what still moves, but it cycles on a fixed
two-second period that a poll interval can sit on, so movement is looked for
within one pass instead — the pane is captured up to two more times, half a
second apart by default, and a changed glyph marks the turn as running
(`_spinner_moves`). A frozen frame, or
the fixed `●` of reduced motion, never changes and earns nothing. The detection
pipeline persists observations; direct pane checks read without refreshing them.

### Auto-focus on attach

`reset_window_after_attach` (called from every ccm-mediated attach path: `cmd_attach`, dashboard `_do_attach`, dashboard tree-mode attach) calls `auto_focus_attention_pane(win_target)` after its existing wipes. If the window has multiple eligible (non-sliver) panes and one is in PERMIT and the active pane is not, focus is switched to the PERMIT pane via `tmux select-pane`.

Scope is intentionally narrow: PERMIT only. BUSY panes are interesting to monitor but do not require user input, and stealing focus to one would surprise users who deliberately positioned themselves elsewhere. Manual `prefix + N` window-switch is not hooked — the auto-focus only fires through ccm-mediated attaches.

Inactive panes also drive the `(bg)` UI affordance (state=IDLE with raw=BUSY: the conversation has returned to the user but the pane still shows tool output / has live tool subprocesses) when applicable.

## Detection backbones

The event-log path (`derive_state_from_events`) is the primary detection mechanism. The legacy `DETECTION_RULES` table is the safety net for cases where the event log is empty / malformed / in a post-`session_end` transient — the dispatcher commits the event-log state when derive returns non-`None`, and falls back to legacy otherwise. `CCM_USE_EVENT_LOG=off` (or `0` / `no` / `false` / empty, in any case) is a diagnostic kill-switch that skips the event-log derivation; the check for a session whose turn is unresolved and an external approval tool's report still apply. The unset default and any other value resolve to the auto dispatch. One exception short-circuits the dispatch itself: raw=IGNORED never reaches the event-log read — the verdict is about visibility, not activity, and the log belongs to sessions ccm chose not to watch (derive would read their absence from the visible process tree as `pid_present=False` and answer SHELL, overriding the verdict).

### Activity session identity and transcript bounds

The pane PID's registration is read and validated once. `ccm_agentview` resolves
its `parkedJobId`, when present, through the roster and saved job's explicit
full `sessionId`. Conflicting IDs or directories, malformed IDs, and an
unresolvable mapping stay unknown. A saved job may establish identity even
when no worker is listed; this does not assert that the worker is live.
Custom configuration homes cannot be joined to the default-home transcripts.

The resolved activity ID keys hooks, events, the exact transcript, and the
window's session cache. Parked targets and explicit fast-path IDs never fall
back to another transcript. An unresolved parked mapping clears the cached ID
and initially resolves to BUSY for a running pane, with visible PERMIT taking
precedence. SHELL/DOWN/IGNORED retain their process or visibility meaning.
No CLI command or daemon mutation is needed.

Hooks update a window directly (its state option, name, PERMIT and
completion notifications) only for the window the firing session belongs
to: the window whose session cache holds that session or, while the cache
is empty, the window holding the hook's own pane (`TMUX_PANE`) when that
pane's Claude is the hook's nearest `claude` ancestor. A completion
notification is checked again when it is sent, and a pane's unread mark is
set or cleared only for that pane's Claude. A session elsewhere on the same
directory (another terminal, an IDE, Claude Desktop) still writes its own
signal and events, which no window reads.

For unresolved sessions, `@ccm_unresolved_idle` stores the display process and
registration identity, first/latest observation times, work clock, and credited
idle seconds. Let W be `BUSY_STALE_RELEASE_SEC` (default 60), R the nonnegative
`CCM_RECONCILE_INTERVAL` (default 20), and S the positive tmux `status-interval`.
The periodic detection cadence is P = max(1, ceil(R/S)) × S; the allowed gap is
max(W, 2P + 2 seconds), allowing one missed cycle and rounding slack. Invalid
settings use R=20/S=15; a zero status interval is treated as S=1 for observation
budgeting (it does not enable disabled polling).

Same-identity, same-clock, consecutive IDLE observations within that gap add
min(elapsed, max(1, floor(W/2))) credited seconds. The first observation earns
zero; release requires credited seconds strictly greater than W. This works
with dashboard and status-only cadences without counting an entire long
unobserved interval. At W=60: 2 s polls release at 62 s, 20 s polls at 80 s,
and 120 s polls at 360 s. Longer gaps reset credit, rather than earning any.
Missing/malformed/future/reversed history, invalid credit, changed identity or
clock, or a previous-state mismatch reset it too. Older histories without the
credit field start fresh. Non-IDLE or resolved observations clear the history.

A previous-state mismatch includes a BUSY hook update after release to IDLE.
The bulk window query carries both history and status interval; direct callers
read the options. `apply_actions` persists observation history even when the
state rule says HOLD_NO_WRITE, so a BUSY startup observation clears old idle
evidence. The only current HOLD rule requires raw=BUSY; an unresolved release
requires raw=IDLE and has no hook/JSONL evidence, so it uses default/WRITE and
cannot alternate due to a retained BUSY state. Auto-exit retains its separate
sustained-IDLE interval. No events or other transcript are used for this release.

`ccm debug trace` does not write either the state, session cache, or idle history.
Its `idle_credit=stored->candidate` and `gap` fields show saved evidence and the
same candidate the real detector would commit. Without periodic detection or
the dashboard, the saved history does not advance; a trace-only loop is not a
simulated writer. The JSON scan log also includes credited seconds and gap.
The hand-off warning remains limited to SHELL windows that may launch
`--continue`; an already connected conversation has no pending launch.

The transcript reader walks backwards in 32 KiB blocks, stopping once the
latest assistant and any newer user activity have been found. A changed file
costs at most 1 MiB of reads and 200 non-empty record parses. Complete lines
within that budget are parsed as JSON, so nested `type` fields cannot masquerade
as top-level activity; a partial line at the byte boundary is discarded.
Both activity and individual record size are bounded by this byte budget.
Results use the bounded LRU keyed by path, `mtime_ns`, and size. Records beyond
the limits remain unknown; same-size rewrites preserving `mtime_ns` are not
observable through this cache key.

### Legacy backbone — `DETECTION_RULES` table

The legacy table is intentionally minimal: it exists only to produce a sensible state when the event-log path declines to answer. All hook / JSONL freshness reasoning lives in the event-log path. Each rule constrains the input `DetectionContext` (raw, hook_state, hook_age, prev_state, jsonl_age, jsonl_last_stop_reason, claude_pid_age) and emits a resolved state. First match wins.

1. `process_ignored` — raw=IGNORED → IGNORED (visibility verdict; first so no hook/JSONL evidence from a deliberately-unwatched session can resurrect an activity claim — `hook_fresh_busy` would otherwise win for a few seconds after a session is ignored)
2. `process_down` — raw=DOWN → DOWN
3. `process_shell` — raw=SHELL → SHELL
4. `hook_fresh_busy` — fresh BUSY hook (< 2 s) + recap-gap guard → BUSY
5. `startup_transient_raw_busy` — raw=BUSY + young pid + no hook → IDLE (MCP loading window)
6. `raw_busy_passthrough` — raw=BUSY → BUSY (no-hooks process-tree fallback)
7. `jsonl_user_prompt_pending` — raw=IDLE + fresh `user_pending` JSONL → BUSY (pre-record thinking phase), unless `compaction_settled`: the latest event the event-log path reads (main conversation, trailing phantom subagents dropped) is `compacted` and `jsonl_after_reply` is `summary` (`ccm_activity.compaction_settled`; false with the event log off). The fast path, whose raw is the stored state, so keeps an `IDLE` the full pass settled on until anything else is written, except while the BUSY signal the compaction's hooks wrote is fresh enough for `hook_fresh_busy`
8. `raw_permit_passthrough` — raw=PERMIT → PERMIT (capture-pane modal footer fallback)
9. `default` — final catch-all → trust raw state

### Event-log backbone — `derive_state_from_events`

A pure function over `(events, jsonl_stop_reason, jsonl_age, pid_present, claude_pid_age, raw, now, agent_ts, agent_permit_ts, interrupt_age, after_reply)`. Decision tree:

1. `pid_present=False` → `SHELL` (process tree authoritative)
2. Subagent events are set aside first. A subagent's hooks fire under the main conversation's session id, and a background agent keeps working after the main turn has ended, so its events say nothing about whether the conversation is the user's to answer. The hooks keep a subagent's events out of the event log and the signal file, which describe the main conversation, in files only subagent hooks write: `<session_id>.agent-activity` (the time of the newest tool or lifecycle event of any subagent, `agent_ts`) and one `<session_id>.agent-permit.<agent_id>` per subagent whose permission request or denial waits for an answer (its signal line). The same agent's next event (a tool event, `SubagentStart` / `SubagentStop`) removes its file, and `SessionEnd` removes what is left; nothing the main conversation or another agent does answers it, because a background agent's request waits on its own while the main conversation goes on. The request carries no tool id, so an agent that starts another tool while one waits closes the waiting one early. The main conversation's state is decided from its own events first, without the request; the newest waiting request's time (`agent_permit_ts`) then makes the result `PERMIT` (`_agent_request_waiting`) unless the main conversation's latest event is `session_end`, or `raw=="IDLE"` and the request is older than `PERMIT_MAX_TIMEOUT`. Past that limit the main conversation's own state stands, so a stale request cannot hide a newer main request. `read_hook_signal` reports a waiting request as PERMIT unless the main conversation's own signal is a PERMIT. Only finished request files are read (an agent part and nothing after it, not the `.<pid>` of a write in progress), newest first by modification time, opening at most `AGENT_PERMIT_MAX_READS`. A long run of subagent events or requests therefore cannot push the main conversation's last event out of the tail, and cannot overwrite or clear its signal. Logs written by earlier versions hold `agent` (dropped) and `agent_permit` (kept only while no `agent` follows it) lines; the earlier single `<session_id>.agent-permit` file is not read.
3. `events` empty / latest record malformed / unknown event type → `None` (defer to legacy)
4. Latest event is `session_end` with live pid → `None` (claude restarted, defer to legacy)
5. Latest event is permit-class (`permit_req` / `agent_permit` / `notify_permit`):
   - if `raw=="PERMIT"` (modal physically on screen) → `PERMIT` (capture-pane authoritative)
   - else if JSONL terminal stop_reason is fresher than the event → `IDLE` (silent permission resolution / Esc dismiss)
   - else if JSONL `stop_reason=tool_use` is fresher than the event AND within `BUSY_HOOK_JSONL_WINDOW` → `BUSY` (auto-approved permit, tool actively running)
   - else if `raw=="IDLE"` AND jsonl_age exceeds `PERMIT_MAX_TIMEOUT` (10 min) — for an `agent_permit` line in an earlier version's log, the line's own age, since the main transcript is usually quiet after the main turn ended — → `None` (stale-permit release — defer to legacy, which resolves to IDLE via `default`)
   - else → `PERMIT`

   **Stale-permit release.** A permit-class event can stay "latest" forever, because resolving a permission fires no hook at all (upstream gap, [#79651](https://github.com/anthropics/claude-code/issues/79651)) and an Esc-dismissed one fires no `Stop` either. Without this rule, a resolved permission would leave `⚠ PERMIT` on screen indefinitely.

   The rule does not endanger a menu still awaiting a selection: a live `AskUserQuestion` menu renders the footer `Enter to select · ↑/↓ to navigate · n to add notes · Esc to cancel` (`↑/↓ to navigate · Enter to select · Esc to cancel` from Claude Code 2.1.339), which `PATTERN_PERMIT_FOOTER` matches through its structural `Enter to \S… · …Esc to \w+` branch, so a displayed menu resolves to `raw="PERMIT"` and is caught by the first bullet regardless of age. The `raw=="IDLE"` gate therefore selects exactly the resolved-but-unreported case. Both halves are pinned for the known footer shapes by `test_ask_user_question_menu_footer_is_a_permit_footer` and `test_idle_composer_is_not_a_permit_footer`.
6. Latest event is start-class (`prompt` / `pretool` / `posttool` / `subagent` / `compact`, and `compacted` unless item 8 applies):
   - **Phantom-subagent shortcut** (`latest.type == "subagent"` AND `raw≠"PERMIT"`): Claude Code's upstream fires occasional spurious `subagent` events in idle periods; legitimate subagent invocations always come mid-conversation. Walk back through stacked phantom subagents to find the underlying rest marker, then resolve as if the phantom did not exist:
     - immediately-preceding non-subagent event is `notify_idle` → `IDLE` (Claude self-reported idle; the phantom does not invalidate that, even when raw briefly disagrees because `❯` is off-screen)
     - immediately-preceding non-subagent event is `stop` with terminal `jsonl_stop_reason` → `IDLE` (turn ended; same logic as case 9 below)
     - immediately-preceding non-subagent event is `stop` with mid-tool `jsonl_stop_reason` → `None` (tool may still be running; raw is authoritative — defer to legacy)
     - immediately-preceding non-subagent event is `session_end` → `None` (claude restarted; brief transient where raw is authoritative)
     - else → fall through to the next rules
   - else if JSONL terminal stop_reason is fresher than the event AND `raw≠"PERMIT"` → `IDLE` (Esc interrupt or hook silence within 60 s)
   - else if both event_age AND jsonl_age exceed `BUSY_HOOK_JSONL_WINDOW` (10 min) AND `raw≠"PERMIT"` → `None` (combined-stale fallback — defer to legacy, which resolves to IDLE via `default`. Catches other spurious upstream firings beyond the specific subagent shortcut above)
   - else → `BUSY`, subject to the stale-BUSY release in `map_activity_to_state`: `raw=="IDLE"` AND jsonl_age exceeds `BUSY_STALE_RELEASE_SEC` (60 s) → `None` (defer to legacy → IDLE)

   **Esc-interrupt release.** The Stale-BUSY release below is an *aging* guard: it infers "the turn ended" from an ABSENCE (no `Stop` hook, frozen transcript), and an absence has to be aged before it can be trusted. An Esc interrupt can leave positive evidence as well: Claude Code writes a `user` record whose text is `[Request interrupted by user]` or `[Request interrupted by user for tool use]`.

   `ccm_jsonl` recognises it and reports the synthetic terminal `JSONL_INTERRUPTED`, which joins `TERMINAL_STOP_REASONS` — so the existing "terminal stop_reason fresher than the event → IDLE" bullet above covers Esc. The one thing specific to it is which timestamp is compared: on an idle screen the age of the interrupt note itself (`interrupt_age`) stands for the record that ended the turn, since a tool result and its `PostToolUse` hook can share a second. An interrupted session releases in about a second instead of waiting out `BUSY_STALE_RELEASE_SEC`.

   Three properties of the record make it dangerous read naively, all pinned by tests. The phrase must be matched against the **whole** record text, never as a substring — Claude's note is the entire content of its record, so a substring test also fires on any message discussing interrupts, releasing a working session to IDLE. The other two: it is *newer* than the assistant turn it cut short (so counting it as activity resets the aging clock to the moment of the interrupt — restarting the very wait the guard is trying to end), and its `type` is `user` (so it would promote to `user_pending`, "the user just submitted a prompt", pinning BUSY for the full 10-minute window). It is therefore excluded from the activity age and from the prompt-pending promotion, and only counts when nothing newer follows it. On an idle screen, a start-class event can be compared with the note's own timestamp, taken only from the session's own transcript and only when the note is one of the three known spellings exactly and the record's whole content. A later real activity record, even without a usable timestamp, or a later `queue-operation` dequeue suppresses that timestamp. The activity age still uses the last real activity record.

   If the user presses Esc before the first reply text appears and neither a `Stop` hook nor an interruption record arrives, the stale-BUSY release below applies. An interruption event from any other source may end `BUSY` only if it can be matched to the current main turn.

   **Stale-BUSY release.** A turn can end with no terminal evidence at all — no `Stop` hook and no terminal transcript record — so a start-class event stays "latest" and the session would hold `BUSY` for the whole 10-minute window. The release fires on the conjunction `raw="IDLE"` AND frozen JSONL — raw alone is not trusted, because spinner detection can break on upstream text changes. The window is short by design: it only prevents flicker, while the real safety net for a genuinely working session (e.g. a long silent build whose JSONL also freezes) is `IDLE_EXIT_TIMEOUT` requiring 600 s of sustained IDLE before auto-exit. The guard reads the JSONL age, falling back to the age of the newest event when the transcript is unreadable (or to the time since a subagent last acted, `agent_ts`, when that is more recent: a foreground agent working under the main conversation's unfinished call keeps it fresh), so a session whose transcript ccm cannot find (missing file, drifted slug rule, brand-new session) still has a release path. The release applies to start-class origins and to ambiguous Stop evidence (see below); a BUSY promoted from a permit event (auto-approved tool, which may legitimately run for minutes) is exempt from the short window and keeps the promotion's own long-tool semantics.
7. Latest event is `notify_idle` → `IDLE`
8. Latest event is `compacted` (the end of a manual `/compact`, which can finish without a `Stop`), `raw=="IDLE"`, and `jsonl_after_reply` is `summary`: the transcript's newest timed assistant record has a terminal stop reason of its own, and after it come a compaction summary and nothing else (no other user record, queued message taken up, interrupt note or untimed assistant record) → `IDLE`. Subagent events after the `compacted` are passed over for this check only (a real one runs inside a turn, whose prompt the transcript would show). This is checked before item 6; in every other case `compacted` reads as the start-class `compact`, phantom-subagent shortcut included, as item 6 describes it.
9. Latest event is `stop`:
   - JSONL stop_reason terminal → `IDLE`
   - JSONL stop_reason `tool_use` or `user_pending` → `BUSY`; known progress is exempt from short stale release.
     An eligible `user` record appended after the latest terminal assistant record sets `user_pending`, including when both timestamps fall in the same second. Slash-command wrappers, prompt shell commands (`!cmd`) and the Esc interrupt note are not eligible.
   - Missing or other non-terminal stop reason → initially `BUSY`. If `raw="IDLE"`, the Stop has a valid timestamp older than `BUSY_STALE_RELEASE_SEC`, and the readable JSONL activity is also older than that window (or unavailable), return `None` and defer to legacy. The default window is 60 s, with strict `>` boundaries. A fresh Stop, fresh activity, unknown/future event timestamp, `raw="BUSY"`, or `raw="PERMIT"` prevents this release.
10. Final A' override: if `raw=="PERMIT"` and candidate ≠ `"PERMIT"` → `"PERMIT"` (capture-pane footer match wins)

### External approval tool

A tool that holds a subagent's permission request outside the terminal can report, per session, that a request waits for the user there (`ccm_approval.waiting_where`, read from the directory in `@ccm-approval-dir`; the record's form is in the guide). `build_detection_context` asks it about the window's watched Claude panes (`_external_wait`): once per pass, every non-ignored, non-parked pane with a live Claude is mapped to the session its registration names, a pane listed under several targets counting once; the window's panes' sessions are asked about, leaving out a session id that two panes share anywhere and a session whose own signal is `SHELL` (its `SessionEnd` has run while its process lingers). A report sets `external_wait` to the tool's name. `resolve_state_from_context` lays it over the result last: any state but `SHELL` / `DOWN` / `IGNORED` becomes `PERMIT`. It is evidence of its own, beside `agent_permit_ts`: `PERMIT_MAX_TIMEOUT` does not end it, and it ends only when the report does (the record is removed, its `until` or the writer's `alive_until` passes, or the generations differ). The report is not matched to the request files ccm's own hooks write, so it neither answers nor extends one of them. A `HOLD_NO_WRITE` rule does not stop such a `PERMIT` from being committed. `apply_actions` stores the tool's name in the window option `@ccm_permit_where` when the result is `PERMIT`, `raw` is not `PERMIT` and no asked session's own signal is a `PERMIT`, and clears it otherwise. The fast path shows `PERMIT` while that option is set, whatever a newer main-conversation hook wrote, until the next full pass decides again; for that time a main-conversation request can carry the tool's name. The report never makes a notification, and it never lets `ccm send` past a `PERMIT`: `permit_is_subagent_only` reads only ccm's own request files, and with `@ccm-approval-dir` set, a send to a window that the project list left out for sharing its directory with another runs detection for that window itself instead of borrowing the other's state, and refuses when that fails. The spool's delivery pass reads which windows carry each registered name (`ccm_spool.registered_windows`) once a pass when some queue has messages, and again for each queue under its lock just before delivery: a queue is delivered only when exactly one window carries its name both times, and to that window, detected on its own when the list shows another one (`ccm_spool.resolve_window`, which refuses a window renamed meanwhile or one whose detection failed). A name on two windows holds its messages. A window the list shows under its own id keeps the state detected in that pass, and the pane that takes the keys is read again just before typing (`ccm_spool._deliverable_pane`). Detection of a window on its own, for sending or delivery, runs with `build_project_list(strict=True)`, which raises `DetectionFailed` rather than carrying a failed window's previous state forward, and a send that cannot read `@ccm-approval-dir` at all is refused. `ccm reset` and unregistering clear `@ccm_permit_where`, and the fast path does not restore `PERMIT` from it when no state is stored. The debug trace and a sealed snapshot place session ids among the same pane rows as the full pass (every pane on the server but the docked dashboard, with their ignore marks).

## Invariants

These are tested by `TestPipelineInvariants` and `TestDeriveInvariants`. Each names the function it holds for; the state ccm commits can differ where the two paths meet (the event-log state wins when there is one, and an external approval tool's report is laid over the result).

- Legacy `evaluate_rules`: every call returns a state in `{SHELL, DOWN, BUSY, IDLE, PERMIT, IGNORED}`.
- Legacy `evaluate_rules`: raw=SHELL resolves to SHELL, and raw=DOWN to DOWN.
- Legacy `evaluate_rules` and the dispatcher: raw=IGNORED resolves to IGNORED (even against a fresh BUSY hook).
- `derive_state_from_events` returns either `None` or a state in `{SHELL, BUSY, IDLE, PERMIT}` — never IGNORED, which it is never asked to judge (the dispatcher short-circuits it).
- `derive_state_from_events`: `pid_present=False` resolves to `SHELL`.
- `derive_state_from_events`, with a live pid: `raw=="PERMIT"` pulls the result to `PERMIT` (or `None`, never `BUSY` / `IDLE`).

## Key discriminators (and why they exist)

### `event_age > jsonl_age`

Used by the start-class and permit-class release branches in `derive_state_from_events`.

The discriminator: a JSONL terminal stop_reason is treated as "this event was actually resolved" only when the JSONL terminal happened **strictly after** the event in question. Without this guard, a fresh prompt or a fresh permit_req fired right after a previous turn ended would falsely flip to IDLE — the JSONL terminal in that case belongs to the prior turn, not to anything related to the new event.

This is an information-theoretic invariant ("a completion signal must post-date the event it claims to complete"), not a heuristic threshold.

### `raw=="PERMIT"` precedence

Confirmation footers may start with an adjustment hint before `Enter`:
`←/→ to adjust · Enter to apply · Esc to cancel` (`/autocompact`),
`←/→ to adjust · Enter to confirm · s for this session only · Esc to cancel`
(`/effort`), or `Space to toggle · Enter to confirm · Esc to cancel`
(`/fast`). These forms are covered for Claude Code 2.1.280. A question's
list may also start with `↑/↓ to navigate` (`↑/↓ to navigate · Enter to
select · Esc to cancel`, Claude Code 2.1.339) unless the line also has a
`to switch` hint. Only these known prefixes are optional; arbitrary leading prose,
bare `Esc to close`, and the `/permissions` navigation footer
`←/→ to switch · ↓ to select · Esc to cancel` are not confirmation
signals. The entire confirmation footer must fit on one captured line.
The key names (`Enter`, `Esc`, `Tab`, `Space`) match in either case:
Claude Code 2.1.341 writes them in lower case (`enter to confirm · esc to cancel`).

Leading hints are registered one confirmation form at a time
(`/autocompact`, `/effort`, `/fast`). The `/permissions` navigation form
`↑/↓ to navigate · Enter to select · ←/→ to switch · Esc to cancel` stays
outside PERMIT: the presence of Enter anywhere among hints does not make a
panel a confirmation dialog. A leading hint that is not registered, such as
`Tab to switch`, is not detected. Capture new forms before adding them to
the list and test navigation exclusions alongside them.

The `/model` footer that starts with an Enter hint is a confirmation.
The bare Esc hints of an empty `/skills` and a disabled `/hooks` are not.

The capture-pane footer (`Esc to cancel · Tab to amend` for permission dialogs, or `Tab to amend · … · Esc to cancel` with other hints between; `Send or clear your message to answer · ctrl+s to stash` just above the composer (a blank row or a right-aligned hint may sit between), right below the dialog's last numbered option, for a permission dialog or question that waits while the composer holds an unsent message; rows inside the composer are typed text and never count as a footer; `Enter to confirm · Esc to <verb>` for confirmation modals, with intermediate `· <action key>` segments tolerated for forms like the v2.1.144 `/model` picker's `Enter to confirm · d to set as default for new sessions · Esc to cancel`; and, for footer-less permission dialogs such as WebFetch prompts or the Claude-in-Chrome site dialog, the deny option itself — an optionally cursor-prefixed numbered line starting with a negative word and ending in the inline `(esc)`, matched by shape because the label wording differs per dialog) is the most physical signal we have — the modal is literally on screen waiting for a keypress. This signal trumps all event-log and hook-based derivations. raw=BUSY does **not** get the same precedence: a leftover dev server or other child process would then read as BUSY.

### `claude_pid_age < STARTUP_GRACE_SEC`

A young claude PID (< 60 s) with raw=BUSY but no hook signal is almost certainly the MCP-loading startup transient (claude has children but hasn't drawn `❯` yet). The `startup_transient_raw_busy` rule demotes this to IDLE rather than reporting a false BUSY for 30 s after every attach.

## UI affordances

Two parenthesised suffixes communicate sub-state context that does not warrant a separate state label:

### `(Nm)` — stale-signal age

When a `BUSY` or `PERMIT` state survives past `JSONL_HOOK_GAP_TOLERANCE` (60 s) and the auto-release rules cannot safely fire (e.g. JSONL `stop_reason=tool_use` rather than terminal), the dashboard, `ccm status`, and status bar (mode 1 / 2) append a parenthesised hook-signal age to the state cell:

```
⚠ PERMIT (8m)  myproject
◉ BUSY  (2m)  another-project
```

This is the principled response to the limitation — when ccm cannot prove the signal is stuck, it surfaces the age so the user can judge. Implementation: [`ccm_render.signal_age_suffix(project_dir, state)`](../lib/ccm_render.py) is the single source of truth, used by all three renderers. Threshold is bound directly to `JSONL_HOOK_GAP_TOLERANCE` so the affordance appears exactly when the auto-release window has lapsed. Other states (`IDLE` / `SHELL` / `DOWN`) suppress the suffix — their hook signals are either absent or freshness-irrelevant.

### `(bg)` — background activity in user's turn

When the committed state is `IDLE` (the conversation turn has returned to the user) but `raw=BUSY` (claude has live child processes and the input prompt is not visible — e.g. tool output still on screen, leftover dev server still running), or the main conversation's latest `stop` carries a positive `bg` (Claude Code's `Stop` payload counted `background_tasks` plus `session_crons` still outstanding — a background agent or command, or a scheduled loop; Claude Code's own upkeep listed there (kinds `dream`, `auto-mode scan`, `memory import`) is not counted, nor is the connection a published Artifact keeps open for its comments and viewers (a `monitor` with no MCP `server` or `tool` whose description begins `live updates for artifact ` or `presence on artifact `, recorded as `artifact watch`), and the kinds of everything reported are kept on the event as `bgk` — and neither another `stop` nor `session_end` has been logged since; `background_work_reported`. A turn the user interrupts with Esc ends without a `Stop`, so its `prompt` / `pretool` lines do not end the note. `on-stop.sh` also keeps the newest `Stop`'s count in `<session>.stop-bg` (removed at `SessionEnd`), which decides when the 20-event tail holds neither a `stop` nor `session_end`. Subagent hook times are not used for this: Claude Code also sends a `SubagentStop` after an ordinary turn, and a background agent's progress reaches the main conversation as turns of their own, each ending in a `Stop` that reports what is left. There is no time limit: should Claude Code never run the turn that reports the work finished, the note and the auto-exit guard stay until the next `Stop` or the end of the session), the renderers append `(bg)` to indicate "Claude is at rest, but something it started is still running":

```
● IDLE (bg)  myproject
```

`(bg)` is drawn in BUSY's colour (the work is real, the window is still IDLE) and always beside Claude's own state — on the dashboard right after the name and `[N]`, on the status bar right after the state icon — ahead of the `▸ <name>` sidekick badge, so it never reads as the sidekick's. The dim `(Nm)` shares that slot.

On the dashboard the note names its work. `on-stop.sh` keeps, beside `<session>.stop-bg`, the tasks behind a positive count in `<session>.stop-bg-tasks` (JSON: each counted task's id, kind, label (the description, empty when it matches a known credential form; commands and cron prompts are never kept), and `since`, when the task started: carried over from the previous list for the same id and kind, and for a task new to the list the top-level timestamp of the first transcript line that names its id and has one, normally the launch result, looked up once after the signal is cleared, in one bounded pass that stops when every new id is found; the time of this `Stop` when there is no such line, the pass gives up, `perl` (with JSON::PP) is missing or the transcript is over 1 GiB; at most the first 20 tasks, so the age and `+N more` cover only those), removed when the count is 0 and at `SessionEnd`. The row reads `(bg <age>)` once the oldest `since` is a minute old, and the selected project's preview starts with up to three `bg: <kind> <age>  <description>` lines (the last `bg: +N more` when they do not fit). Display only: whether `(bg)` shows is still decided by the count. `(bg)` that comes from `raw=BUSY` alone has no list and stays plain.

Conceptually distinct from `(Nm)`: the stale-signal suffix is a "this might be stuck" hint, while `(bg)` is a positive statement about leftover processes. They are mutually exclusive — `(Nm)` only fires for `BUSY` / `PERMIT`, `(bg)` only fires for `IDLE`. `apply_actions` writes the `@ccm_bg_active` tmux window option whenever `state == "IDLE"` and (`ctx.raw == "BUSY"` or `ctx.background_work`); clears it otherwise. Auto-exit leaves a window with `@ccm_bg_active` set alone: exiting would end the work. `Project.bg_active` carries the flag to the renderers. `ccm send` treats `IDLE (bg)` exactly like plain `IDLE` — the user has the conversation ball regardless of background processes.

### `· <tool>` — answer in an external approval tool

When an external approval tool reports a waiting request and ccm's latest full pass found no dialog on screen and no `PERMIT` of the main conversation (`@ccm_permit_where`, see [External approval tool](#external-approval-tool)), the dashboard and `ccm status` add the tool's name after the state (`ccm_render.permit_where_note`):

```
⚠ PERMIT · tool  myproject
```

### `[N]` — multi-pane window

When a window has more than one pane (`Project.pane_count > 1`), the dashboard, `ccm status`, and status bar (mode 1 / 2) append `[N]` (where N is the pane count) immediately after the project name:

```
myproject [3]    ⚠ PERMIT (8m)
sideproject [2]  ● IDLE
```

Brackets render dim, the digit cyan, so the eye lands on the count without reading the chrome. Surfaces the multi-pane case (Agent Teams workflow, casual `prefix " ` / `prefix %` splits, leftover orphan panes from prior ad-hoc work) so the user can spot windows whose aggregated state may belong to a non-active pane. Combines freely with `(Nm)`, `(bg)`, and `*elapsed` — a stuck-PERMIT split-pane window reads `myproject [3]   ⚠ PERMIT (8m)`. Independent of state semantics; populated unconditionally from `panes_cache` in `build_project_list`. The marker is plain ASCII so column math is identical across all terminals and font configurations.

### `* elapsed` — recently completed turn

When a project transitions out of BUSY / PERMIT into IDLE, `apply_actions` records the timestamp in `@ccm_completed_at`. For `COMPLETED_AT_TIMEOUT` seconds afterward, the rendered row carries a `* <elapsed>` annotation right after the project name (and after `[N]` if the window has multiple panes):

```
myproject * 25s   ~/code/myproject
```

The marker is rendered only while `state == "IDLE"`. The dashboard suppresses it on BUSY / PERMIT rows (a project that bounced IDLE → BUSY within `COMPLETED_AT_TIMEOUT` would otherwise read `◉ BUSY * 5s`, which contradicts itself). As a defence-in-depth `apply_actions` also clears `@ccm_completed_at` whenever the project leaves IDLE — covers the rare IDLE → SHELL → IDLE bounce (claude crash + restart with no user attach) where no BUSY/PERMIT → IDLE rewrite would happen. Mode 1 / 2 status bars and `ccm status` do not render this marker at all.

The asterisk renders green to draw attention to the just-completed transition; the elapsed time itself is dim. Display-only — the marker does not feed back into the state machine. ASCII so column math is consistent.

## Time-window heuristics

Tunable thresholds and their defaults:

| Constant | Default | Purpose |
|---|---|---|
| `HOOK_FRESH_THRESHOLD` | 2 s | legacy `hook_fresh_busy` rule's "hook just fired" gate |
| `JSONL_HOOK_GAP_TOLERANCE` | 60 s | recap-phantom guard + Esc-release / silent-completion freshness window in derive |
| `BUSY_HOOK_JSONL_WINDOW` | 600 s | combined-stale fallback in derive (event AND jsonl both stale → defer to legacy) |
| `BUSY_STALE_RELEASE_SEC` | 60 s | stale-BUSY release in `map_activity_to_state` (BUSY candidate + `raw="IDLE"` + frozen JSONL → defer to legacy). A flicker-prevention window, not an estimate of the longest silent tool — the safety net against ending a working session is `IDLE_EXIT_TIMEOUT` (600 s of sustained IDLE). Separate knob via `CCM_BUSY_STALE_RELEASE_SEC` |
| `PERMIT_MAX_TIMEOUT` | 600 s | stale-permit release in derive (permit-latest + `raw="IDLE"` + frozen JSONL → defer to legacy). Separate knob from the BUSY window so the PERMIT axis can be tuned alone (`CCM_PERMIT_MAX_TIMEOUT`) |
| `STARTUP_GRACE_SEC` | 60 s | startup transient pid-age window (legacy `startup_transient_raw_busy`) |
| `SLIVER_HEIGHT_THRESHOLD` | 4 rows | minimum pane height to participate in window aggregation |

## Transition examples (lifecycle walk-through)

These walk the event-log path. The event sequence is the per-session tail of `$HOOK_DIR/<sessionId>.events.jsonl` (keyed on Claude Code's session UUID, resolved via `@ccm_dir → tmux pane → claude pid → ~/.claude/sessions/<pid>.json`); `jsonl_stop_reason` is the stop_reason on the most recent assistant record in `~/.claude/projects/<slug>/<sessionId>.jsonl`.

### Normal turn

| Step | Latest event | jsonl_stop_reason | State |
|---|---|---|---|
| Start | (empty) | — | (legacy) IDLE via `default` |
| User submits | `prompt` | — | BUSY (start-class branch) |
| Tool runs | `pretool` | `tool_use` | BUSY |
| Stop fires | `stop` | `end_turn` | IDLE |

### Esc interrupt (Stop hook does not fire)

| Step | Latest event | jsonl_stop_reason | jsonl_age | State |
|---|---|---|---|---|
| Streaming | `prompt` | (none yet) | 2 s | BUSY |
| User hits Esc, JSONL writes terminal | `prompt` | `stop_sequence` | 5 s (fresher than event) | IDLE (start-class release branch) |

### Permission auto-resolves silently

| Step | Latest event | jsonl_stop_reason | raw | State |
|---|---|---|---|---|
| Modal appears | `permit_req` | — | PERMIT | PERMIT |
| User accepts, tool runs | `permit_req` | `tool_use` (fresher than event) | BUSY | BUSY (permit branch tool-use override) |
| Tool finishes silently | `permit_req` | `end_turn` (fresher than event) | IDLE | IDLE (permit branch terminal release) |

## When editing the state machine

1. Edit the relevant branch of `derive_state_from_events` in [`lib/ccm_activity.py`](../lib/ccm_activity.py) (primary path) or `DETECTION_RULES` in [`lib/ccm_rules.py`](../lib/ccm_rules.py) (legacy fallback).
2. Set the `phase` field on any new legacy rule (`shell` / `startup` / `midturn` / `between_tools` / `idle` / `permit`, or `None` for genuine catch-alls). Update `TestRulePhaseAnnotations.test_specific_rule_phase_classifications` in `tests/test_rules.py` to register it.
3. Add tests:
   - `TestDeriveStateFromEvents` (`tests/test_activity.py`) for event-log changes (Context built directly, no mocks).
   - `TestEvaluateRules` (`tests/test_rules.py`) for legacy-rule changes.
   - `TestLifecycleSequences` (`tests/test_detection.py`) for end-to-end scenarios.
4. Run `python3 -m pytest tests/ -v` and verify property invariants in `TestPipelineInvariants` (`tests/test_detection.py`) / `TestDeriveInvariants` (`tests/test_activity.py`) still pass.
