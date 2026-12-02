"""Reader for an external approval tool's record of waiting requests.

A tool that answers Claude Code's permission requests outside the
terminal (a hook that holds the request while the user answers it in
another app) can tell ccm which sessions have a subagent request
waiting for the user there. Claude Code shows no dialog for such a
request while the tool holds it, so without this record ccm would
know only that a request was made, not where it can be answered.

The user names the tool's directory in the `@ccm-approval-dir` tmux
option. Unset, nothing here is read. The tool writes, and ccm only
reads:

  - `<dir>/v1/provider.json`:
    `{"v": 1, "name": str, "gen": str, "alive_until": int}` -- the
    running writer's generation, renewed while it runs.
  - `<dir>/v1/sessions/<session_id>.json`:
    `{"v": 1, "gen": str, "session_id": str, "waiting": int,
    "since": int, "until": int}` -- present only while at least one
    of that session's subagent requests waits for the user in the
    tool; removed when none does.

A session's record counts only while the writer's lease and the
record's own deadline are both in the future, the generations match,
and every field has its contracted form; anything else reads as no
record. The directory and both files are opened one component at a
time without following symlinks, and must belong to the user (the
ancestors to the user or root) and be writable by no one else.
"""

import json
import os
import re
import stat
import time

APPROVAL_DIR_OPTION = "@ccm-approval-dir"

#: Longest lease or deadline ahead of now a record may claim.
#: Anything further out is a broken clock or writer, and is ignored.
MAX_LEASE_SEC = 300
MAX_WAIT_SEC = 3600

#: Largest record read; a bigger file is not a record.
MAX_RECORD_BYTES = 4096

#: The tool's display name, as it may appear in ccm's own output.
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,15}")
_UUID = re.compile(
    r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")

#: Shown when the tool gives no usable name.
GENERIC_NAME = "external"

_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_v1(record) -> bool:
    return bool(record) and _is_int(record.get("v")) and record.get("v") == 1


#: The writer's generation: an opaque token.
_GEN = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _private(st, uid) -> bool:
    return st.st_uid == uid and not st.st_mode & 0o077


def _trusted_ancestor(st, uid) -> bool:
    """A directory above the tool's own: the user's or root's, and
    writable by no one else (so a shared, sticky one fails too)."""
    return st.st_uid in (uid, 0) and not st.st_mode & 0o022


def _open_dir(path):
    """A descriptor for the directory `path`, opened from `/` one
    component at a time without following a symlink. Ancestors must
    belong to the user or root and be writable by no one else; the
    directory itself must be private to the user. None otherwise."""
    if not isinstance(path, str) or not os.path.isabs(path):
        return None
    parts = [p for p in path.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    uid = os.getuid()
    try:
        fd = os.open("/", _DIR_FLAGS)
    except OSError:
        return None
    try:
        for i, part in enumerate(parts):
            nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise OSError
            if i == len(parts) - 1:
                if not _private(st, uid):
                    raise OSError
            elif not _trusted_ancestor(st, uid):
                raise OSError
        return fd
    except OSError:
        os.close(fd)
        return None


def _open_subdir(fd, name):
    """`name` under the open directory `fd`, private to the user, or None."""
    try:
        sub = os.open(name, _DIR_FLAGS, dir_fd=fd)
    except OSError:
        return None
    try:
        st = os.fstat(sub)
        if stat.S_ISDIR(st.st_mode) and _private(st, os.getuid()):
            return sub
    except OSError:
        pass
    os.close(sub)
    return None


def _read_record(fd, name):
    """The JSON object in file `name` under the open directory `fd`:
    a regular file private to the user, at most `MAX_RECORD_BYTES`.
    None when it is absent or anything about it is off."""
    try:
        f = os.open(name, _FILE_FLAGS, dir_fd=fd)
    except OSError:
        return None
    try:
        st = os.fstat(f)
        if not stat.S_ISREG(st.st_mode) or not _private(st, os.getuid()):
            return None
        data = os.read(f, MAX_RECORD_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(f)
    if len(data) > MAX_RECORD_BYTES:
        return None
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _provider(record, now):
    """`(gen, name)` from a valid provider record, else None."""
    if not _is_v1(record):
        return None
    gen = record.get("gen")
    alive = record.get("alive_until")
    if not (isinstance(gen, str) and _GEN.fullmatch(gen) and _is_int(alive)
            and now < alive <= now + MAX_LEASE_SEC):
        return None
    name = record.get("name")
    if not (isinstance(name, str) and _NAME.fullmatch(name)):
        name = GENERIC_NAME
    return gen, name


# The provider record read last, `(approval_dir, monotonic time,
# record)`, reused for a second so the windows of one detection pass
# normally see the same generation and name. Its deadline is still
# checked on every use.
_PROVIDER = (None, 0.0, None)


def _shared_provider(approval_dir, v1, now):
    global _PROVIDER
    cached_dir, at, record = _PROVIDER
    mono = time.monotonic()
    if cached_dir != approval_dir or mono - at >= 1.0:
        record = _read_record(v1, "provider.json")
        _PROVIDER = (approval_dir, mono, record)
    return _provider(record, now)


def _session_waits(record, session_id, gen, now) -> bool:
    if not _is_v1(record):
        return False
    waiting = record.get("waiting")
    since = record.get("since")
    until = record.get("until")
    return (record.get("gen") == gen
            and record.get("session_id") == session_id
            and _is_int(waiting) and waiting >= 1
            and _is_int(since) and since <= now
            and _is_int(until) and now < until <= now + MAX_WAIT_SEC)


def waiting_where(approval_dir, session_ids, now=None):
    """The tool's display name when one of `session_ids` has a
    subagent request waiting for the user in the tool, else None.

    `approval_dir` is the `@ccm-approval-dir` value; empty means the
    feature is off and nothing is opened. Ids that are not UUIDs are
    skipped. Never raises."""
    if not approval_dir:
        return None
    ids = [s for s in session_ids if isinstance(s, str) and _UUID.fullmatch(s)]
    if not ids:
        return None
    if now is None:
        now = int(time.time())
    root = _open_dir(approval_dir)
    if root is None:
        return None
    v1 = sessions = None
    try:
        v1 = _open_subdir(root, "v1")
        if v1 is None:
            return None
        provider = _shared_provider(approval_dir, v1, now)
        if provider is None:
            return None
        gen, name = provider
        sessions = _open_subdir(v1, "sessions")
        if sessions is None:
            return None
        for sid in ids:
            if _session_waits(_read_record(sessions, sid + ".json"),
                              sid, gen, now):
                return name
        return None
    finally:
        for fd in (sessions, v1, root):
            if fd is not None:
                os.close(fd)
