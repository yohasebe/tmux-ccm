#!/usr/bin/env python3
"""ccm core — subprocess helpers, observability, project model, CLI dispatch.

Pure constants, regex patterns, and the PERMIT-modal classifier
live in `ccm_constants` so submodules can import the values they
need without triggering ccm_core's body. Everything in this file
either has I/O side effects (`tmux_cmd`, `ps_snapshot`,
`log_caught_exception`), business logic (`build_project_list`,
`Project`), or is the entry-point dispatcher.
"""

from collections import namedtuple
import contextlib
from contextvars import ContextVar
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime

from ccm_settings import read_settings

# Single-instance guarantee. When invoked as `python3 lib/ccm_core.py
# <subcmd>`, Python loads this file as `__main__`. Submodules
# (ccm_commands, ccm_detection, …) imported at the bottom of this
# file then `import ccm_core` and find no entry in sys.modules under
# that name — Python re-executes ccm_core.py a second time as
# "ccm_core", giving us two instances of every module-level state.
# Aliasing __main__ to "ccm_core" turns that second load into a
# no-op so module-level dicts (e.g. log-file path, error counters)
# stay singletons. Harmless when imported normally.
sys.modules.setdefault("ccm_core", sys.modules[__name__])

# Pure constants (paths, thresholds, regex patterns, state metadata,
# PERMIT-modal classifier) live in ccm_constants. Pulled in as bare
# locals so this module's own body can use unqualified names; other
# modules import directly from ccm_constants.
from ccm_constants import (  # noqa: F401 (used as module-local names)
    ATTENTION_RESOLVED_GC_SEC,
    ATTENTION_WAITING_TTL_SEC,
    BUSY_HOOK_JSONL_WINDOW,
    CACHE_TTL,
    CCM_ATTENTION_DIR,
    CCM_DATA_DIR,
    CCM_GIT_CACHE_DIR,
    RECORDED_AGENT_NAMES,
    CCM_HOOK_DIR,
    CCM_NOTIFY_MARKER_DIR,
    CCM_PORT_CACHE_DIR,
    CCM_ROOT,
    CCM_SNAPSHOT_DIR,
    CCM_TMP_DIR,
    CLAUDE_CMD,
    CLAUDE_PROCESS_NAME,
    COMPLETED_AT_TIMEOUT,
    EXTERNAL_AGENT_COMMANDS,
    SIDEKICK_KEY_HOLDERS,
    SIDEKICK_SCREEN_READERS,
    TMUX_SERVER_FORMAT,
    sidekick_screen_reading,
    external_agent_name,
    is_recorded_agent,
    HOOK_FRESH_THRESHOLD,
    HOOK_SCRIPTS,
    IDLE_EXIT_TIMEOUT,
    IGNORED_CHILDREN,
    PATTERN_ACCEPT_EDITS,
    PATTERN_AGENTS_FOOTER,
    PATTERN_INPUT_PROMPT,
    PATTERN_MODEL_PICKER,
    PATTERN_PERMISSION_DIALOG,
    PATTERN_PERMIT_FOOTER,
    PATTERN_RESUME_MODAL,
    PERMIT_MAX_TIMEOUT,
    SHELL_FOREGROUND_COMMANDS,
    SLIVER_HEIGHT_THRESHOLD,
    STARTUP_GRACE_SEC,
    STATE_ICONS,
    STATE_PRIORITY,
    classify_permit_modal,
    is_agents_tui,
)


# ─── Subprocess helpers ───

# Global options read once for a pass (see `prefetch_global_options`):
# name -> value, or None when nothing is prefetched.
_GLOBAL_OPTIONS = None
_OPTION_SEP = "==ccm==option==sep=="


def prefetch_global_options(names):
    """Read several global options in one tmux process, for the pass
    that follows. Each is read by the same `show-option -gqv` a single
    read would use, so the answers do not change; a separator line
    keeps them apart (an unset option prints nothing). Reads of these
    names are then served from memory until `clear_global_options`, and
    a write to one of them through `tmux_cmd` or `tmux_batch` drops it,
    so it is read again live. On any failure nothing is kept and every
    value is read from tmux directly."""
    global _GLOBAL_OPTIONS
    names = list(dict.fromkeys(names))
    args = []
    for i, name in enumerate(names):
        if i:
            args += [";", "display-message", "-p", _OPTION_SEP, ";"]
        args += ["show-option", "-gqv", name]
    out = tmux_query(*args) if args else None
    if out is None:
        _GLOBAL_OPTIONS = None
        return
    values, current = [], []
    for line in out.split("\n"):
        if line == _OPTION_SEP:
            values.append("\n".join(current))
            current = []
        else:
            current.append(line)
    values.append("\n".join(current))
    if len(values) != len(names):
        _GLOBAL_OPTIONS = None
        return
    _GLOBAL_OPTIONS = {n: v.strip() for n, v in zip(names, values)}


def clear_global_options():
    global _GLOBAL_OPTIONS
    _GLOBAL_OPTIONS = None


def _prefetched_option(args):
    """The prefetched answer to a global option read, or None."""
    if (_GLOBAL_OPTIONS is not None and len(args) == 3
            and args[0] in ("show-option", "show-options")
            and args[1] in ("-gqv", "-gv")):
        return _GLOBAL_OPTIONS.get(args[2])
    return None


def _forget_written_option(args):
    """Drop a prefetched option that this command writes globally. A
    window or pane write leaves the global value, and so the cache,
    as it was."""
    if _GLOBAL_OPTIONS is None or not args or args[0] not in ("set", "set-option"):
        return
    flags = ""
    rest = iter(args[1:])
    for arg in rest:
        if arg.startswith("-") and arg != "-":
            flags += arg[1:]
            if "t" in arg[1:]:
                next(rest, None)          # the target, not the option
        else:
            if "g" in flags:
                _GLOBAL_OPTIONS.pop(arg, None)
            return


def tmux_literal(text):
    """`text` as tmux reads it literally where it expands formats
    (`new-window -c`, `split-window -c`, `display-message`): `#{...}`
    would substitute and `#(...)` would run a shell command, so every
    `#` is doubled."""
    return str(text).replace("#", "##")


def tmux_cmd(*args, timeout=5, strip=True):
    """Run tmux command, return stdout (stripped; with `strip=False` only
    the trailing newlines go, so the first line keeps its indent).

    Decodes output with `errors="replace"` because `capture-pane`
    can emit byte sequences that are not valid UTF-8 — terminal
    escape codes, half-rendered multi-byte chars, or random binary
    that another program wrote to the pane. A decode error here
    would propagate up and silently kill the entire detection
    cycle (inject_status / dashboard refresh), leaving every
    project's `@ccm_prev_state` frozen.
    """
    cached = _prefetched_option(args)
    if cached is not None:
        return cached
    _forget_written_option(args)
    try:
        r = subprocess.run(
            ["tmux"] + list(args), capture_output=True, timeout=timeout
        )
        if r.returncode != 0:
            return ""
        out = r.stdout.decode("utf-8", errors="replace")
        return out.strip() if strip else out.rstrip("\n")
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return ""


_socket_seen = None


#: The socket of plain `tmux`, with no `-L`, `-S` or TMUX_TMPDIR.
DEFAULT_SOCKET = os.path.join(os.path.realpath("/tmp"), f"tmux-{os.getuid()}", "default")


def tmux_socket():
    """The socket path of the tmux server commands here talk to, None
    when there is none. tmux takes it from $TMUX, so that is read first;
    outside tmux the server on the default socket is asked, once."""
    global _socket_seen
    inside = os.environ.get("TMUX", "").rsplit(",", 2)[0]
    if inside:
        return inside
    if _socket_seen is None:
        _socket_seen = tmux_query("display-message", "-p", "#{socket_path}") or None
    return _socket_seen


def socket_tag(socket_path):
    """A short file name part standing for a tmux socket."""
    return hashlib.md5(socket_path.encode()).hexdigest()[:12]


def server_file(directory, name):
    """The path in `directory` of this tmux server's own `name`: the
    servers share the temp directory. On the default socket, or when the
    server is not known, it is `name` itself."""
    socket_path = tmux_socket()
    if socket_path not in (None, DEFAULT_SOCKET):
        stem, ext = os.path.splitext(name)
        name = f"{stem}-{socket_tag(socket_path)}{ext}"
    return os.path.join(directory, name)


def running_dashboard(directory, name):
    """The pid in this server's dashboard file `name` when a process has
    it, else None."""
    try:
        with open(server_file(directory, name), encoding="utf-8") as f:
            pid = int(f.readline())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def tmux_query(*args, timeout=5, errors=None):
    """Like `tmux_cmd`, but a failure is None rather than "".

    When supplied, `errors` receives the diagnostic from this call;
    callers can explain a failed query without a second probe losing
    the original error. Existing best-effort readers remain silent.
    """
    try:
        r = subprocess.run(
            ["tmux"] + list(args), capture_output=True, timeout=timeout
        )
        if r.returncode == 0:
            return r.stdout.decode("utf-8", errors="replace").strip()
        detail = r.stderr.decode("utf-8", errors="replace").strip()
        if not detail:
            detail = f"tmux exited with status {r.returncode}"
    except subprocess.TimeoutExpired:
        detail = f"tmux query timed out after {timeout} seconds"
    except OSError as exc:
        detail = str(exc)
    if errors is not None:
        errors.append(detail)
    return None


def tmux_batch(*commands):
    """Run multiple tmux commands in a single subprocess call.
    Each command is a tuple of args. Commands are joined with ';' separator.

    Failure visibility: a non-zero exit is recorded in the
    silent-exception log. This matters more for batches than for
    single commands — when ANY command in a `;`-chain is invalid,
    tmux aborts the REST of the chain too, so one bad value silently
    drops every subsequent write. Logging turns such a failure into an
    `errors.log` burst the canaries surface within minutes.
    """
    if not commands:
        return
    for cmd in commands:
        _forget_written_option(tuple(cmd))
    args = ["tmux"]
    for i, cmd in enumerate(commands):
        if i > 0:
            args.append(";")
        args.extend(cmd)
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            try:
                raise RuntimeError(
                    f"tmux batch failed rc={r.returncode}: "
                    f"{(r.stderr or '').strip()[:200]!r} "
                    f"first_cmds={[tuple(c[:4]) for c in commands[:3]]}"
                )
            except RuntimeError:
                log_caught_exception("tmux_batch")
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass


def process_name(comm):
    """`zsh` from `zsh`, `-zsh`, `/bin/zsh` or `-/bin/zsh`: macOS `ps`
    reports the executable's path where Linux reports its name."""
    return os.path.basename(comm.lstrip("-")).lstrip("-")


def ps_snapshot():
    """Single ps call for scan cycle.

    Output lines: pid ppid pgid name etime, split by whitespace. `name`
    is `process_name` of the process's `comm`, so a Claude started by
    its full path reads `claude` like any other; whitespace inside a
    name becomes `_` so the columns stay in place. `etime` is read only
    by `find_process_age`, which tells Claude's startup window from
    steady-state operation.

    `ps` is asked for `comm` as its last column, where macOS does not
    cut it to a fixed byte width. The output is decoded with
    `errors="replace"`, so a name that is not valid UTF-8 cannot stop
    the detection cycle.
    """
    try:
        r = subprocess.run(
            ["ps", "-eo", "pid,ppid,pgid,etime,comm"],
            capture_output=True, timeout=5,
        )
        if r.returncode != 0:
            return ""
        out = r.stdout.decode("utf-8", errors="replace")
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return ""
    lines = []
    for line in out.splitlines():
        f = line.split(None, 4)
        if len(f) >= 4:
            # A process with an empty name is kept as `?`: its place in
            # the tree still counts.
            name = "_".join(process_name(f[4]).split()) if len(f) == 5 else ""
            lines.append(f"{f[0]} {f[1]} {f[2]} {name or '?'} {f[3]}")
    return "\n".join(lines) + "\n" if lines else ""


def _parse_etime(etime: str) -> int:
    """Parse a BSD/GNU `ps etime` field to seconds.

    Supported formats (as emitted by macOS / Linux ps):
      - "SS"              single field, seconds only
      - "MM:SS"
      - "HH:MM:SS"
      - "DD-HH:MM:SS"     days separated by '-'
    Returns -1 on any parse error so detection rules using
    claude_pid_age_lt cleanly skip the match when the runtime
    couldn't be determined.
    """
    if not etime:
        return -1
    try:
        days = 0
        if "-" in etime:
            ds, etime = etime.split("-", 1)
            days = int(ds)
        parts = [int(p) for p in etime.split(":")]
        if len(parts) == 1:
            return days * 86400 + parts[0]
        if len(parts) == 2:
            return days * 86400 + parts[0] * 60 + parts[1]
        if len(parts) == 3:
            return days * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]
    except (ValueError, TypeError):
        pass
    return -1


def find_process_age(pid, ps_lines):
    """Return seconds since the process `pid` started, or -1 if the
    pid is not in the ps snapshot or its etime column is absent /
    unparseable. Reads the `etime` column from the ps output
    produced by `ps_snapshot` (position `parts[4]`)."""
    for line in ps_lines:
        parts = line.split()
        if len(parts) >= 5 and parts[0] == str(pid):
            return _parse_etime(parts[4])
    return -1


def md5_hash(s):
    return hashlib.md5(s.encode()).hexdigest()


def shorten_home(path):
    """Replace a leading `$HOME` path component with `~` for display
    and snapshot portability.

    Prefix-only: a naive `path.replace(home, "~")` rewrites EVERY
    occurrence, so with HOME=/Users/x the path `/Users/x2/work` would
    become `~2/work` — which no longer expands back to a real
    directory (snapshot load then fails with "Directory not found")
    and mid-path occurrences render wrongly
    (`/Users/alice/code/Users/alice-backup` → `~/code~-backup`).
    Only an exact match or a `home + os.sep` prefix is shortened."""
    if not path:
        return path
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


# ─── Silent-exception observability ───
# `inject_status` and `dashboard._refresh_loop` both wrap their main
# body in `except Exception: pass` because crashing the tmux status
# refresh or the dashboard render loop is worse than skipping a tick.
# Silent swallowing would keep such a failure invisible.
# `log_caught_exception` records each silent catch so a
# regression of this class is debuggable without having to enable
# `CCM_DEBUG_TRACE` in advance. The log is size-capped so a runaway
# loop cannot exhaust disk.

CCM_ERRORS_LOG = os.path.join(CCM_TMP_DIR, "errors.log")
CCM_ERRORS_LOG_PREV = CCM_ERRORS_LOG + ".1"
ERRORS_LOG_MAX_BYTES = int(
    os.environ.get("CCM_ERRORS_LOG_MAX_BYTES", str(1 * 1024 * 1024))
)


def log_caught_exception(scope: str) -> None:
    """Append one JSON line describing a silently-caught exception.

    Must be called from inside an `except` block — reads
    `sys.exc_info()`. `scope` identifies the call site so the log
    distinguishes "every project breaks" from "one project breaks"
    (e.g. `"inject_status"`, `"build_project_list[my-project]"`).

    Rotation: when the active log reaches `ERRORS_LOG_MAX_BYTES`
    it is renamed to `<log>.1` and a fresh log starts. Total disk
    use is bounded at 2 × cap (~2 MB by default). The previous
    epoch is preserved so a regression that fills the log with
    fast-firing repeats does not erase the original cause.
    Tunable via `CCM_ERRORS_LOG_MAX_BYTES`.

    Best-effort: a failure to write the log is itself swallowed,
    because turning a survivable detection error into a fatal one
    would defeat the purpose of the silent-catch barriers.
    """
    try:
        exc_type, exc, tb = sys.exc_info()
        if exc_type is None:
            return
        os.makedirs(os.path.dirname(CCM_ERRORS_LOG), exist_ok=True)
        try:
            size = os.path.getsize(CCM_ERRORS_LOG)
        except OSError:
            size = 0
        if size >= ERRORS_LOG_MAX_BYTES:
            try:
                os.replace(CCM_ERRORS_LOG, CCM_ERRORS_LOG_PREV)
            except OSError:
                pass
        record = {
            "ts": int(time.time()),
            "scope": scope,
            "type": exc_type.__name__,
            "msg": str(exc),
            "traceback": "".join(traceback.format_tb(tb)),
        }
        with open(CCM_ERRORS_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except Exception:
        pass


# ─── Session detection ───

def secure_tmp_root(path=None):
    """Create or check the per-user temp root, as `ccm_secure_tmp_root`
    in lib/ccm_tmp_root.sh does for the shell side. Where TMPDIR is
    unset it sits in the shared /tmp, so it must be a real directory
    owned by this user that nobody else could ever write into. A root of
    ours others could write is moved aside unopened and made afresh; a
    root others can only read is closed. False means: write nothing
    there."""
    import stat
    path = (path or CCM_TMP_DIR).rstrip('/')
    # `link/` and `link/.` resolve through the link; test the name itself.
    if os.path.basename(path) in ('', '.', '..'):
        return False

    def ours(info):
        return (not stat.S_ISLNK(info.st_mode) and stat.S_ISDIR(info.st_mode)
                and info.st_uid == os.getuid())

    old = os.umask(0o077)
    try:
        if not os.path.lexists(path):
            os.makedirs(path, exist_ok=True)
        info = os.lstat(path)
        if not ours(info):
            return False
        if info.st_mode & 0o022:
            try:
                os.rename(path, f'{path}.untrusted-{os.getpid()}')
            except OSError:
                pass
            try:
                os.mkdir(path, 0o700)
            except FileExistsError:
                pass
            info = os.lstat(path)
            if not ours(info) or info.st_mode & 0o022:
                return False
        if info.st_mode & 0o077:
            os.chmod(path, 0o700)
        return True
    except OSError:
        return False
    finally:
        os.umask(old)


# A Claude session id names files under the hook directory (signals,
# event logs, markers) and is looked up in transcript paths. It comes from
# outside ccm (the hook payload, the session registry), so it is used
# only when it is a plain token: one with a `/` or `..` would name a
# file elsewhere. Claude's are UUIDs. hooks/lib.sh applies the same rule.
_SAFE_SESSION_ID = re.compile(r"[A-Za-z0-9_-]+")


def is_safe_session_id(session_id):
    # A malformed registry can hold a number, list or object here; that is
    # no session id either, and must not raise.
    return isinstance(session_id, str) and _SAFE_SESSION_ID.fullmatch(session_id) is not None


def get_session():
    """The tmux session this command acts in.

    In a pane, that pane's own session, asked by its id: a popup's
    record names whatever session last opened one, which is not this
    pane's, and may be gone. Without a pane (inside a popup, where tmux
    cannot say which session the popup belongs to), the record left by
    the key that opened it, if it is recent and the session still
    exists. Otherwise the current client's session."""
    pane = os.environ.get("TMUX_PANE", "")
    if pane:
        session = tmux_cmd("display-message", "-p", "-t", pane, "#{session_name}")
        if session:
            return session
    popup_file = os.path.join(CCM_TMP_DIR, "popup-session")
    try:
        # A pane that cannot be resolved (gone, or tmux failing) is still
        # not in a popup: another session's record is no answer for it.
        if not pane and os.path.exists(popup_file):
            age = time.time() - os.path.getmtime(popup_file)
            if age < 60:
                with open(popup_file, encoding="utf-8") as f:
                    recorded = f.read().strip()
                if recorded and tmux_query("has-session", "-t", f"={recorded}") is not None:
                    return recorded
    except OSError:
        pass
    session = tmux_cmd("display-message", "-p", "#{session_name}")
    if session:
        return session
    out = tmux_cmd("list-clients", "-F", "#{session_name}")
    return out.split("\n")[0] if out else ""


def require_session():
    """Resolve a CLI session and verify tmux is reachable, even for popups."""
    session = get_session()
    errors = []
    # A saved popup-session is only a name, not evidence of a live
    # connection. Check before a failed lookup becomes "not found".
    args = (("list-windows", "-t", session, "-F", "#{window_index}")
            if session else ("list-sessions", "-F", "#{session_name}"))
    reply = tmux_query(*args, errors=errors)
    if reply is None:
        detail = errors[0] if errors else "tmux query failed"
        no_server = ("no server running" in detail or
                     ("error connecting to" in detail and
                      ("No such file or directory" in detail or
                       "Connection refused" in detail)))
        if not session and not os.environ.get("TMUX") and no_server:
            ccm_die("Not inside a tmux session — start one with "
                    "`tmux new-session` first")
        ccm_die(f"Cannot query tmux server: {detail}. "
                "If running inside a sandbox, run this command outside "
                "the sandbox. Otherwise check the tmux server and socket.")
    if not session:
        ccm_die("No current tmux session could be determined — "
                "attach to a session with `tmux attach-session` first")
    return session


def _canonical_directory(path):
    """Existing physical directory, or None when it cannot be established."""
    if not path:
        return None
    try:
        path = os.path.expanduser(path)
        if not os.path.isabs(path):
            return None
        resolved = str(Path(path).resolve(strict=True))
        return _stored_spelling(resolved) if os.path.isdir(resolved) else None
    except (OSError, ValueError, RuntimeError):
        return None


_caller_process_cache = ContextVar("caller_process_cache", default=None)


@contextlib.contextmanager
def caller_process_scope():
    """Share one process snapshot within a command, never between commands.

    Pane metadata is still queried afresh, including sidekick revalidation.
    """
    token = _caller_process_cache.set({})
    try:
        yield
    finally:
        _caller_process_cache.reset(token)


def _caller_has_ancestor(pane_pid):
    if not pane_pid.isdecimal() or int(pane_pid) <= 1:
        return False
    cache = _caller_process_cache.get()
    if cache is None:
        cache = {}
    if 'parents' not in cache:
        parents = {}
        try:
            snapshot = ps_snapshot()
        except OSError:
            snapshot = ''
        for line in snapshot.splitlines():
            parts = line.split()
            if len(parts) >= 2 and all(p.isdecimal() for p in parts[:2]):
                parents[int(parts[0])] = int(parts[1])
        cache['parents'] = parents
    parents = cache['parents']
    pid = parents.get(os.getpid(), 0)
    seen = set()
    while pid > 1 and pid not in seen:
        if pid == int(pane_pid):
            return True
        seen.add(pid)
        pid = parents.get(pid, 0)
    return False


def caller_context(*, resolve_project=True):
    """Return (registered project or 'unknown', verified pane or '').

    A pane ancestor verifies the hint regardless of cwd. Otherwise the hint
    must agree with cwd. A unique cwd fallback
    identifies a project only, never the physical pane running a command.
    Linked windows count once; distinct windows remain ambiguous even
    when their project names or directories are identical.
    """
    try:
        cwd = _canonical_directory(os.getcwd())
    except OSError:
        cwd = None

    def contains(directory):
        if cwd is None:
            return False
        try:
            return os.path.commonpath((cwd, directory)) == directory
        except ValueError:
            return False

    pane = os.environ.get("TMUX_PANE", "").strip()
    if re.fullmatch(r"%[0-9]+", pane):
        raw = tmux_query("display-message", "-p", "-t", pane,
                         "#{pane_id}\t#{@ccm_project}\t#{@ccm_dir}\t#{pane_pid}")
        parts = raw.split("\t") if raw else []
        if len(parts) == 4 and parts[0] == pane and parts[1]:
            if _caller_has_ancestor(parts[3]):
                return parts[1], pane
            directory = _canonical_directory(parts[2])
            if directory and contains(directory):
                return parts[1], pane
    if not resolve_project or cwd is None:
        return "unknown", ""

    match = unique_registered_window(cwd)
    return (match[1] if match else "unknown"), ""


def unique_registered_window(cwd):
    """Resolve an explicit cwd to exactly one (window ID, name, directory).

    Do not use display-list deduplication or ambient pane/process context.
    """
    cwd = _canonical_directory(cwd)
    if cwd is None:
        return None
    raw = tmux_query("list-windows", "-a", "-F",
                     "#{window_id}\t#{@ccm_project}\t#{@ccm_dir}")
    if raw is None:
        return None
    windows = {}
    for line in raw.splitlines():
        parts = line.split("\t")
        if len(parts) > 3 or not re.fullmatch(r"@[0-9]+", parts[0]):
            return None
        # tmux_query strips trailing whitespace: an unregistered last
        # window can therefore arrive as just its ID. Preserve empties.
        parts += [""] * (3 - len(parts))
        win, name, directory = parts
        if not name:
            continue
        directory = _canonical_directory(directory)
        if not win or directory is None:
            return None
        entry = (name, directory)
        if win in windows and windows[win] != entry:
            return None
        windows[win] = entry
    matches = [(win, name, directory) for win, (name, directory) in windows.items()
               if os.path.commonpath((cwd, directory)) == directory]
    return matches[0] if len(matches) == 1 else None


def touch_popup_session():
    path = os.path.join(CCM_TMP_DIR, "popup-session")
    try:
        os.utime(path, None)
    except OSError:
        pass


# ─── Project data ───

class Project:
    __slots__ = (
        "win_target", "win_idx", "name", "dir", "state",
        "branch", "ports", "completed_at", "bg_active", "pane_count",
        "ignored_panes", "permission_mode", "sort_key",
        "cached_session_id", "external_agents", "attention_agents",
        "busy_agents", "window_id", "completed_raw", "sidekicks",
        "permit_where", "detect_failed",
    )

    def __init__(self, win_target, win_idx, name, directory, state,
                 branch="", ports="", completed_at=0, bg_active=False,
                 pane_count=1, permission_mode="", ignored_panes=0,
                 cached_session_id=None, external_agents=(),
                 attention_agents=(), busy_agents=(), window_id="",
                 completed_raw=None, sidekicks=(), permit_where="",
                 detect_failed=False):
        self.win_target = win_target
        self.win_idx = win_idx
        self.name = name
        self.dir = directory
        self.state = state
        self.branch = branch
        self.ports = ports
        self.completed_at = completed_at
        self.bg_active = bg_active
        # Number of tmux panes in this window. Surfaces a `[N]`
        # marker (brackets dim, digit cyan) on multi-pane windows
        # so users notice split-pane windows (Agent Teams, casual
        # splits, orphan panes). Always >= 1; populated by
        # build_project_list from panes_cache.
        self.pane_count = pane_count
        # Number of panes in this window hidden via CCM_IGNORE /
        # `ccm ignore`. > 0 → a `⊘` marker on the row (a sidekick
        # session is running but untracked). 0 on the fast path.
        self.ignored_panes = ignored_panes
        # Raw `permission_mode` payload value from the newest
        # mode-bearing hook event ("" when unknown). Display-only —
        # rendered as a badge by `ccm status` / the dashboard via
        # `permission_mode_label`; never consulted by detection.
        self.permission_mode = permission_mode
        # `@ccm_session_id` value bulk-fetched by build_project_list's
        # single `list-windows` query. Carried on the Project so
        # display-layer signal readers (signal_age_suffix et al.) can
        # key hook files without a per-project tmux subprocess (N+1
        # avoidance). Semantics mirror `_parse_window_line`:
        # non-empty → use, "" → authoritative "no session", None →
        # not fetched (constructed outside build_project_list).
        self.cached_session_id = cached_session_id
        # Tuple of foreground command names (one per pane) matching
        # EXTERNAL_AGENT_COMMANDS — external agent CLI sessions
        # running in this window's panes. Display-only presence
        # signal (dim `▸<name>` badge / `(name)` note on SHELL
        # rows); detection never reads it. Populated from the bulk
        # panes_cache (zero extra subprocesses); () on the fast
        # path, mirroring pane_count=1 / ignored_panes=0 there.
        self.external_agents = external_agents
        # Agent names (subset of external_agents) whose pane currently
        # holds a `waiting` attention marker — the sidekick is blocked
        # on a decision. Drives the ▸ badge's attention colour and
        # nothing else: NOT part of the 4-state model, never consulted
        # by detection, () on the fast path.
        self.attention_agents = attention_agents
        # Agent names whose pane is working on a turn — only Codex,
        # whose screen and hooks say so. Display-only like
        # attention_agents; an agent in both shows as attention.
        self.busy_agents = busy_agents
        # tmux `#{window_id}` ("@N"): one id for a window linked into
        # several sessions, unlike win_target.
        self.window_id = window_id
        # `@ccm_completed_at` as stored (epoch seconds), None when unset.
        # `completed_at` above mixes in window activity for sorting.
        self.completed_raw = completed_raw
        # SidekickObservation per sidekick pane; () on the fast path.
        self.sidekicks = sidekicks
        # Name of the external approval tool where this PERMIT can be
        # answered, when nothing in the terminal can (`@ccm_permit_where`);
        # "" otherwise. Display only.
        self.permit_where = permit_where
        # True when this pass's detection raised and `state` is the
        # previous pass's, kept for display. Whatever types into the
        # window detects it again first (`build_project_list(strict=True)`).
        self.detect_failed = detect_failed
        self.sort_key = (STATE_PRIORITY.get(state, 4), -(completed_at or 0))

    @property
    def window_ref(self):
        """The window as a tmux target and as a key: its id, which stays
        with the window when it is renumbered, or its `session:index`
        when the id is unknown (a Project built outside
        `build_project_list`)."""
        return self.window_id or self.win_target


# macOS only. Gives a directory's path as the file system spells it.
_F_GETPATH = getattr(fcntl, "F_GETPATH", None)


def canonical_dir(path):
    """Canonical form of a project directory for equality checks
    (expanduser + realpath, falling back to the raw path on error).
    On macOS an existing directory also takes the letter case stored
    on disk, since the default volume ignores case and realpath keeps
    the case it was given.

    Single source for the identity `build_project_list`'s same-dir
    dedup (`seen_dirs`) uses; the same-dir fallback lookups in
    `ccm_runtime.update_window_names` and `ccm_send.cmd_send` must
    canonicalize identically or they would never match the dedup
    key."""
    expanded = os.path.expanduser(path)
    try:
        real = os.path.realpath(expanded)
    except OSError:
        return expanded
    return _stored_spelling(real)


def _stored_spelling(real):
    """`real` (an absolute, resolved path) as the file system spells it
    when it names a directory and the platform can say; else `real`."""
    if _F_GETPATH is None:
        return real
    try:
        fd = os.open(real, os.O_RDONLY | os.O_DIRECTORY | os.O_NONBLOCK
                     | getattr(os, "O_EVTONLY", 0))
    except OSError:
        return real
    try:
        stored = fcntl.fcntl(fd, _F_GETPATH, bytes(1024)).split(b"\0", 1)[0]
        return os.fsdecode(stored) or real
    except OSError:
        return real
    finally:
        os.close(fd)


def read_cache_file(cache_dir, directory):
    return _read_cache_key(cache_dir, md5_hash(canonical_dir(directory)))


def _read_cache_key(cache_dir, key):
    """The cached value stored under `key` (`read_cache_file`'s hash of
    a canonical directory), or "" when there is none or it is stale."""
    path = os.path.join(cache_dir, key)
    try:
        if os.path.exists(path):
            age = time.time() - os.path.getmtime(path)
            # A refresh starts once per CACHE_TTL and takes a moment:
            # the value it replaces stays readable meanwhile.
            if age < CACHE_TTL * 4:
                with open(path, encoding="utf-8") as f:
                    return f.read().strip()
    except OSError:
        pass
    return ""


# ─── build_project_list (decomposed pipeline) ───
# The list-windows tmux output is parsed once and walked record-by-
# record. Each phase is a small named helper so the orchestrator
# (`build_project_list`) reads as a sequence of intent-named steps
# rather than a 130-line scroll. The helpers are private and only
# called from `build_project_list` itself.

# Tab-separated list-windows format. Update both this string and
# `_WINDOW_FIELDS` together — the helper that parses the output
# indexes by position into both.
_WINDOW_FORMAT = (
    "#{session_name}:#{window_index}\t#{@ccm_project}\t#{@ccm_dir}\t"
    "#{@ccm_prev_state}\t#{@ccm_completed_at}\t#{window_activity}\t"
    "#{@ccm_bg_active}\t#{@ccm_session_id}\t#{@ccm-sidekick-attention}\t"
    "#{@ccm_work_clock}\t#{@ccm_work_clock_ts}\t#{@ccm_unresolved_idle}\t"
    "#{status-interval}\t#{@ccm_restore_pending}\t#{window_id}\t"
    "#{@ccm_permit_where}\t#{@ccm-approval-dir}\t#{@ccm_sidekick_badge}"
)
_WINDOW_FIELDS_MIN = 6  # win_target, project, dir, prev_state, completed_at, win_activity


def _force_mock_state() -> bool:
    """Honour the screenshots/demo override that pins state to
    `@ccm_prev_state` without invoking the detection pipeline."""
    return (os.environ.get("CCM_MOCK_STATE") == "1"
            or tmux_cmd("show-option", "-gqv", "@ccm-mock-state") == "1")


def _build_panes_cache():
    """One bulk `list-panes -a` query returning pane tuples
    `(window_id, pid, pane_id, current_command, pane_active, pane_height,
    ignore, optional_restore_role)` for every pane on the server, once
    each (a window linked into several sessions is listed under each of
    them). Keyed by window id, not `session:index`, so a window
    renumbered between this listing and the window listing still gets
    its own panes. Used by detection and pane-count phases. `ignore` is the `@ccm_ignore` pane option
    ("1" when the pane hosts a CCM_IGNORE'd session, "" otherwise) —
    carried here so every detection consumer can drop the pane without
    an extra tmux call. Empty tuple in fast mode (caller skips ps
    too)."""
    panes_raw = tmux_cmd(
        "list-panes", "-a", "-F",
        "#{window_id}\t#{pane_pid}\t#{pane_id}\t"
        "#{pane_current_command}\t#{pane_active}\t#{pane_height}\t"
        "#{@ccm_ignore}\t#{@ccm_restore_role}\t#{@ccm_dock}"
    )
    cache = []
    seen = set()
    for line in panes_raw.split("\n"):
        parts = line.split("\t")
        if is_dock_field(parts, 8):
            continue  # ccm's own docked dashboard is not a project pane
        if len(parts) >= 6 and parts[2] not in seen:
            seen.add(parts[2])
            # Pad the ignore field so older tmux output (6 fields)
            # stays valid — treated as "not ignored".
            while len(parts) < 7:
                parts.append("")
            cache.append(tuple(parts[:8]))
    return cache


def is_dock_field(parts, index) -> bool:
    """True when field `index` of a tab-split pane row is the `@ccm_dock`
    mark. Every pane listing that feeds detection, auto-exit or focus
    drops these rows: the docked dashboard is ccm's own pane, and a
    python process in it would otherwise read as live work or a shell."""
    return len(parts) > index and parts[index] == "1"


def _pane_is_ignored(pc) -> bool:
    """True when a panes_cache entry carries the `@ccm_ignore` marker.
    Single source of truth for the ignore test so every consumer reads
    the same field position (index 6)."""
    return len(pc) >= 7 and bool(pc[6]) and pc[6] != "0"


def bg_flag_set(value) -> bool:
    """Whether a stored `@ccm_bg_active` value marks the window `(bg)`:
    any value but empty or "0". ccm itself sets "1" or unsets it."""
    return bool(value) and value != "0"


def _parse_window_line(line):
    """Parse one row of the list-windows output. Returns a dict of
    field strings, or None if the line is malformed / missing the
    `@ccm_project` tag (bare windows that ccm does not own)."""
    parts = line.split("\t")
    if len(parts) < _WINDOW_FIELDS_MIN:
        return None
    project = parts[1]
    if len(parts) >= 14 and parts[13] == "1":
        return None
    if not project:
        return None
    # @ccm_bg_active and @ccm_session_id are recent additions; older
    # tmux windows may not have them. Treat absent as "no
    # background activity" / "no session known".
    bg_active_str = parts[6] if len(parts) >= 7 else ""
    # `cached_session_id` semantics:
    #   - empty string ""  → fetched, but no session_id cached
    #     (slow path resolves via pid chain; build_detection_context
    #     skips its own show-option since the bulk value is authoritative)
    #   - None             → format string was missing the field
    #     (legacy tmux window, fallback to per-call show-option)
    cached_session_id = parts[7] if len(parts) >= 8 else None
    # Global @ccm-sidekick-attention toggle, piggybacked on the bulk
    # query (global user options resolve in window-format context, so
    # every row carries the same value — one subprocess saved over a
    # dedicated show-option).
    attention_toggle = parts[8] if len(parts) >= 9 else ""
    # The window's persisted work clock, same arrangement as
    # cached_session_id: the bulk query already paid for it, so
    # detection compares the pane's clock against it without a
    # per-window show-option. "" → fetched, nothing stored.
    work_clock = parts[9] if len(parts) >= 10 else ""
    work_clock_ts = parts[10] if len(parts) >= 11 else ""
    return {
        "win_target": parts[0],
        "project": project,
        "proj_dir": parts[2],
        "prev_state": parts[3],
        "completed_at_str": parts[4],
        "win_activity_str": parts[5],
        "bg_active_str": bg_active_str,
        "cached_session_id": cached_session_id,
        "attention_toggle": attention_toggle,
        "work_clock": work_clock,
        "work_clock_ts": work_clock_ts,
        "unresolved_idle": parts[11] if len(parts) >= 12 else "",
        "status_interval": parts[12] if len(parts) >= 13 else "",
        "window_id": parts[14] if len(parts) >= 15 else "",
        # The window's `@ccm_permit_where` and the global
        # `@ccm-approval-dir` (a global user option resolves in every
        # window's format, as the attention toggle above does). A row
        # without them reads as unset: not worth a subprocess each.
        "permit_where": parts[15] if len(parts) >= 16 else "",
        "approval_dir": parts[16].strip() if len(parts) >= 17 else "",
        # What the last full detection saw of the window's sidekicks,
        # for the fast path (`decode_sidekick_badge`).
        "sidekick_badge": parts[17] if len(parts) >= 18 else "",
    }


#: The fast path's copy of a window's sidekicks, written by the full
#: detection of a display that refreshes (`record_sidekicks`):
#: `1|<time>|<names>|<waiting>|<working>`, each list comma-joined
#: (not `;`: tmux takes a trailing one for its command separator):
#: the names in pane order, the waiting and working ones sorted, once
#: each. Saved before the attention toggle applies, so the
#: toggle is read live. Written when it changes, and again once it is
#: SIDEKICK_BADGE_REFRESH_SEC old so a long wait stays fresh; the fast
#: path ignores a copy past `sidekick_badge_max_age`, as left by a
#: writer that stopped.
SIDEKICK_BADGE_OPTION = "@ccm_sidekick_badge"
SIDEKICK_BADGE_REFRESH_SEC = 10
SIDEKICK_BADGE_MIN_AGE_LIMIT = 30


def sidekick_badge_max_age(status_interval):
    """How old a copy may be and still show: three status refreshes,
    at least SIDEKICK_BADGE_MIN_AGE_LIMIT seconds."""
    return max(SIDEKICK_BADGE_MIN_AGE_LIMIT, 3 * _safe_int(status_interval))


def encode_sidekick_badge(names, waiting, working, now):
    """The stored form of a window's sidekicks, or "" for none."""
    if not (names or waiting or working):
        return ""
    return "|".join(("1", str(int(now)), ",".join(names),
                     ",".join(waiting), ",".join(working)))


def _split_sidekick_badge(value):
    """(time, [names, waiting, working]) of a stored copy, or None when
    it is absent or not in this form: five fields, version 1, the time
    plain ASCII digits."""
    parts = (value or "").split("|")
    if len(parts) != 5 or parts[0] != "1":
        return None
    stamp = parts[1]
    if not (stamp.isascii() and stamp.isdigit() and len(stamp) <= 12):
        return None
    return int(stamp), [tuple(x for x in part.split(",") if x)
                        for part in parts[2:]]


def decode_sidekick_badge(value, now, max_age):
    """(names, waiting, working) from a stored copy, or None when it is
    absent, malformed, from another format, holds a name ccm does not
    know, or is older than `max_age`. A copy up to
    SIDEKICK_BADGE_REFRESH_SEC ahead of `now` still shows, for a wall
    clock that was set back a little."""
    split = _split_sidekick_badge(value)
    if split is None:
        return None
    stamp, lists = split
    age = now - stamp
    if age < -SIDEKICK_BADGE_REFRESH_SEC or age > max_age:
        return None
    if any(name not in RECORDED_AGENT_NAMES for names in lists for name in names):
        return None
    return tuple(lists)


def _sidekick_badge_write(row, value, now):
    """The tmux command that brings the window's stored copy up to
    `value`, or None when it already holds it and is fresh enough."""
    stored = row.get("sidekick_badge", "")
    target = row["window_id"]
    if not value:
        return (("set-option", "-wt", target, "-u", SIDEKICK_BADGE_OPTION)
                if stored else None)
    old = _split_sidekick_badge(stored)
    if (old is not None and old[1] == _split_sidekick_badge(value)[1]
            and 0 <= now - old[0] < SIDEKICK_BADGE_REFRESH_SEC):
        return None
    return ("set-option", "-wt", target, SIDEKICK_BADGE_OPTION, value)


def _safe_int(value, default=0):
    """Parse a tmux option value as int, falling back to `default` on
    empty / unset / malformed values."""
    if not value or value == "0":
        return default if not value else 0
    try:
        return int(value)
    except ValueError:
        return default


class DetectionFailed(Exception):
    """A window's state could not be detected (`build_project_list`
    with `strict`)."""


def external_permit_stands(permit_where, stored_state):
    """Whether a PERMIT that only an external approval tool reports
    (`@ccm_permit_where`) still stands over `stored_state`, the
    window's `@ccm_prev_state`: for the paths that read the stored
    state without a full detection pass."""
    return bool(permit_where and stored_state
                and stored_state not in ("SHELL", "DOWN", "IGNORED"))


def _resolve_window_state(row, fast, panes_cache, ps_lines, own_pgid):
    """Run the per-window detection. On failure, carry forward
    `@ccm_prev_state` so a single buggy project does not freeze
    every other project's state."""
    try:
        # Without an id the window's panes cannot be told apart and
        # nothing can be written to it safely: a failed detection on
        # either path.
        if not row["window_id"]:
            raise ValueError("window id unknown")
        if fast:
            # A PERMIT only an external approval tool reports has no
            # hook signal for the fast rules to see; while the last
            # full pass found one, it stands until the next full pass
            # says otherwise, even over a main-conversation hook's
            # newer BUSY.
            if external_permit_stands(row["permit_where"], row["prev_state"]):
                return "PERMIT"
            return ccm_rules.evaluate_fast(
                row["prev_state"], row["proj_dir"],
                session_id=row["cached_session_id"],
            )
        # By window id: the panes are keyed by it, and the state options
        # land on this window even if it was renumbered meanwhile.
        where = []
        state = ccm_detection.detect_window_state(
            row["window_id"], row["proj_dir"], row["prev_state"],
            panes_cache, ps_lines, own_pgid,
            prev_bg_active=bg_flag_set(row["bg_active_str"]),
            cached_session_id=row["cached_session_id"],
            cached_work_clock=(row["work_clock"], row["work_clock_ts"]),
            cached_unresolved_idle=row["unresolved_idle"],
            cached_status_interval=row["status_interval"],
            approval_dir=row["approval_dir"],
            prev_permit_where=row["permit_where"],
            where_out=where,
        )
        if where:
            row["permit_where"] = where[0]
        return state
    except Exception:
        log_caught_exception(f"build_project_list[{row['project']}]")
        row["detect_failed"] = True
        return row["prev_state"] or "IDLE"


def _count_panes(panes_cache, window_id):
    """Count tmux panes belonging to `window_id` in the bulk panes
    cache. Always returns >= 1 (no panes is impossible for a real
    window — defensive default). Counts ALL panes including ignored
    ones (physical truth); the live-ignored subset is counted
    separately by `_resolve_ignored_panes`."""
    return sum(1 for pc in panes_cache if pc[0] == window_id) or 1


def _resolve_ignored_panes(panes_cache, window_id, ps_lines):
    """Number of LIVE ignored panes (`@ccm_ignore` set AND currently
    hosting claude or a known external-agent CLI) for the window's `⊘`
    marker — and self-heal stale markers.

    `@ccm_ignore` lives on the tmux PANE, but the sidekick it hides is
    a SESSION. When that agent exits, the pane keeps the option (the
    ignored session's own SessionEnd hook early-exits, so nothing
    clears it, and the pane survives as a shell). Left as-is, the `⊘`
    would linger after the sidekick is gone, and a NEW agent later
    launched in that same pane would be silently ignored. So a pane
    marked ignored but no longer hosting claude or a known external
    agent is stale: its `@ccm_ignore` is unset here and it is not
    counted. The liveness question is the same one the attention
    reader answers (`external_agent_name`); a genuinely live env-based
    sidekick (`CCM_IGNORE=1`) re-stamps the marker on its next hook
    fire, so a rare spurious clear self-corrects."""
    count = 0
    for pc in panes_cache:
        if pc[0] != window_id or not _pane_is_ignored(pc):
            continue
        if (ccm_detection.find_claude_pid(pc[1], ps_lines)
                or external_agent_name(pc[3])):
            count += 1
        else:
            tmux_cmd("set-option", "-p", "-t", pc[2], "-u", "@ccm_ignore")
    return count


def _read_attention_markers(panes_cache, ps_lines, strict=False):
    """Read every sidekick attention marker once per build and GC the
    dead ones. Returns {pane_id: marker_dict} for markers that are
    live `waiting` — the only state any display surface acts on.

    ccm is the single reader of the attention directory, so it is
    also the garbage collector (the writers are per-CLI hook scripts
    ccm does not control). A marker is unlinked when:
      - state == "resolved" and older than ATTENTION_RESOLVED_GC_SEC
        (kept that long so a slower consumer can still see the
        resolution — the contract is overwrite-then-reap, never
        silent deletion by the writer);
      - its pane no longer exists, or no longer runs an external
        agent (the sidekick exited; same self-heal shape as
        `_resolve_ignored_panes`);
      - `expires` (RFC3339, set by adapters for CLIs without a
        resolution event) has passed, or the hard
        ATTENTION_WAITING_TTL_SEC has — the safety net for an agent
        that died mid-wait without firing anything.
    Unparseable files are treated as dead. All failures are silent:
    attention is a display garnish and must never break a build —
    unless `strict`, for a caller that must not take a directory or a
    marker it could not read for one with no wait in it (a missing
    directory still means no markers)."""
    try:
        entries = os.listdir(CCM_ATTENTION_DIR)
    except FileNotFoundError:
        return {}
    except OSError:
        if strict:
            raise
        return {}
    import json as _json
    from datetime import datetime, timezone
    now = time.time()
    by_pane = {pc[2]: pc for pc in panes_cache}

    def _pane_hosts_agent(pane_id):
        """Does this pane still host the sidekick its marker came from?

        A pane running a known external agent CLI answers from
        `pane_current_command` alone. A Claude sidekick does NOT:
        the versioned-install symlink makes tmux report the launcher
        name (e.g. `2.1.221`), never `claude`, so comparing the
        command to CLAUDE_PROCESS_NAME is false in every real
        environment — `ccm_runtime.auto_exit_idle` documents the same
        quirk and resolves it the same way. A name compare would reap
        every Claude-sidekick marker.

        The process walk runs only for panes that actually have a
        marker (usually none), so it costs nothing on the common
        build.

        None when it cannot be told: an empty pane listing (a failed
        `list-panes` comes back empty, and a marker means some pane
        existed) or an empty process list for a pane that is not an
        external agent. An unknown pane is neither reaped nor shown."""
        if not panes_cache:
            return None
        pc = by_pane.get(pane_id)
        if pc is None:
            return False
        if external_agent_name(pc[3]):
            return True
        if not ps_lines or ps_lines == [""]:
            return None
        return bool(ccm_detection.find_claude_pid(pc[1], ps_lines))

    def _epoch(iso):
        try:
            return datetime.fromisoformat(
                iso.replace("Z", "+00:00")).timestamp()
        except (ValueError, AttributeError, TypeError):
            return None

    live = {}
    for entry in entries:
        if not entry.endswith(".json"):
            # Writers stage through `<marker>.json.tmp` before an
            # atomic rename; one killed mid-write leaves that behind,
            # and the `.json` filter would let it accumulate forever.
            # Reaped on age alone — a live stage file is milliseconds
            # old, so anything past the resolved-GC window is debris.
            if entry.endswith(".json.tmp"):
                tmp_path = os.path.join(CCM_ATTENTION_DIR, entry)
                try:
                    if (now - os.path.getmtime(tmp_path)
                            > ATTENTION_RESOLVED_GC_SEC):
                        os.unlink(tmp_path)
                except OSError:
                    pass
            continue
        path = os.path.join(CCM_ATTENTION_DIR, entry)
        pane_id = entry[:-5]
        marker = None
        try:
            with open(path, encoding="utf-8") as f:
                marker = _json.load(f)
        except FileNotFoundError:
            continue  # reaped or resolved since the listing
        except OSError:
            if strict:
                raise
        except ValueError:
            pass
        reap = False
        if not isinstance(marker, dict):
            reap = True
        elif marker.get("state") == "resolved":
            # A timestamp in the future (clock skew, or a marker
            # copied between machines) would make `now - rts`
            # negative and keep the file forever. Age it from the
            # file's own mtime in that case — the writer's clock
            # cannot lie about when the local filesystem saw it.
            rts = _epoch(marker.get("resolved_ts")) or 0
            if rts > now:
                try:
                    rts = os.path.getmtime(path)
                except OSError:
                    rts = 0
            reap = (now - rts) > ATTENTION_RESOLVED_GC_SEC
        elif marker.get("state") == "waiting":
            ts = _epoch(marker.get("ts"))
            exp = _epoch(marker.get("expires"))
            hosts = _pane_hosts_agent(pane_id)
            if hosts is None:
                pass  # unknown: keep the marker, show nothing
            elif not hosts:
                reap = True
            elif exp is not None and now > exp:
                reap = True
            elif ts is None or (now - ts) > ATTENTION_WAITING_TTL_SEC:
                reap = True
            else:
                live[pane_id] = marker
        else:
            reap = True
        if reap:
            try:
                os.unlink(path)
            except OSError:
                pass
    return live


def _resolve_external_agent_panes(panes_cache, window_id):
    """Foreground command names of this window's panes that match
    EXTERNAL_AGENT_COMMANDS — one tuple entry per matching pane.

    Pure read of the bulk panes_cache (field index 3,
    `pane_current_command`): zero extra tmux subprocesses. Unlike
    `_resolve_ignored_panes` there is no live-process check and no
    self-heal — `pane_current_command` is tmux's own live value, so
    a stale entry is impossible. Display-only: the result feeds the
    `▸<name>` presence badge and the `(name)` note on SHELL rows;
    detection and the state machine never see it."""
    # Canonical short names, not the raw command: a launcher symlink
    # resolves to a platform-suffixed binary, and `▸grok-macos-aarc`
    # is neither readable nor stable across machines.
    return tuple(
        external_agent_name(pc[3]) for pc in panes_cache
        if pc[0] == window_id and external_agent_name(pc[3])
    )


#: One sidekick pane as observed at one moment: who runs there, what it
#: is doing ("PERMIT" / "BUSY" / "IDLE", or None when that cannot be
#: told), where that answer came from ("screen" / "hook" / "marker" /
#: None), and whether keys typed there would reach its composer
#: ("free"), would be taken by a dialog or view ("held"), or cannot be
#: told (None).
SidekickObservation = namedtuple(
    "SidekickObservation", "agent pane state state_source keys")


def observe_sidekicks(panes_cache, window_id, markers, hooks_cache, ps_lines,
                      strict=False):
    """The sidekick panes of one window, observed now: a
    SidekickObservation per pane running a known external agent CLI,
    per ignored Claude pane, and per pane holding a valid attention
    marker. The one answer to "what is each sidekick here doing?" —
    the badge, the focus on attach and the send guard all read it, and
    any display policy (the attention toggle, an unknown shown as
    nothing) is applied by the reader, not here.

    One observation shares what it reads: `markers` comes from
    `_read_attention_markers` over the full pane list, `hooks_cache`
    is a per-observation list that holds the Codex hook records once
    read, and each screen is captured once. A later moment needs a new
    observation with fresh arguments.

    Per pane, in order: the screen, where ccm reads that agent's screen
    (`SIDEKICK_SCREEN_READERS`); when it tells no state, Codex's hook
    record if it is still valid for the process running there now
    (`_codex_hook_state`), else a waiting marker, which says PERMIT —
    no marker is not evidence of idle. A PERMIT from any source means
    the keys are held. `strict` lets a failure to read the hook records
    or to tell the process raise instead of reading as no record, for
    a caller about to type (`ccm sidekick-send`)."""
    observed = []
    for pc in panes_cache:
        if pc[0] != window_id:
            continue
        name = external_agent_name(pc[3])
        marker = markers.get(pc[2])
        if not name and _pane_is_ignored(pc) and ps_lines \
                and ccm_detection.find_claude_pid(pc[1], ps_lines):
            name = "claude"
        if not name and marker is None:
            continue
        agent = name or marker.get("agent") or pc[3]
        state, keys = (sidekick_screen(pc[2], name)
                       if name in SIDEKICK_SCREEN_READERS else (None, None))
        source = "screen" if state else None
        if state is None and name == "codex":
            state = _codex_hook_state(pc, hooks_cache, ps_lines, strict)
            source = "hook" if state else None
        if state is None and marker is not None \
                and name not in SIDEKICK_SCREEN_READERS:
            state, source = "PERMIT", "marker"
        if state == "PERMIT":
            keys = "held"
        observed.append(SidekickObservation(agent, pc[2], state, source, keys))
    return observed


def sidekick_pane_states(observations):
    """{pane id: (agent name, "PERMIT" | "BUSY")} — the sidekicks of
    one observation that wait for a person or work on a turn, as the
    `▸` badge (`build_project_list`) and the focus on attach
    (`ccm_window.auto_focus_attention_pane`) show them. A state that
    cannot be told shows as nothing, like an idle one."""
    return {o.pane: (o.agent, o.state) for o in observations
            if o.state in ("PERMIT", "BUSY")}


def _codex_hook_state(pc, hooks_cache, ps_lines, strict=False):
    """What the Codex hooks last recorded for this pane ("PERMIT",
    "BUSY", "IDLE"), or None: no record, a record past its age, or one
    written for another Codex process than the one running there now
    (a Codex restarted in the same pane must not inherit its
    predecessor's state, idle included)."""
    if not hooks_cache:
        hooks_cache.append(_codex_hook_activity(strict))
    recorded, process = hooks_cache[0].get(pc[2], (None, None))
    if recorded is None or not process:
        return None
    try:
        import ccm_sidekick_notify
        now_running = ccm_sidekick_notify.process_identity(pc[1], ps_lines)
    except Exception:
        log_caught_exception("codex_process_identity")
        if strict:
            raise
        return None
    if now_running is None and strict:
        # Not told apart is not a different process: the record may
        # still be this process's wait.
        raise RuntimeError("cannot tell the Codex process to match its hook record")
    return recorded if now_running == process else None


def sidekick_screen(pane_id, name):
    """(state, keys) for the screen of sidekick `name` in `pane_id`,
    from one capture (`ccm_constants.sidekick_screen_reading`). Both are
    None when ccm does not read that sidekick's screen, or the capture
    fails or comes back empty."""
    if name not in SIDEKICK_SCREEN_READERS:
        return None, None
    try:
        return sidekick_screen_reading(
            name, ccm_pane_state.capture_pane_screen(pane_id))
    except Exception:
        log_caught_exception(name + "_screen")
        return None, None


def _codex_hook_activity(strict=False):
    try:
        import ccm_sidekick_notify
        server = (tmux_query if strict else tmux_cmd)(
            "display-message", "-p", TMUX_SERVER_FORMAT)
        if not server and strict:
            raise RuntimeError("cannot tell the tmux server the hook records name")
        return (ccm_sidekick_notify.pane_activity(server, strict=strict)
                if server else {})
    except Exception:
        log_caught_exception("codex_hook_activity")
        if strict:
            raise
        return {}


def build_project_list(fast=False, *, by_window=False, window_id=None,
                       windows=None, strict=False, panes=False, listing=None,
                       record_sidekicks=False):
    """Build the active project list from tmux state.

    One Project per project directory, the first window that has it
    (what `ccm status` and the dashboard show), or with `by_window`
    one per tmux window, a window linked into several sessions once.
    `window_id` builds only that window (implies `by_window`): the
    other windows are neither detected, observed nor reconciled.
    `windows` is a `list-windows` output in `_WINDOW_FORMAT` the caller
    already holds, so a selection and the records come from one listing.
    With `strict`, a window whose detection failed raises
    `DetectionFailed` instead of carrying its previous state forward:
    for a caller about to act on the state rather than show it.

    Two paths:
      - fast=True  → statusline path. Uses `@ccm_prev_state` plus a
                     hook-signal read and a transcript tail read;
                     skips ps / capture-pane and the git/port
                     refresh (the cached values are still read, mode
                     2 shows them). Forced when CCM_MOCK_STATE=1
                     or `@ccm-mock-state` tmux option is set (used by
                     screenshots so visual state is reproducible).
      - fast=False → slow path. Runs the full detection pipeline
                     (process tree + capture-pane + JSONL + event log)
                     and refreshes git/port caches.

    `panes` adds to the fast path a row's pane count and the names of
    its external agents, from one pane listing, and its permission
    mode, from the session's event log. For a first paint that the
    slow path's result replaces a moment later. A row's ignored panes
    and the observation of its sidekicks stay with the slow path. A
    mock state shows none of them, on every build alike.

    `listing`, a dict, receives the slow path's process and pane
    listings as `ps_lines` and `panes` (`_build_panes_cache`), for a
    caller that reads the same pass's panes again. The fast path and a
    server with no windows leave it as it was, so pass an empty dict
    for each build.

    `record_sidekicks` stores what the slow path saw of each row's
    sidekicks in the window (`SIDEKICK_BADGE_OPTION`), for a display
    that refreshes; the fast path shows that copy while it is fresh.
    """
    mock = _force_mock_state()
    if mock:
        fast = True
        panes = False
    badge_writes = []

    raw = (windows if windows is not None
           else tmux_cmd("list-windows", "-a", "-F", _WINDOW_FORMAT))
    if not raw:
        return []
    # After the listing, so no copy it holds was stored later.
    now = time.time()
    only = None if window_id is None else {window_id}

    ps_lines = [] if fast else ps_snapshot().strip().split("\n")
    panes_cache = [] if fast else _build_panes_cache()
    if listing is not None and not fast:
        listing.update(ps_lines=ps_lines, panes=panes_cache)
    # Windows the pane listing reached. A window missing from it (the
    # listing failed or raced a change) keeps its stored copy, which
    # then ages out, rather than losing it to an empty observation.
    listed_windows = {pc[0] for pc in panes_cache if pc[0]}
    # What a row shows of its panes. Detection reads `panes_cache`
    # only, which the fast path leaves empty.
    shown_panes = (panes_cache if not fast
                   else _build_panes_cache() if panes else [])
    import ccm_roles
    for pc in panes_cache:
        if len(pc) >= 8 and pc[7] and (only is None or pc[0] in only):
            agent = 'claude' if ccm_detection.find_claude_pid(pc[1], ps_lines) else external_agent_name(pc[3])
            ccm_roles.reconcile(pc[2], pc[7], agent)
    own_pgid = str(os.getpgrp())
    if not fast:
        # The panes detection is about to capture, in one tmux process.
        # Only a hint: a pane it leaves out is captured on its own, one
        # it adds costs nothing but its text.
        ccm_pane_state.prefetch_visible([
            pc[2] for pc in panes_cache
            if (only is None or pc[0] in only)
            and (not _pane_is_ignored(pc)
                and pc[3] not in SHELL_FOREGROUND_COMMANDS
                and ccm_detection.find_claude_pid(pc[1], ps_lines)
                or external_agent_name(pc[3]) in SIDEKICK_SCREEN_READERS)])
    codex_hooks = []  # filled on first need: [ {pane: state} ]
    # Sidekick attention markers: read once per build (a single
    # readdir), lazily on the first row. {} on the fast path. Never
    # allowed to break a build.
    attention_markers = None

    seen_dirs = set()
    projects = []

    for line in raw.split("\n"):
        row = _parse_window_line(line)
        if row is None:
            continue
        if window_id is not None and row["window_id"] != window_id:
            continue

        # The canonical directory is worked out once a row: the same-dir
        # dedup and the cache reads below share it.
        canon = None
        if by_window or window_id is not None:
            key = row["window_id"] or row["win_target"]
        else:
            key = canon = canonical_dir(row["proj_dir"])
        if key in seen_dirs:
            continue
        seen_dirs.add(key)

        completed_at = _safe_int(row["completed_at_str"])
        win_activity = _safe_int(row["win_activity_str"])
        sort_ts = max(completed_at, win_activity) if win_activity else completed_at

        state = _resolve_window_state(
            row, fast, panes_cache, ps_lines, own_pgid,
        )
        if strict and row.get("detect_failed"):
            raise DetectionFailed(row["project"])

        proj_dir = row["proj_dir"]
        branch = ports = ""
        if proj_dir:
            cache_key = md5_hash(canon if canon is not None
                                 else canonical_dir(proj_dir))
            branch = _read_cache_key(CCM_GIT_CACHE_DIR, cache_key)
            ports = _read_cache_key(CCM_PORT_CACHE_DIR, cache_key)
        pane_count = _count_panes(shown_panes, row["window_id"])
        ignored_panes = (0 if fast else _resolve_ignored_panes(
            panes_cache, row["window_id"], ps_lines))
        external_agents = _resolve_external_agent_panes(
            shown_panes, row["window_id"])
        if attention_markers is None:
            attention_markers = {}
            # The reader runs even when the display is toggled off,
            # because it is also the only garbage collector: writers
            # are per-CLI hook scripts that keep writing regardless of
            # a ccm-side switch, so skipping the read would let the
            # directory grow without bound. Only the RESULT is
            # discarded when off.
            if not fast:
                try:
                    attention_markers = _read_attention_markers(
                        panes_cache, ps_lines)
                except Exception:
                    log_caught_exception("attention_markers")
        # The sidekicks are observed whatever the attention toggle
        # says; off only keeps their state off the badge (the `▸ name`
        # presence stays). The fast path shows the slow path's stored
        # copy while it is fresh.
        observations = (observe_sidekicks(
            panes_cache, row["window_id"], attention_markers, codex_hooks,
            ps_lines) if not fast else [])
        pane_states = sidekick_pane_states(observations)
        attention_agents = tuple(sorted(
            {name for name, st in pane_states.values() if st == "PERMIT"}))
        busy_agents = tuple(sorted(
            {name for name, st in pane_states.values() if st == "BUSY"}))
        if (not fast and record_sidekicks
                and row["window_id"] in listed_windows):
            write = _sidekick_badge_write(row, encode_sidekick_badge(
                external_agents, attention_agents, busy_agents, now), now)
            if write:
                badge_writes.append(write)
        elif fast and not mock:
            copy = decode_sidekick_badge(
                row.get("sidekick_badge", ""), now,
                sidekick_badge_max_age(row.get("status_interval", "")))
            if copy is not None:
                names, attention_agents, busy_agents = copy
                if not shown_panes:
                    external_agents = names
        if row["attention_toggle"] == "off":
            attention_agents = busy_agents = ()

        # Permission-mode badge (live sessions only; the fast path
        # shows it with `panes`). On the slow path, detection may
        # already have cached the event tail. `or ""` collapses the
        # None-vs-"" session_id semantics to the authoritative "no
        # session" form — a legacy window without the bulk field must
        # not trigger a per-project tmux lookup here (display-only
        # data is not worth a subprocess; it self-heals next cycle).
        permission_mode = ""
        if (not fast or panes) and state in ("BUSY", "IDLE", "PERMIT"):
            try:
                permission_mode = ccm_signals.read_latest_permission_mode(
                    proj_dir, session_id=row["cached_session_id"] or "")
            except Exception:
                log_caught_exception(
                    f"permission_mode[{row['project']}]")

        projects.append(Project(
            win_target=row["win_target"],
            win_idx=row["win_target"].split(":")[-1],
            name=row["project"], directory=proj_dir, state=state,
            branch=branch, ports=ports, completed_at=sort_ts,
            bg_active=bg_flag_set(row["bg_active_str"]),
            pane_count=pane_count,
            permission_mode=permission_mode,
            ignored_panes=ignored_panes,
            cached_session_id=row["cached_session_id"],
            external_agents=external_agents,
            attention_agents=attention_agents,
            busy_agents=busy_agents,
            window_id=row["window_id"],
            completed_raw=completed_at or None,
            sidekicks=tuple(observations),
            permit_where=(row["permit_where"] or "") if state == "PERMIT" else "",
            detect_failed=bool(row.get("detect_failed")),
        ))

    projects.sort(key=lambda p: p.sort_key)
    if not fast:
        ccm_pane_state.clear_prefetched()
    if badge_writes:
        tmux_batch(*badge_writes)
    return projects


# ─── Setup-state predicates and config-file mutation ───
# Helpers that read or write configuration files outside ccm itself
# (`~/.claude/settings.json`, `~/.tmux.conf`). Used by the dashboard
# settings menu, the init wizard, and the rendering layer to decide
# whether to surface "hooks not installed" warnings.

def hooks_configured():
    """True for complete registrations, False for incomplete, None for
    unreadable settings. Does not validate hook ownership or paths."""
    from ccm_hook_owner import registration_complete
    return registration_complete(_read_user_settings())


#: Per-hook timeout, in seconds, above which ccm's own hook entries are
#: named by `ccm doctor`. ccm's hooks are meant to finish in a few
#: seconds and ccm writes 5; this is a warning threshold of ccm's
#: choosing, not a limit Claude Code imposes.
HOOK_TIMEOUT_WARN_ABOVE = 120


def _read_user_settings():
    """Claude Code's user settings parsed (`ccm_claude_home`), or None
    when they cannot be read."""
    import ccm_claude_home
    return read_settings(ccm_claude_home.user_settings_file())


def _hook_entries_by_owner():
    """(owned, lookalikes) as lists of the hook entries in the user's
    settings — one item per registration, so a command registered under
    two events appears twice — or None when the settings cannot be read.
    Ownership is `ccm_hook_owner.classify`'s."""
    settings = _read_user_settings()
    if settings is None:
        return None
    import ccm_hook_owner
    owned, lookalikes = ccm_hook_owner.classify(settings, os.path.join(CCM_ROOT, "hooks"))
    owned, lookalikes = set(owned), set(lookalikes)
    hooks = list(ccm_hook_owner._hooks(settings))
    return ([h for h in hooks if h["command"] in owned],
            [h for h in hooks if h["command"] in lookalikes])


def own_hook_entry_count():
    """How many hook entries in the user's settings are this ccm's, or
    None when the settings cannot be read."""
    entries = _hook_entries_by_owner()
    return None if entries is None else len(entries[0])


def hook_timeout_warning():
    """A warning when ccm's installed hook entries carry a timeout far
    above what ccm writes, or "" when they do not — or when the
    settings cannot be read or are not in the expected shape.

    The field is in seconds. Earlier versions of ccm wrote 5000 into it
    meaning milliseconds, and Claude Code read that as 5000 seconds.
    Which hooks count as ccm's is decided by `ccm_hook_owner.classify`,
    the same definition `ccm setup-hooks` edits by, so every hook named
    here is one that command will update — and update alone. An explicit
    `CCM_HOOK_CMD_TIMEOUT` is written as given, so one set in
    milliseconds has to be changed first."""
    entries = _hook_entries_by_owner()
    if entries is None:
        return ""
    worst = 0
    for hook in entries[0]:
        timeout = hook.get("timeout")
        if isinstance(timeout, (int, float)) and timeout > worst:
            worst = timeout
    if worst <= HOOK_TIMEOUT_WARN_ABOVE:
        return ""
    return (f"ccm's hooks carry a {worst:g}s timeout; the field is in seconds, "
            f"and earlier ccm versions wrote milliseconds into it. Run "
            f"`ccm setup-hooks` to update it (if CCM_HOOK_CMD_TIMEOUT is set, "
            f"give it in seconds or unset it first)")


def hook_lookalike_warning():
    """A warning naming the directories of hooks that are named like
    ccm's scripts but are outside this ccm's hooks directory, or "" when
    there are none or the settings cannot be read.

    ccm never edits those (see `ccm_hook_owner`): they may be left over
    from a ccm that was moved or removed, or belong to another tool that
    names its scripts the same way, and only the user can tell which.
    Each directory is shown as the settings spell it, with the number of
    hook entries registered there — what removing them by hand involves."""
    entries = _hook_entries_by_owner()
    if not entries or not entries[1]:
        return ""
    counts = {}
    for hook in entries[1]:
        directory = hook["command"].rsplit("/", 1)[0]
        counts[directory] = counts.get(directory, 0) + 1
    where = ", ".join(f"{d} ({n} {'entry' if n == 1 else 'entries'})"
                      for d, n in sorted(counts.items()))
    return (f"hooks named like ccm's outside its hooks directory, left untouched: "
            f"{where}. They may be another tool's; delete from "
            f"~/.claude/settings.json only those you know are left over "
            f"from a ccm that was moved or removed")


def save_tmux_conf_setting(setting):
    """Persist a tmux setting to ~/.tmux.conf (before ccm/TPM load lines).
    setting: e.g., 'set -g @ccm-auto-restore on'
    """
    conf = os.path.expanduser("~/.tmux.conf")
    parts = setting.split()
    if len(parts) < 3:
        return
    key = parts[2]  # e.g., "@ccm-auto-restore"

    try:
        lines = []
        if os.path.exists(conf):
            with open(conf, encoding="utf-8") as f:
                lines = f.readlines()

        # Remove existing lines that set this key.
        #
        # Whole-token match, not a substring: one option name can be a
        # prefix of another (`@ccm-status-line` and
        # `@ccm-status-line-hide-shell`), and a substring test deletes
        # the longer setting while saving the shorter one — silently,
        # from the user's own config file, so the setting simply stops
        # working after an unrelated change.
        key_re = re.compile(r"(?:^|\s)" + re.escape(key) + r"(?:\s|$)")
        lines = [l for l in lines if not key_re.search(l)]

        # Find earliest ccm/TPM load line
        insert_at = len(lines)
        for i, l in enumerate(lines):
            if "source-file" in l and "ccm" in l:
                insert_at = min(insert_at, i)
            if l.strip().startswith("run") and "tpm" in l.lower():
                insert_at = min(insert_at, i)

        lines.insert(insert_at, setting + "\n")

        with open(conf, "w", encoding="utf-8") as f:
            f.writelines(lines)
    except OSError:
        pass


# ─── CLI helpers ───

# Minimal ANSI palette for ccm_core's own die/warn/info output and
# for `ccm_commands` (`_C_BOLD` / `_C_RESET` for table headers).
# `ccm_render` carries its own copy for the print_* helpers; the
# duplication is intentional to keep ccm_render's import direction
# strictly downstream of ccm_core (no circular dep).
_C_RESET = "\033[0m"
_C_BOLD = "\033[1m"
_C_DIM = "\033[2m"
_C_RED = "\033[0;31m"
_C_GREEN = "\033[0;32m"
_C_YELLOW = "\033[1;33m"

# An error message longer than this many lines ends with its first line
# again (see ccm_die).
_DIE_HEADLINE_REPEAT_LINES = 3


class CCMError(Exception):
    """Raised by ccm_die when raise_on_die() context is active.

    Allows TUI callers (e.g. dashboard) to receive errors as exceptions
    instead of stderr output + sys.exit, which would corrupt curses display.
    """
    pass


_die_mode = threading.local()


@contextlib.contextmanager
def raise_on_die():
    """Context manager: make ccm_die raise CCMError instead of exit.

    Thread-local, so CLI callers on other threads are unaffected.
    """
    prev = getattr(_die_mode, "raise_errors", False)
    _die_mode.raise_errors = True
    try:
        yield
    finally:
        _die_mode.raise_errors = prev


def ccm_die(msg):
    """Print error message and exit.

    If called inside a raise_on_die() context on the same thread, raises
    CCMError(msg) instead.
    """
    if getattr(_die_mode, "raise_errors", False):
        raise CCMError(msg)
    text = f"Error: {msg}"
    # Callers often keep only the end of the output (`| tail -5`), which
    # for a long message is a hint or a pane excerpt that reads like a
    # success. Repeat the headline last so the verdict survives.
    lines = msg.split("\n")
    if len(lines) > _DIE_HEADLINE_REPEAT_LINES:
        text += f"\nError: {lines[0].strip()}"
    print(f"{_C_RED}{text}{_C_RESET}", file=sys.stderr)
    sys.exit(1)


def ccm_warn(msg):
    """Print warning message."""
    print(f"{_C_YELLOW}Warning: {msg}{_C_RESET}", file=sys.stderr)


def ccm_info(msg):
    """Print info message."""
    print(f"{_C_GREEN}{msg}{_C_RESET}", flush=True)


def validate_name(name):
    """Sanitize project name. Returns cleaned name or empty string."""
    if not name:
        return ""
    # Strip whitespace
    name = name.strip()
    # Replace whitespace with hyphens
    name = re.sub(r'\s+', '-', name)
    # Remove shell-dangerous characters
    name = re.sub(r"['\"`$\\;&|<>()]", '', name)
    # Collapse and strip hyphens
    name = re.sub(r'-+', '-', name).strip('-')
    # Reject digit-only names: `ccm send 123 ...` would otherwise be
    # parsed as window INDEX 123 instead of the project named "123",
    # silently targeting an unrelated window. Name resolution does
    # prefer an exact name match over index interpretation (so legacy
    # digit-named projects stay reachable), but banning the ambiguous
    # form at creation keeps new name/index collisions impossible.
    if name.isdigit():
        return ""
    return name


def is_window_id(value):
    """True for a tmux window id (`@N`). Anything else as the window part
    of a target is not safe to act on: an empty one (`session:`) names
    the session's current window."""
    return len(value) > 1 and value[0] == "@" and value[1:].isdigit()


def find_window(session, name, require_id=True):
    """The id of the window carrying project `name` in `session`, or
    None. An id, not an index: `f"{session}:{id}"` keeps naming that
    window if windows are renumbered while the caller works on it. A
    window whose id did not come back is not returned unless
    `require_id` is off (asking only whether the name is taken)."""
    # Name first: the reply is stripped, and a leading empty id would
    # take its tab with it.
    raw = tmux_cmd("list-windows", "-t", session, "-F",
                   "#{@ccm_project}\t#{window_id}")
    if not raw:
        return None
    for line in raw.split("\n"):
        project, _, window_id = line.partition("\t")
        if project == name and (is_window_id(window_id) or not require_id):
            return window_id
    return None


def registered_windows():
    """`{registered name: {window id, ...}}` for every ccm window on
    the server (a window linked into several sessions once, one whose
    restore has not finished included), or None when tmux could not be
    asked."""
    raw = tmux_query(
        "list-windows", "-a", "-F", "#{window_id}\t#{@ccm_project}")
    if raw is None:
        return None
    out = {}
    for line in raw.split("\n"):
        wid, _, name = line.partition("\t")
        if wid and name:
            out.setdefault(name, set()).add(wid)
    return out


def window_named(name):
    """The id of the one window registered as `name`, for a command
    that takes a project name: the current session's when several
    are, as with the other commands. `(id, None)`, or `(None, why)`.
    Counted from the registrations themselves, so a window the project
    list leaves out (a restore that has not finished) still counts."""
    registry = registered_windows()
    if registry is None:
        return None, "tmux could not be asked which windows exist"
    ids = registry.get(name, set())
    if len(ids) > 1:
        ids = ids & (session_window_ids(get_session()) or set())
        if len(ids) != 1:
            return None, (f"More than one project is named {name}; "
                          "run this from the session that has the one you mean")
    if not ids:
        return None, f"Project not found: {name}"
    return next(iter(ids)), None


def resolve_window(window_id, name):
    """The Project of window `window_id`, detected on its own, when it
    is still registered as `name` and its detection succeeded; else
    None."""
    try:
        found = build_project_list(fast=False, window_id=window_id, strict=True)
    except DetectionFailed:
        return None
    if (len(found) != 1 or found[0].name != name
            or found[0].window_id != window_id):
        return None
    return found[0]


def session_window_ids(session):
    """Ids of the windows `session` has (a linked window included), or
    None when tmux could not be asked."""
    raw = tmux_query("list-windows", "-t", session, "-F", "#{window_id}")
    if raw is None:
        return None
    return {wid for wid in raw.split("\n") if is_window_id(wid)}


def project_exists(session, name):
    """Check if project name already exists in session, whether or not
    its window's id could be read."""
    return find_window(session, name, require_id=False) is not None


def list_windows_raw(session):
    """List ccm-managed windows. Returns list of (idx, name, project,
    dir, window id); act on a window through its id, and only when
    `is_window_id` accepts it."""
    raw = tmux_cmd("list-windows", "-t", session, "-F",
                   "#{window_index}\t#{window_name}\t#{@ccm_project}\t#{@ccm_dir}"
                   "\t#{window_id}")
    if not raw:
        return []
    result = []
    for line in raw.split("\n"):
        parts = line.split("\t")
        while len(parts) < 5:
            parts.append("")
        if parts[2]:  # has @ccm_project tag
            result.append(tuple(parts[:5]))
    return result


def clipboard_copy(text):
    """Copy text to system clipboard. Returns True on success."""
    for cmd in [["pbcopy"], ["clip.exe"], ["xclip", "-selection", "clipboard"], ["xsel", "-b"]]:
        try:
            subprocess.run(cmd, input=text, text=True, timeout=5,
                           capture_output=True, check=True)
            return True
        except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            continue
    return False


def init_dirs():
    """Create runtime directories."""
    if not secure_tmp_root(CCM_TMP_DIR):
        raise SystemExit(f"ccm: refusing to use {CCM_TMP_DIR}: it must be a "
                         "directory owned by you and closed to others")
    for d in [CCM_SNAPSHOT_DIR, CCM_TMP_DIR, CCM_HOOK_DIR,
              CCM_GIT_CACHE_DIR, CCM_PORT_CACHE_DIR,
              os.path.join(os.path.expanduser("~/.local/share/ccm"), "state")]:
        os.makedirs(d, exist_ok=True)


def fzf_select(items, prompt="Select: "):
    """Run fzf for interactive selection. Returns selected item or None."""
    try:
        r = subprocess.run(["fzf", "--prompt", prompt, "--height=10"],
                           input="\n".join(items), capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else None
    except FileNotFoundError:
        ccm_die("fzf not found (install with: brew install fzf)")




# ─── Submodule imports for circular-dep-safe access ───
# Loaded at the bottom because each of these modules imports
# ccm_core for its own constants / helpers; importing them at the
# top would deadlock on circular references. Loaded as bare
# `import` (not `from … import`) so callers reach symbols via
# `ccm_<module>.X` — there is no re-export hub.

import ccm_canaries  # noqa: E402, F401
import ccm_commands  # noqa: E402, F401
import ccm_detection  # noqa: E402, F401
import ccm_json  # noqa: E402, F401
import ccm_jsonl  # noqa: E402, F401
import ccm_notify  # noqa: E402, F401
import ccm_pane_state  # noqa: E402, F401
import ccm_render  # noqa: E402, F401
import ccm_rules  # noqa: E402, F401
import ccm_runtime  # noqa: E402, F401
import ccm_send  # noqa: E402, F401
import ccm_spool  # noqa: E402, F401
import ccm_signals  # noqa: E402, F401
import ccm_snapshot  # noqa: E402, F401
import ccm_window  # noqa: E402, F401


# ─── CLI entry point ───
# argparse-based dispatch for the Python-side subcommands. The bash
# `ccm` wrapper forwards `ccm <cmd> [args...]` to
# `python3 lib/ccm_core.py <cmd> [args...]`; this block is what
# resolves <cmd>. Bash-side commands (init, setup-hooks, hooks
# cleanup, claude-md install, init wizard, dashboard) stay in the
# bash wrapper because they touch interactive prompts or run a
# different Python entry point (lib/dashboard.py).
#
# Every subcommand is registered as a `(name, handler, configurer)`
# triple. The configurer adds parser-specific arguments; the handler
# receives parsed args and is the side-effecting body. Adding a new
# subcommand means appending one entry to `_SUBCOMMANDS` — no
# elif-chain editing.

def _clear_notifications_handler(_args):
    rc = ccm_notify.clear_notifications()
    if rc < 0:
        ccm_warn("terminal-notifier is not installed. "
                 "Install with: brew install terminal-notifier")
        sys.exit(1)
    if rc == 0:
        ccm_info("No ccm notifications were in Notification Center")
    else:
        ccm_info(f"Cleared {rc} ccm notification(s) from Notification Center")


def _debug_handler(args):
    if args.subcommand != "trace":
        print(f"Unknown debug subcommand: {args.subcommand!r}", file=sys.stderr)
        print("Available: trace", file=sys.stderr)
        sys.exit(2)
    ccm_commands.cmd_debug_trace(args.target, interval=args.interval,
                                 max_time=args.max_time)


def _add_debug_args(p):
    p.add_argument("subcommand", choices=["trace"],
                   help="Debug action (currently only 'trace')")
    p.add_argument("target",
                   help="Project name/substring, or a tmux target "
                        "(pane %%42, window @7, session:index) for a "
                        "session ccm does not manage")
    p.add_argument("interval", nargs="?", type=float, default=0.3,
                   help="Polling interval in seconds (default: 0.3)")
    p.add_argument("--max-time", type=_non_negative_int,
                   default=ccm_commands.TRACE_MAX_TIME_DEFAULT,
                   help="Stop after this many seconds; 0 for no limit "
                        "(default: 43200, 12 hours). The trace also stops "
                        "when the traced window closes")


def _non_negative_int(text):
    import argparse
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a whole number: {text!r}")
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


def _add_name_arg(p, *, optional=True):
    p.add_argument("name", nargs="?" if optional else None, default="")


def _add_name_pair(p):
    p.add_argument("name", nargs="?", default="")
    p.add_argument("new_name", nargs="?", default="")


def _add_dir_and_name(p):
    p.add_argument("dir", nargs="?", default="")
    p.add_argument("name", nargs="?", default="")


def _handle_add(args):
    """`ccm add` handler — prompts for directory creation when the
    path is missing and stdin is a tty.

    Why the tty gate: existing scripts / snapshot-restore paths
    that call `ccm add <missing>` expect deterministic "die" today.
    Adding a prompt unconditionally would (a) hang non-tty
    callers waiting on stdin or (b) auto-create dirs the script
    didn't intend. The `sys.stdin.isatty()` gate preserves the
    contract for automated callers while giving interactive
    users a one-step "create + add" affordance.

    Parent-must-exist (no recursive `mkdir -p`): typo'd paths
    are far more common than legitimate deep tree creation
    requests. Refusing when the parent is missing forces the
    caller to spell intent explicitly; `cmd_add` enforces the
    same rule even if `create_dir=True` is supplied.
    """
    create_dir = False
    if args.dir and sys.stdin.isatty():
        expanded = os.path.expanduser(args.dir)
        if not os.path.exists(expanded):
            parent = os.path.dirname(os.path.abspath(expanded)) or "/"
            if os.path.isdir(parent):
                try:
                    ans = input(f"Create '{expanded}'? [y/N] ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    return
                if ans in ("y", "yes"):
                    create_dir = True
                else:
                    return  # user declined; quietly exit
    ccm_commands.cmd_add(args.dir, args.name, create_dir=create_dir)


def _handle_stop(args):
    """`ccm stop` handler — passthrough so `--all` reaches cmd_stop.

    With a plain positional configurer, argparse rejects `--all` as
    an unknown option (exit 2) before the handler ever runs, which
    made the documented `ccm stop --all` — and its `_autosave`
    snapshot — unreachable from the CLI. Raw-argv passthrough (the
    same mechanism as capture / send / errors) lets cmd_stop see
    the flag itself."""
    if len(args.rest) > 1:
        ccm_die("Usage: ccm stop <name>|--all")
    ccm_commands.cmd_stop(args.rest[0] if args.rest else "")


def _passthrough_argparse_config(p):
    """Marker configurer: the subcommand bypasses argparse and
    receives raw `argv[1:]` as `rest`. The handler does its own
    flag parsing — necessary for commands that allow flags
    intermixed with positionals (`ccm capture --copy demo` is as
    valid as `ccm capture demo --copy`), which `nargs="*"` and
    `nargs=REMAINDER` both reject. The dispatcher detects this
    configurer by identity and skips `parse_args`."""
    p.add_argument("rest", nargs="*")


# (subcommand, configurer, handler). Configurers receive the
# subparser; handlers receive the namespace and dispatch.
# Use `_passthrough_argparse_config` as the configurer to opt a
# subcommand into raw-argv passthrough (handler parses its own flags).
_SUBCOMMANDS = (
    ("status", _passthrough_argparse_config,
     lambda a: ccm_json.cmd_status(a.rest)),
    ("ports", lambda p: None,
     lambda a: ccm_render.print_ports()),
    ("tree", lambda p: None,
     lambda a: ccm_render.print_tree()),
    ("statusline", lambda p: None,
     lambda a: ccm_render.print_statusline()),
    ("add", _add_dir_and_name, _handle_add),
    ("open", _add_dir_and_name,
     lambda a: ccm_commands.cmd_open(a.dir, a.name)),
    ("register", _add_name_pair,
     lambda a: ccm_commands.cmd_register(a.name, a.new_name)),
    ("unregister", _add_name_arg,
     lambda a: ccm_commands.cmd_unregister(a.name)),
    ("rename", _add_name_pair,
     lambda a: ccm_commands.cmd_rename(a.name, a.new_name)),
    ("remove", _add_name_arg,
     lambda a: ccm_commands.cmd_remove(a.name)),
    ("attach", _add_name_arg,
     lambda a: ccm_commands.cmd_attach(a.name)),
    ("list", lambda p: None,
     lambda a: ccm_commands.cmd_list()),
    ("capture",
     _passthrough_argparse_config,
     lambda a: ccm_commands.cmd_capture(a.rest)),
    ("exit", _passthrough_argparse_config,
     lambda a: ccm_commands.cmd_exit(a.rest)),
    ("stop",
     _passthrough_argparse_config,
     _handle_stop),
    ("send",
     _passthrough_argparse_config,
     lambda a: ccm_send.cmd_send(a.rest)),
    ("sidekick-send",
     _passthrough_argparse_config,
     lambda a: ccm_send.cmd_sidekick_send(a.rest)),
    ("spool",
     _passthrough_argparse_config,
     lambda a: ccm_spool.cmd_spool(a.rest)),
    ("roles", _passthrough_argparse_config,
     lambda a: __import__("ccm_roles").cmd_roles(a.rest)),
    ("prepare-logout", _passthrough_argparse_config,
     lambda a: ccm_snapshot.cmd_prepare_logout(a.rest)),
    ("finish-restore", _passthrough_argparse_config,
     lambda a: ccm_snapshot.cmd_finish_restore(a.rest)),
    ("snapshot-save", _add_name_arg,
     lambda a: ccm_snapshot.cmd_snapshot_save(a.name)),
    ("snapshot-load", _add_name_arg,
     lambda a: ccm_snapshot.cmd_snapshot_load(a.name)),
    ("auto-restore", lambda p: None,
     lambda a: ccm_snapshot.cmd_auto_restore()),
    ("snapshot-list", lambda p: None,
     lambda a: ccm_snapshot.cmd_snapshot_list()),
    ("snapshot-delete", _add_name_arg,
     lambda a: ccm_snapshot.cmd_snapshot_delete(a.name)),
    ("reset-window", lambda p: None,
     lambda a: ccm_commands.cmd_reset_window()),
    ("reset", _add_name_arg,
     lambda a: ccm_commands.cmd_reset(a.name)),
    ("ignore", _add_name_arg,
     lambda a: ccm_commands.cmd_ignore(a.name)),
    ("unignore", _add_name_arg,
     lambda a: ccm_commands.cmd_unignore(a.name)),
    ("errors",
     _passthrough_argparse_config,
     lambda a: ccm_commands.cmd_errors(a.rest)),
    ("doctor", lambda p: p.add_argument("--verbose", action="store_true"),
     lambda a: ccm_commands.cmd_doctor(verbose=a.verbose)),
    ("setup-sidekick-hooks", _add_name_arg,
     lambda a: ccm_commands.cmd_setup_sidekick_hooks(a.name)),
    ("remove-sidekick-hooks", _add_name_arg,
     lambda a: ccm_commands.cmd_remove_sidekick_hooks(a.name)),
    ("clear-notifications", lambda p: None, _clear_notifications_handler),
    ("debug", _add_debug_args, _debug_handler),
    ("bg-list", lambda p: None,
     lambda a: ccm_render.print_bg_sessions()),
)


# Derived from the subcommand table: any command whose configurer
# is `_passthrough_argparse_config` opts into raw-argv passthrough.
# Adding a new flag-intermixing command requires no change here.
_PASSTHROUGH_COMMANDS = frozenset(
    name for name, configure, _ in _SUBCOMMANDS
    if configure is _passthrough_argparse_config
)


def _build_parser():
    import argparse
    parser = argparse.ArgumentParser(
        prog="ccm_core.py",
        description="ccm core dispatcher (called by the bash `ccm` wrapper).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    handlers = {}
    for name, configure, handler in _SUBCOMMANDS:
        sp = sub.add_parser(name)
        configure(sp)
        handlers[name] = handler
    return parser, handlers


def dispatch(argv):
    """Run a ccm subcommand. `argv` is the args after the program
    name (e.g. `["send", "demo", "--file", "msg.txt"]`)."""
    import argparse
    if argv and argv[0] in _PASSTHROUGH_COMMANDS:
        cmd = argv[0]
        rest = argv[1:]
        for name, _configure, handler in _SUBCOMMANDS:
            if name == cmd:
                handler(argparse.Namespace(cmd=cmd, rest=rest))
                return
    parser, handlers = _build_parser()
    ns = parser.parse_args(argv)
    handlers[ns.cmd](ns)


if __name__ == "__main__":
    dispatch(sys.argv[1:])
