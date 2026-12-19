"""Which tmux server `_autosave` belongs to.

Every tmux server of a user shares one snapshot directory, so a second
server (`tmux -L`, `tmux -S`) must neither restore the first one's
windows at startup nor save its own over them. `.autosave-owner` in
that directory names the server that saves and restores automatically.

The owner keeps `_autosave` while it runs. Once it has ended, the next
server on the same socket follows it. A server on another socket takes
it only when the user asks there, by saving or restoring by hand or
with a restore at startup: one that ran beside the owner would
otherwise save its windows over those the next login restores.
"""

import json
import os
import subprocess
from contextlib import contextmanager
from typing import NamedTuple, Optional

import ccm_core
import ccm_jsonl
import ccm_snapshot_store as store
from ccm_constants import TMUX_SERVER_FORMAT

RECORD = '.autosave-owner'
VERSION = 1

MINE = 'mine'        # this server
FREE = 'free'        # no owner, or one that ran on this socket and ended
OTHER = 'other'      # another server that is running
ENDED = 'ended'      # a server that no longer runs
LEFT = 'left'        # the owner has ended; taken only when the user asks
UNKNOWN = 'unknown'  # one of the two could not be identified or checked

#: How far `ps` and tmux may differ on when a server started: a clock
#: step moves what `ps` derives on some systems. Another tmux process
#: under the same pid this close to the owner's start is not expected.
START_TOLERANCE_SEC = 600


class Server(NamedTuple):
    pid: int
    start_time: int
    socket_path: str

    def key(self) -> str:
        """The form tmux prints for TMUX_SERVER_FORMAT."""
        return f'{self.pid}:{self.start_time}:{self.socket_path}'


def parse(text) -> Optional[Server]:
    """The server `text` names (see `Server.key`), or None."""
    if not isinstance(text, str):
        return None
    pid, _, rest = text.strip().partition(':')
    start, _, socket_path = rest.partition(':')
    if not (pid.isascii() and pid.isdigit() and start.isascii() and start.isdigit()
            and socket_path):
        return None
    server = Server(int(pid), int(start), socket_path)
    return server if server.pid > 1 and server.start_time > 0 else None


def current(query=None) -> Optional[Server]:
    """The tmux server this command talks to, or None when unreadable."""
    return parse((query or ccm_core.tmux_query)('display-message', '-p', TMUX_SERVER_FORMAT))


def running(server) -> Optional[bool]:
    """Whether `server` is still running; None when that cannot be told.
    Asks the process table, not the socket: a busy server answers late,
    and a removed socket leaves its server running."""
    try:
        os.kill(server.pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except OSError:
        pass  # it exists and is not ours to signal
    try:
        r = subprocess.run(['ps', '-o', 'lstart=,comm=', '-p', str(server.pid)],
                           capture_output=True, text=True, errors='replace', timeout=5,
                           env={'LC_ALL': 'C', 'TZ': 'UTC', 'PATH': '/bin:/usr/bin:/usr/sbin'})
    except (OSError, subprocess.SubprocessError):
        return None
    fields = r.stdout.split(None, 5)
    started = ccm_jsonl._parse_lstart_utc(' '.join(fields[:5]))
    if r.returncode != 0 or started is None or len(fields) < 6:
        return None
    if not os.path.basename(fields[5].strip()).startswith('tmux'):
        return False
    return abs(started - server.start_time) <= START_TOLERANCE_SEC


def relation(key, me) -> str:
    """How the server a record names (see `Server.key`) relates to
    server `me`: MINE, OTHER (it runs), ENDED or UNKNOWN. Judged once
    by each caller: asked again, the answer may differ."""
    server = parse(key)
    if server is None or me is None:
        return UNKNOWN
    if server == me:
        return MINE
    if server.pid == me.pid:
        return ENDED  # its pid is this server's now
    return {True: OTHER, False: ENDED, None: UNKNOWN}[running(server)]


def path():
    return store.directory() / RECORD


def standing(me) -> str:
    """Where server `me` stands; reads only."""
    if me is None:
        return UNKNOWN
    try:
        text = path().read_text(encoding='utf-8', errors='replace')
    except FileNotFoundError:
        return FREE
    except OSError:
        return UNKNOWN
    try:
        record = json.loads(text)
        owner = parse(record['server']) if record['version'] == VERSION else None
    except (ValueError, KeyError, TypeError):
        owner = None
    if owner is None:
        return LEFT  # it names nobody to ask
    status = relation(owner.key(), me)
    if status == ENDED:
        return FREE if owner.socket_path == me.socket_path else LEFT
    return status


def may_take(status, asked=False) -> bool:
    """Whether a server standing so may write `_autosave`. `asked`: the
    user asked for it here."""
    return status in (MINE, FREE) or (asked and status == LEFT)


def take(me, status):
    """Record `me` as the owner, after it restored `_autosave` (a write
    goes under `taking`).
    `status` is the standing `may_take` accepted under the same hold on
    `store.locked()`."""
    if status != MINE:
        store._put(path(), {'version': VERSION, 'server': me.key()})
        store._sync_dir()


def _reads_as(snapshot, data):
    try:
        return store.read(snapshot) == data
    except store.SnapshotError:
        return False


@contextmanager
def taking(me, status):
    """Around writing `_autosave`: `take` first, since a save cut off
    before the owner is recorded would leave a snapshot of this server
    that another one may take. A write that fails takes nothing, if the
    snapshot is seen to be the one from before."""
    snapshot = store.directory() / '_autosave.json'
    old = store.read(snapshot)
    before = path().read_bytes() if path().exists() else None
    take(me, status)
    try:
        yield
    except BaseException:
        if status != MINE and _reads_as(snapshot, old):
            if before is None:
                path().unlink(missing_ok=True)
            else:
                path().write_bytes(before)
        raise


#: Why this server does not save or restore `_autosave`.
REASONS = {
    OTHER: 'another running tmux server owns _autosave',
    LEFT: 'the tmux server that owned _autosave has ended; run `ccm snapshot save _autosave` to save this one instead',
    UNKNOWN: 'the tmux server that owns _autosave could not be checked',
}
