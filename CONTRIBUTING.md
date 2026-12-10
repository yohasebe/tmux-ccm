# Contributing to ccm

Thanks for considering a contribution. This is a small project with a focused scope; the notes below describe how to get a change in efficiently.

## Getting set up

```bash
git clone https://github.com/yohasebe/tmux-ccm.git
cd tmux-ccm
```

Test prerequisites:

```bash
# Python test dependencies (hypothesis runs the state-invariant tests)
python3 -m pip install pytest hypothesis

# bash — bats-core for shell-side tests, which run a real jq. tmux is
# mocked almost everywhere; the few tests that start a server of their
# own are skipped without it
brew install bats-core jq tmux   # or: apt-get install bats jq tmux
```

## Keeping local detail out

The repository carries the tool, its tests and its documentation. Paths, addresses and the names of whatever else you happen to have open belong to your machine, not to it — in the diff and in the commit message alike.

If you keep local git hooks that check for such detail, they stay yours: none is part of the repository. The check below is the one the repository carries.

Every tracked file must also match a line of `scripts/tracked_paths.allow`, and every line there must match a tracked file. TPM installs ccm by cloning the repository, so whatever is tracked is shipped. CI checks this first:

```bash
python3 scripts/check_tracked_paths.py              # the index (next commit)
python3 scripts/check_tracked_paths.py --tree REV   # a commit
```

When a new file belongs in the repository, add the narrowest line that describes its place and kind, and stage the list with it.

## Running tests

```bash
# Python (detection logic, dashboard, status bar)
python3 -m pytest tests/ -v

# bash (hook setup + notify parity)
bats tests/
```

PRs must keep both suites green; tests require local sockets and process inspection.

Every Bats file loads `helpers/tmux_guard.bash` before its setup. Mocks may
precede its PATH spy; real tmux calls must use `-L` with a socket allocated by
`ccm_test_new_socket`. Before allocating a real server, the test itself must
use `[[ -n "$CCM_TEST_REAL_TMUX" ]] || skip "tmux not installed"` outside
command substitution. The allocator only allocates a name; it does not skip.
The helper uses an empty tmux configuration and a temporary
socket directory, cleans up allocated servers at file teardown, and fails the
file if any rejected call was recorded, even if its caller ignored exit 99.
Do not bypass the spy with an absolute tmux path or reset PATH around it.
The helper owns `setup_file` and `teardown_file`; per-test setup and teardown
remain available. Other Bats files and helpers must not define these two file
hooks. The static wiring check conservatively rejects literal definitions,
including indented, inline and `function` forms (even inside quoted examples);
do not define file hooks indirectly through `eval` or generated names.
Pytest's `block_live_subprocess` guards Python subprocess
calls separately; neither mechanism is an OS sandbox.

Store nested Bats test source in `tests/fixtures/` with a non-`.bats`
extension, then copy it into the temporary test directory. Do not embed test
declarations in heredocs in a `.bats` file. Run child fixtures with
`"$BATS_ROOT/bin/bats"` so they use the parent's Bats version.

Concurrency tests use explicit gates to control event order. Gate timeouts
must fail the test, and teardown must release waiting jobs. Keep actual elapsed
time checks separate from ordering checks.

## Code organisation

- `ccm` — bash dispatcher CLI
- `lib/ccm_core.py` — tmux/ps helpers, data model, dispatch
- `lib/ccm_constants.py` — constants, terminal patterns, modal classification
- `lib/ccm_settings.py` — shared regular-file settings reader
- `lib/ccm_jsonl.py`, `lib/ccm_signals.py` — transcript and hook signal I/O
- `lib/ccm_detection.py` — state-detection engine (event-log path + minimal legacy fallback)
- `lib/ccm_commands.py` — `cmd_*` subcommand handlers
- `lib/ccm_render.py` — terminal-output formatters (`print_*`, ANSI colours)
- `lib/dashboard.py` — curses TUI
- `lib/inject_status.py` — tmux status bar updater
- `lib/state_meta.sh` — bash icon table (kept in sync with Python `STATE_ICONS`)
- `hooks/` — Claude Code hook scripts that write event log + signal files
- `tests/` — pytest + bats suites

`docs/state-machine.md` is the formal reference for the detection pipeline (state model, event-log decision tree, legacy fallback table, time-window heuristics, lifecycle walk-throughs). Update it when changing detection.

## Documentation

- `README.md` (English) and `README.ja.md` (Japanese) must stay in sync — same structure, same content.
- `docs/guide.md` (English) and `docs/guide.ja.md` (Japanese) likewise, and so `docs/diagnostics.md` and `docs/diagnostics.ja.md`.
- Add an entry to `CHANGELOG.md` under `[Unreleased]` for any user-visible change.

## Claude Code release tracking

Each new Claude Code release can shift detection assumptions (modal footer wording, hook payload shape, JSONL record schema). When you update Claude Code locally:

1. Pull the verbatim CHANGELOG bullets for the new version (do not rely on a summary — footer wording changes are easy to miss in summaries).
2. Sample-check `/skills`, `/model`, `/hooks`, `/effort`, `/autocompact`,
   `/fast`, and the permission prompt with `tmux capture-pane -p`. Use a
   separate test session. Record unavailable account-dependent views as unverified.
3. If a modal's footer changed, update `PATTERN_PERMIT_FOOTER` in
   `lib/ccm_constants.py`, its classifier tests in `tests/test_constants.py`,
   and raw-state regressions in `tests/test_pane_state.py`. Test both live
   footer shapes and similar prose/navigation hints that must not match.
   Leading hints are an explicit list of verified confirmation forms:
   capture a new confirmation dialog with hints before Enter before adding
   its prefix.
   Preserve navigation exclusions, including `/permissions` with Enter
   in its navigation footer; structure alone does not classify the panel.
4. Unknown JSONL housekeeping record types are rejected by the activity
   whitelist in `lib/ccm_jsonl.py`; check new records against that contract
   before extending it.

See [the state-machine reference](docs/state-machine.md) for supported
footer forms and detection limits.

## Dev-only flags

These are not user-facing — they exist for screenshots, debugging, and test instrumentation. Do not document them in user-facing READMEs:

- **`@ccm-mock-state`** (tmux option) / **`CCM_MOCK_STATE=1`** (env var) — forces fast-path detection, which leaves out the full detection pass (no ps, no capture-pane). Useful for screenshots where you want a stable BUSY/PERMIT/IDLE icon mix without running real Claude Code sessions.
- **`CCM_DEBUG_TRACE=<path>`** — JSONL trace of every slow-path detection scan. Set via `tmux set-environment -g`, not shell `export`, so the tmux-spawned subprocesses see it.
- **`CCM_TRACE_ONLY_DIFF=1`** — restricts the above to scans where the state ccm settled on differs from the event-log derivation. Lets long-running traces stay small.
- **`CCM_USE_EVENT_LOG=off`** — diagnostic kill-switch that skips the event-log derivation. The check for a session whose turn is unresolved and an approval tool's report still apply.

## Pull requests

- Keep PRs focused on one change. Refactors and behaviour changes go in separate PRs.
- Include a test case for any detection change.
- Match existing comment style: state what the code does and why; don't narrate the change history (that's what the commit log is for).

## Reporting issues

Useful information to include:

- ccm version (`ccm version`)
- Claude Code version (`claude --version`)
- tmux version (`tmux -V`)
- macOS / Linux distribution
- For state-detection bugs: a `ccm debug trace <project>` capture covering the misbehaviour
