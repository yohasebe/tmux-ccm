"""`ccm spool` — store-and-forward queue for cross-project messages.

When `ccm send` finds the target BUSY / PERMIT / SHELL (or otherwise
momentarily undeliverable), the message is spooled instead of
refused, so the sender owns no retry loop: it is written to `$CCM_DATA_DIR/spool/<project>/` and the
periodic reconciler (the `inject-status` full pass, under its flock)
delivers it once the target is genuinely ready. No daemon, no LLM
broker — the mechanism is a directory, a rename, and the detection
ccm already runs.

A queue names a project, and projects of two tmux servers can share a
name, so each server has its own queues (`root`): `spool/` on tmux's
default socket, `spool-<tag>/` on any other. A server restarted on its
socket goes on with its queues.

Layout per project (`<project>` is the registered project name):

    <project>/<ms>-<sender>.msg     pending, sorted oldest-first
    <project>/<ms>-<sender>.msg.claimed      claimed by a delivery pass
    <project>/delivered/            evidence of what went out
    <project>/held/                 typed, not known to be taken
    <project>/expired/              evidence of what outlived the TTL
    <project>/names.lock            held while a name is chosen and used
    <project>/delivery.lock         per-project mkdir lock (atomic)

Delivery semantics, deliberately chosen and pinned by tests:

  - **One prompt per project per pass.** Two back-to-back sends
    would land the second in the input buffer of the turn the first
    just started — the mixing the BUSY refusal existed to prevent.
    What is waiting goes out together instead, as one prompt with
    each message under its own envelope (SPOOL_BATCH_MAX,
    SPOOL_BATCH_MAX_BYTES, and no more than the input box shows
    whole), so a target idle only briefly between long turns does
    not let the rest age out one turn at a time.
  - **Claim-by-rename** (`msg` → `msg.claimed`) before typing, so
    a concurrent pass cannot pick the same message up.
  - **Typed once, never lost silently.** A message moves to `held/`
    before it is typed, and is not typed when it cannot be moved. A
    pass that dies earlier leaves it for the next one to deliver;
    from then on it never returns to the queue, and stays in `held/`
    for a reader to judge unless it is seen to be taken. A claim left
    by a version that typed before it recorded (`.msg.delivering`)
    goes to `held/` too: whether it was typed is not known.
  - **TTL.** A queued instruction goes stale: delivered hours late,
    it executes out of context. Messages older than
    `CCM_SPOOL_TTL_SEC` (default 60 min) move to `expired/` and are
    surfaced in `ccm status` / `ccm doctor` instead of delivering.
    Time the target spent waiting on its user (PERMIT) and time no
    delivery pass ran (the machine asleep, no client attached) do not
    count: the message waited on the reader, not on the world. Any
    message older than `CCM_SPOOL_MAX_AGE_SEC` (default 24 h) expires
    regardless (`pauses.json` per project).
  - **Hand-back.** An expired message is reported to its sender as a
    queued notice from ccm (label `ccm--notice`), so the sender
    decides whether to send it again. Once that notice is delivered
    the record stops counting as undelivered (`<record>.handed-back`
    beside it). A notice from ccm that expires is not reported in
    turn.
  - **Fail-closed readiness.** Unlike the interactive `ccm send`
    (whose capture hiccups fail open so as not to break working
    sends), the unattended pass defers whenever readiness is in
    doubt: raw state not IDLE, an agents-TUI screen, a composer
    holding a draft, or an unreadable capture all leave the message
    queued for the next pass. The TTL is the backstop for a target
    that never becomes ready.
  - **No auto-launch.** A SHELL target stays queued until Claude is
    started by other means; the spool never starts sessions.
"""

import contextlib
import errno
import fcntl
import json
import os
import re
import secrets
import shlex
import time

import ccm_composer
import ccm_constants
import ccm_core
import ccm_notify
import ccm_send  # shared typing helpers (_send_keys / _type_body)
import ccm_signals
from ccm_pane_state import (
    capture_composer_snapshot, detect_pane_state, enumerate_window_panes,
    read_work_clock, screen_rows,
)

SPOOL_ROOT = os.path.join(ccm_constants.CCM_DATA_DIR, "spool")

# How long a queued message stays deliverable. An instruction that
# arrives an hour late is not the instruction the sender meant — see
# the module docstring. Env-overridable for deployments whose messages
# legitimately wait longer.
SPOOL_TTL_SEC = int(os.environ.get("CCM_SPOOL_TTL_SEC", "3600"))

# The bound on a message's age however long its target waited on its
# user or the machine slept.
SPOOL_MAX_AGE_SEC = int(os.environ.get("CCM_SPOOL_MAX_AGE_SEC", "86400"))

# A target that works in long turns is idle only briefly between
# them, and a typed prompt starts the next turn. Everything waiting
# for it goes in that one prompt, oldest first, up to these bounds;
# the rest waits for the next idle moment.
SPOOL_BATCH_MAX = 5
SPOOL_BATCH_MAX_BYTES = 16384

# The sender label of ccm's own notices. It cannot be a project name:
# `validate_name` collapses a run of hyphens, so no project is named
# with `--`. A notice is never handed back.
SYSTEM_SENDER = "ccm--notice"


#: What a message claimed for delivery, and not begun to type, ends in.
_CLAIM = ".claimed"
#: The same in versions that moved a message to its record only after
#: typing it.
_OLD_CLAIM = ".delivering"

#: A queue's delivery lock, a directory in the queue's own.
_LOCK = "delivery.lock"


def _pass_gap_sec():
    """Two delivery passes further apart than this mean no pass could
    run in between (sleep, no attached client): that time does not
    age a message. Passes run about every CCM_RECONCILE_INTERVAL."""
    try:
        interval = max(1, int(os.environ.get("CCM_RECONCILE_INTERVAL", "20")))
    except ValueError:
        interval = 20
    return max(120, 3 * interval)

# A delivery pass holding a lock for longer than this died mid-pass
# (the reconciler crashed between claim and release). Reclaim rather
# than strand the project forever.
_LOCK_STALE_SEC = 120

#: How long to wait for a queue's `names.lock`, held for one rename or
#: the writing of one message.
_NAMING_WAIT_SEC = 2.0

# Evidence dirs are trimmed past this age — they exist so a delivery
# (or an expiry) can be accounted for, not as an archive.
_EVIDENCE_KEEP_SEC = 7 * 86400

_SPOOL_USAGE = (
    "Usage: ccm spool list [project]          Inspect pending, held and expired messages\n"
    "       ccm spool cancel <id> [project]   Withdraw a queued message\n"
    "       ccm spool cancel --all [project]  Withdraw all of them\n"
    "       ccm spool clear-expired [project] Delete expired records only; sends nothing\n"
    "       ccm spool clear-held [project]    Acknowledge held ones\n"
    "       ccm spool show <expired|held> <id> <project>\n"
    "       ccm spool discard <expired|held> <id> <project> [--yes]\n"
    "       ccm spool resend expired <id> <project> [--start] [--yes]"
)


def root():
    """The directory of this tmux server's queues. The socket alone
    decides it, so every command and every restart finds the same one.
    Raises OSError when the server cannot be told: another server's
    queue must not be read or changed as this one's."""
    socket_path = ccm_core.tmux_socket()
    if socket_path is None:
        raise OSError("the tmux server could not be identified")
    if socket_path == ccm_core.DEFAULT_SOCKET:
        return SPOOL_ROOT
    return f"{SPOOL_ROOT}-{ccm_core.socket_tag(socket_path)}"


def make_private(directory):
    """Create the queue directory `directory`, or close an existing one
    to other users: the messages below it are for this user alone. What
    a symbolic link there points to keeps its permissions: its owner put
    it there, and it may serve other purposes."""
    os.makedirs(os.path.dirname(directory), exist_ok=True)
    try:
        os.mkdir(directory, 0o700)
        return
    except FileExistsError:
        if os.path.islink(directory):
            return
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_mode & 0o077:
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def all_roots():
    """The queue directories of every tmux server."""
    parent, base = os.path.split(SPOOL_ROOT)
    try:
        names = os.listdir(parent)
    except OSError:
        return []
    return [os.path.join(parent, n) for n in sorted(names)
            if (n == base or re.fullmatch(re.escape(base) + r"-[0-9a-f]{12}", n))
            and os.path.isdir(os.path.join(parent, n))]


def queued_elsewhere():
    """How many messages wait in the queues of other tmux servers."""
    here = root()
    return sum(len(_waiting(pdir)) for other in all_roots() if other != here
               for _name, pdir in _iter_project_dirs(within=other))


def can_have_queue(name):
    """Whether `name` can be that of a queue directory. As a path, any
    other name is that of another directory or of another queue."""
    return os.path.basename(name) == name and name not in ("", ".", "..")


def _project_dir(name):
    return os.path.join(root(), name)


def _safe_component(s):
    """Make an arbitrary sender label filename-safe."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-.")
    return cleaned or "unknown"


def _parse_msg_name(filename):
    """`(queued_ts, sender)` from `<ms>-<sender>.msg`, or None."""
    if not filename.endswith(".msg"):
        return None
    stem = filename[:-4]
    ms, sep, sender = stem.partition("-")
    if not sep or not ms.isdigit() or not sender:
        return None
    return int(ms) / 1000.0, sender


def _pending(pdir):
    """Pending message filenames in `pdir`, oldest first.

    `.claimed` and `.tmp` (mid-write) names are excluded;
    a claimed message belongs to the pass that claimed it
    (`_requeue_interrupted` once that pass died).
    """
    try:
        names = os.listdir(pdir)
    except OSError:
        return []
    return sorted(
        n for n in names
        if n.endswith(".msg") and os.path.isfile(os.path.join(pdir, n))
    )


def _claimed(pdir):
    """Messages claimed for delivery and not begun to type, or left so
    by a delivery that was cut off, oldest first. They still wait."""
    try:
        return sorted(n for n in os.listdir(pdir) if n.endswith(".msg" + _CLAIM))
    except OSError:
        return []


def _waiting(pdir):
    """The messages still on their way: waiting ones and claimed ones."""
    return _pending(pdir) + _claimed(pdir)


def may_have_waiting(name):
    """Whether a message may still wait for project `name`: one is
    there, claimed or not, or the queue cannot be read."""
    if not can_have_queue(name):
        return False
    try:
        names = os.listdir(_project_dir(name))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return any(n.endswith((".msg", ".msg" + _CLAIM)) for n in names)


def _taken(path):
    """Whether something is at `path`. Raises when that cannot be told,
    unlike os.path.exists: the caller is about to put a message there."""
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False


def _recorded(pdir, name):
    """Whether a record of an earlier message has the name `name`."""
    return any(_taken(os.path.join(pdir, sub, name))
               for sub in ("held", "expired", "delivered"))


#: Whether the pass under way has waited for a lock in vain, None
#: outside a pass.
_waited_in_vain = None


@contextlib.contextmanager
def _waiting_once():
    """A pass waits in vain for a queue's lock only once: one it cannot
    have at once after that is left to the next pass."""
    global _waited_in_vain
    _waited_in_vain = False
    try:
        yield
    finally:
        _waited_in_vain = None


@contextlib.contextmanager
def _naming(pdir):
    """Held while a message is given its name in the queue, new or on
    its way back: a name found free stays free until it is used. Raises
    OSError when it cannot be had, and waits only briefly: a pass that
    waited for a stopped process would hold up every project."""
    global _waited_in_vain
    deadline = time.monotonic() + (0 if _waited_in_vain else _NAMING_WAIT_SEC)
    with open(os.path.join(pdir, "names.lock"), "a") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    if _waited_in_vain is not None:
                        _waited_in_vain = True
                    raise TimeoutError("another process holds the queue") from None
                time.sleep(0.02)
        yield


def _unused_path(pdir, ms, label):
    """`(ms, path)` of a new message queued at `ms` by the sender
    `label`, moved on by a millisecond while another message or a
    record of one has the name: order and the time shown do not change
    at this granularity. Call it, and use the name, under `_naming`."""
    while True:
        name = f"{ms}-{label}.msg"
        path = os.path.join(pdir, name)
        if not (_taken(path) or _taken(path + _CLAIM)
                or _recorded(pdir, name)):
            return ms, path
        ms += 1


def enqueue(project, sender, body):
    """Append `body` to `project`'s spool. Returns `(msg_id, n_pending)`.

    The file holds the raw body only; the envelope is prepended at
    delivery time so its `delivered` timestamp is real. The write is
    tmp-then-rename so a concurrent delivery pass never reads a
    half-written message.

    Raises ValueError for a body holding control characters
    (`ccm_send.clean_message`), so nothing is queued that delivery
    would refuse to type.
    """
    body = ccm_send.clean_message(body)
    with _queue(project) as pdir:
        name = _add(pdir, sender, body)
    return name[:-4], len(_pending(pdir))


@contextlib.contextmanager
def _queue(project):
    """The project's queue directory, created when missing, under
    `_naming` and seen to be this project's alone. Raises OSError when
    it cannot be had."""
    if not can_have_queue(project):
        raise OSError("this name cannot be that of a queue directory; "
                      "rename the project")
    # Before the lock, which is not held while tmux is asked.
    windows = registered_windows()
    if windows is None:
        # Passing, as a lock that cannot be had is.
        raise TimeoutError("tmux could not be asked which projects exist")
    pdir = _project_dir(project)
    make_private(os.path.dirname(pdir))
    os.makedirs(pdir, exist_ok=True)
    with _naming(pdir):
        _own_directory(project, pdir, windows)
        yield pdir


def _sharing(project, names):
    """Which of `names`, other than `project`, have its queue directory:
    on a volume that ignores letter case, names that differ only in it
    do, and the messages there do not say whose they are."""
    mine = _project_dir(project)
    try:
        os.stat(mine)
    except FileNotFoundError:
        return []
    shared = []
    for name in names:
        try:
            if (name != project and can_have_queue(name)
                    and os.path.samefile(_project_dir(name), mine)):
                shared.append(name)
        except OSError as e:
            # No directory, or a name too long for one.
            if e.errno not in (errno.ENOENT, errno.ENAMETOOLONG):
                raise
    return sorted(shared)


def _own_queue(name, windows):
    """Whether no other project in `windows` has the queue directory of
    `name`; False when that cannot be told."""
    try:
        return not _sharing(name, windows)
    except OSError:
        ccm_core.log_caught_exception("spool-sharing")
        return False


def spelled_otherwise(project):
    """The other name the queue directory of `project` has on disk, None
    when it has the project's own or is not there. What is in it is that
    other project's, whether or not it is still registered, so ccm never
    renames it: a reader that listed the old name could act on the new
    one's messages. Raises OSError when it cannot be told."""
    try:
        entries = os.listdir(os.path.dirname(_project_dir(project)))
    except FileNotFoundError:
        return None
    return None if project in entries else next(
        iter(_sharing(project, entries)), None)


def _own_directory(project, pdir, windows):
    """See that the directory `pdir` is the queue of `project` alone,
    among the projects registered in `windows`, and is spelled so.
    Raises OSError when it is not."""
    shared = _sharing(project, windows)
    if shared:
        raise OSError(f"{shared[0]} and {project} have the same queue directory "
                      "on this volume; rename one of the projects")
    other = spelled_otherwise(project)
    if other is not None:
        raise OSError(
            f"its queue directory is still that of {other}; once nothing in it "
            "is needed, delete "
            + shlex.quote(os.path.join(os.path.dirname(pdir), other)))


def _add(pdir, sender, body):
    """Write a message to the queue, under `_naming`. Returns its file
    name."""
    ms, path = _unused_path(pdir, int(time.time() * 1000), _safe_component(sender))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(body)
    os.replace(tmp, path)
    try:
        _start_pauses(pdir, ms / 1000.0)
    except OSError:
        ccm_core.log_caught_exception("spool-pauses")  # the message is queued
    return os.path.basename(path)


def pending_counts():
    """`{project: n_pending}` for projects with a non-empty queue."""
    counts = {}
    try:
        here = root()
        entries = os.listdir(here)
    except OSError:
        return counts
    for entry in entries:
        pdir = os.path.join(here, entry)
        if os.path.isdir(pdir):
            n = len(_waiting(pdir))
            if n:
                counts[entry] = n
    return counts


def expired_counts():
    """`{project: n_expired}` for projects holding a message that was
    never delivered.

    Separate from `pending_counts` because the two mean opposite
    things to the reader: a pending count is work still on its way, an
    expired one is work that never arrived. Surfacing only the first
    is how the record of a loss stays invisible in the places people
    actually look.
    """
    return _subdir_counts("expired")


def _in_subdir(pdir, sub):
    """The message files a project keeps in `sub`, oldest first. An
    expired record its sender has been told about is not listed, nor is
    a held one whose message is being typed now."""
    try:
        names = set(os.listdir(os.path.join(pdir, sub)))
    except OSError:
        return []
    return sorted(n for n in names if n.endswith(".msg")
                  and n + HANDED_BACK not in names
                  and not (sub == "held"
                           and _being_typed(os.path.join(pdir, sub, n))))


def _lock_settled(path):
    """An open file for the held record at `path`, locked so that no
    delivery is typing it, or None while one is. A delivery locks the
    file before it puts it there and until it knows the outcome, and
    the system drops that lock when the process ends. Raises OSError
    when neither can be told."""
    f = open(path, "rb")
    try:
        fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if os.path.samestat(os.fstat(f.fileno()), os.lstat(path)):
            return f
    except BlockingIOError:
        pass
    except BaseException:
        f.close()
        raise
    f.close()
    return None


def unreadable_records(only=None):
    """`[(project, directory)]` for the records of undelivered messages
    that cannot be listed, so that no count says anything about them."""
    found = []
    for name, pdir in _iter_project_dirs(only=only):
        for sub in ("held", "expired"):
            directory = os.path.join(pdir, sub)
            try:
                os.listdir(directory)
            except FileNotFoundError:
                pass
            except OSError:
                found.append((name, directory))
    return found


def _being_typed(path):
    """Whether a delivery is typing the held record at `path`. False
    when that cannot be told: a record is rather shown than hidden."""
    try:
        f = _lock_settled(path)
    except OSError:
        return False
    if f is None:
        return True
    f.close()
    return False


def _subdir_counts(sub):
    """`{project: n}` for the messages each project keeps in `sub`."""
    counts = {}
    try:
        here = root()
        entries = os.listdir(here)
    except OSError:
        return counts
    for entry in entries:
        n = len(_in_subdir(os.path.join(here, entry), sub))
        if n:
            counts[entry] = n
    return counts


def held_counts():
    """`{project: n_held}` for projects whose message was typed into a
    session that did not take it — it is sitting in that session's
    input box, waiting for its user to confirm or clear it. Neither
    pending (ccm will not send it again) nor delivered."""
    return _subdir_counts("held")


def spool_summary():
    """{"pending": N, "expired": M, "held": H} across all projects,
    for doctor."""
    return {"pending": sum(pending_counts().values()),
            "expired": sum(expired_counts().values()),
            "held": sum(held_counts().values())}


HANDBACK = ".handback"
HANDED_BACK = ".handed-back"
_PAUSES = "pauses.json"


def _read_pauses(pdir):
    try:
        with open(os.path.join(pdir, _PAUSES), encoding="utf-8") as f:
            data = json.load(f)
        last = data.get("last_pass")
        spans = [(float(a), float(b)) for a, b in data.get("spans", [])
                 if float(a) < float(b)]
        return (float(last) if isinstance(last, (int, float)) else None), spans
    except (OSError, ValueError, TypeError, AttributeError):
        return None, []


def _start_pauses(pdir, now):
    """Give a queue that never had a record its first pass time, so
    the time until the first delivery pass can count as a pause like
    any other gap between passes. A record already there is left
    alone: its `last_pass` is then older still, which is no worse."""
    path = os.path.join(pdir, _PAUSES)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except OSError:
        return
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"last_pass": now, "spans": []}, f)


def note_pass(pdir, state, now):
    """Record one delivery pass over a project with pending messages.
    The time since the previous pass is a pause when the target waits
    on its user (PERMIT) or when the passes were too far apart for any
    delivery to have been tried. With nothing pending the record is
    left as it is, never removed (a removal could race `enqueue`
    creating it): a pause counts only from a message's queue time
    (`_aged`), so an old `last_pass` costs nothing."""
    path = os.path.join(pdir, _PAUSES)
    if not _pending(pdir):
        return
    last, spans = _read_pauses(pdir)
    if last is not None and last < now and (
            state == "PERMIT" or now - last > _pass_gap_sec()):
        if spans and spans[-1][1] >= last:
            spans[-1] = (spans[-1][0], now)
        else:
            spans.append((last, now))
    spans = [(a, b) for a, b in spans if b > now - SPOOL_MAX_AGE_SEC]
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"last_pass": now, "spans": spans}, f)
        os.replace(tmp, path)
    except OSError:
        pass


def _aged(queued, now, spans):
    """Seconds a message queued at `queued` has aged by `now`."""
    paused = sum(max(0.0, min(b, now) - max(a, queued)) for a, b in spans)
    return now - queued - paused


def _sender_projects(names):
    """`{sender label: project}` for the projects whose name a message
    file's sender label stands for alone. The label is the name made
    filename-safe (`_safe_component`), so `team+one` and `team-one`
    share one; such a label names no project and is never handed back."""
    seen = {}
    for name in names:
        seen.setdefault(_safe_component(name), set()).add(name)
    return {label: next(iter(found)) for label, found in seen.items()
            if len(found) == 1}


def _hand_back_to(pdir, sender, known):
    """The project to tell that a message of `sender` expired, or None.
    `known` maps a sender label to its project (`_sender_projects`)."""
    project = known.get(sender) if sender not in (SYSTEM_SENDER, "unknown") else None
    return None if project == os.path.basename(pdir) else project


def _hand_back(pdir, name, project, queued):
    """Queue a notice to `project`, the sender of an expired message,
    and leave a `.handback` note beside the record naming that notice.
    Call it under `_naming` of the project's queue."""
    target = os.path.basename(pdir)
    path = os.path.abspath(os.path.join(pdir, "expired", name))
    q = time.strftime("%H:%M", time.localtime(queued))
    body = (f"Your message to {target}, queued at {q}, expired before "
            f"its delivery to {target} could be confirmed.\n\n"
            f"Read it: {shlex.join(['cat', '--', path])}\n"
            f"If it is still needed, check {target} for it first "
            f"({shlex.join(['ccm', 'capture', target])}), then send it again: "
            f"{shlex.join(['ccm', 'send', '--file', path, '--', target])}")
    notice = _add(_project_dir(project), SYSTEM_SENDER, ccm_send.clean_message(body))
    with open(path + HANDBACK, "w", encoding="utf-8") as f:
        json.dump({"project": project, "notice": notice}, f)


def _settle_handbacks(pdir):
    """Mark an expired record handed back once its notice is delivered."""
    edir = os.path.join(pdir, "expired")
    try:
        names = os.listdir(edir)
    except OSError:
        return
    for n in names:
        if not n.endswith(".msg" + HANDBACK):
            continue
        note = os.path.join(edir, n)
        record = note[:-len(HANDBACK)]
        try:
            with open(note, encoding="utf-8") as f:
                data = json.load(f)
            project, notice = data["project"], data["notice"]
            if (not os.path.exists(record) or not isinstance(project, str)
                    or not isinstance(notice, str)
                    or os.path.basename(project) != project
                    or os.path.basename(notice) != notice):
                os.unlink(note)
                continue
            if os.path.exists(os.path.join(os.path.dirname(pdir), project, "delivered", notice)):
                os.rename(note, record + HANDED_BACK)
        except (OSError, ValueError, KeyError, TypeError):
            continue


def _expire_and_prune(pdir, now, known=None):
    """Move stale pending messages to expired/, hand them back to a
    sender `known` maps to its project (`_sender_projects`), and trim
    evidence. Returns the names found fit to deliver; the pass delivers
    no other, be it stale and not moved or not read here at all."""
    known = known or {}
    fresh = set()
    edir = os.path.join(pdir, "expired")
    _last, spans = _read_pauses(pdir)
    for name in _pending(pdir):
        parsed = _parse_msg_name(name)
        if parsed is None:
            fresh.add(name)  # it has no age
            continue
        queued, _sender = parsed
        overdue = now - queued > SPOOL_MAX_AGE_SEC
        if not (overdue or _aged(queued, now, spans) > SPOOL_TTL_SEC):
            fresh.add(name)
            continue
        project = _hand_back_to(pdir, _sender, known)
        with contextlib.ExitStack() as held:
            if project is not None:
                # The sender's queue first: a message that expired while
                # it could not take the notice would never be reported.
                try:
                    held.enter_context(_queue(project))
                except TimeoutError:
                    if not overdue:
                        continue  # expires on a later pass
                    project = None
                except OSError:
                    ccm_core.log_caught_exception("spool-hand-back")
                    project = None
            os.makedirs(edir, exist_ok=True)
            try:
                # The record is kept from now on, however long the
                # message waited. Set first: one moved with its old time
                # would be trimmed at once, with the notice pointing to it.
                os.utime(os.path.join(pdir, name), (now, now))
                os.rename(os.path.join(pdir, name),
                          os.path.join(edir, name))
            except OSError:
                continue  # tried again on the next pass
            try:
                if project is not None:
                    _hand_back(pdir, name, project, queued)
            except Exception:
                ccm_core.log_caught_exception("spool-hand-back")
        # Tell somebody. `ccm send` reported the message as queued, and
        # queued is not delivered — without this the only trace of the
        # loss is a count in `ccm spool list`, which nobody reads until
        # they notice a reply missing.
        try:
            ccm_notify.notify("SPOOLEXPIRED", os.path.basename(pdir), _sender)
        except Exception:
            ccm_core.log_caught_exception("spool-expire-notify")
    _settle_handbacks(pdir)
    for sub in ("delivered", "expired"):
        d = os.path.join(pdir, sub)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            path = os.path.join(d, name)
            try:
                if now - os.path.getmtime(path) > _EVIDENCE_KEEP_SEC:
                    os.unlink(path)
            except OSError:
                pass
    return fresh


# ─── per-project delivery lock ───

def _acquire_lock(pdir):
    """mkdir lockdir: atomic across the (already flock-serialised)
    reconciler and any future second driver. A stale lock belongs to
    a crashed pass — reclaim it. False too without the directory: made
    here, it would keep a name its project may no longer have."""
    lock = os.path.join(pdir, _LOCK)
    try:
        os.mkdir(lock)
        return True
    except FileExistsError:
        try:
            if time.time() - os.path.getmtime(lock) > _LOCK_STALE_SEC:
                os.rmdir(lock)
                os.mkdir(lock)
                return True
        except OSError:
            pass
        return False
    except OSError:
        return False


def _release_lock(pdir):
    try:
        os.rmdir(os.path.join(pdir, _LOCK))
    except OSError:
        pass


def _requeue_interrupted(pdir):
    """Put back what a pass that died had claimed and not begun to type:
    whoever holds the lock is the only one delivering, so a claim found
    then is nobody's. One that an earlier version left may have been
    typed, so it is recorded as held instead."""
    claims = (".msg" + _CLAIM, ".msg" + _OLD_CLAIM)
    if not any(n.endswith(claims) for n in os.listdir(pdir)):
        return
    if not _acquire_lock(pdir):
        return
    try:
        for name in os.listdir(pdir):
            if not name.endswith(claims):
                continue
            path = os.path.join(pdir, name)
            old = name.endswith(_OLD_CLAIM)
            waiting = path[:-len(_OLD_CLAIM if old else _CLAIM)]
            with _naming(pdir):
                if _taken(waiting) or old and _recorded(
                        pdir, os.path.basename(waiting)):
                    ms, _, label = os.path.basename(waiting)[:-4].partition("-")
                    if not ms.isdigit():
                        continue  # not a name of ours; left as it is
                    _ms, waiting = _unused_path(pdir, int(ms), label)
                if old:
                    os.makedirs(os.path.join(pdir, "held"), exist_ok=True)
                    waiting = os.path.join(pdir, "held", os.path.basename(waiting))
                os.rename(path, waiting)
    finally:
        _release_lock(pdir)


# ─── delivery ───

def _delivery_state(project):
    """The state a queued message waits on: the window's, except that
    a PERMIT made only by a subagent's waiting request counts as IDLE.
    That request is answered elsewhere and the main conversation's
    input box may be free; `_deliverable_pane` still reads its screen
    (and its input box) before typing. None without a project."""
    if project is None:
        return None
    if project.state == "PERMIT" and ccm_signals.permit_is_subagent_only(
            project.dir, project.cached_session_id or ""):
        return "IDLE"
    return project.state


def _deliverable_pane(win_target, expected_pane=None):
    """`(pane_id, None)` when the window can take a message right now,
    else `(None, reason)`. Fail-closed: any doubt defers the message
    to the next pass (the TTL bounds how long that can go on)."""
    ps_lines = ccm_core.ps_snapshot().strip().split("\n")
    panes = [p for p in enumerate_window_panes(win_target, ps_lines)
             if not p.ignored]
    if not panes:
        return None, "no panes"
    claude_panes = [p for p in panes if p.claude_pid]
    active = next((p for p in panes if p.active), None)
    if expected_pane is not None:
        if len(claude_panes) != 1 or claude_panes[0].pane_id != expected_pane:
            return None, "notification target changed"
        pane = claude_panes[0]
    elif active is not None and active.claude_pid:
        pane = active
    elif len(claude_panes) == 1:
        pane = claude_panes[0]
    else:
        return None, "delivery pane ambiguous"
    # One screen answers every question below: a dialog that a second
    # look shows would have been missed by the first.
    cap, attributed = capture_composer_snapshot(pane.pane_id)
    if not cap.strip():
        return None, "capture unreadable"
    raw = detect_pane_state(pane.pane_pid, pane.pane_id, ps_lines,
                            str(os.getpgrp()),
                            current_command=pane.current_command,
                            stored_clock=read_work_clock(win_target),
                            rows=screen_rows(cap))
    if raw != "IDLE":
        return None, f"raw state {raw}"
    if ccm_core.is_agents_tui(cap):
        return None, "agents TUI"
    if ccm_composer.composer_draft_fragment(
            cap, pane_text_attributed=attributed) is not None:
        return None, "composer holds a draft"
    return pane.pane_id, None


def _envelope(sender, queued_ts, now, mark=None):
    """The header a queued message is delivered under: provenance, so
    the receiver can tell a stale or duplicated delivery from a fresh
    one, and the reply route, so nobody relays by hand. A message can
    wait up to a day (SPOOL_MAX_AGE_SEC), so both times carry the date
    when it was queued on another day than it is delivered.

    `mark` names the delivery and the message's place in it
    (`3fa29c 1/2`). A body can contain a line shaped like a header, and
    in a prompt carrying several messages that line would pass for the
    next one; checking it against this delivery's mark and count tells
    them apart. The mark is random, not unique: a line written before
    could match it by chance (1 in 2**24)."""
    fmt = "%H:%M"
    if queued_ts and (time.localtime(queued_ts)[:3]
                      != time.localtime(now)[:3]):
        fmt = "%Y-%m-%d %H:%M"
    q = (time.strftime(fmt, time.localtime(queued_ts))
         if queued_ts else "?")
    d = time.strftime(fmt, time.localtime(now))
    reply = ("sender unavailable; confirm the reply destination"
             if sender == "unknown"
             else "a notice from ccm itself; no reply needed" if sender == SYSTEM_SENDER
             else f'reply with `ccm send {sender} "…"`')
    label = "ccm" if sender == SYSTEM_SENDER else sender
    delivery = f" · delivery {mark}" if mark else ""
    return f"[from: {label} · queued {q} · delivered {d}{delivery} — {reply}]"


def _batch(pdir, pending):
    """The oldest pending messages that go out together: at most
    SPOOL_BATCH_MAX of them and SPOOL_BATCH_MAX_BYTES of bodies, but
    always the oldest one, however large."""
    chosen, size = [], 0
    for name in pending[:SPOOL_BATCH_MAX]:
        try:
            n = os.path.getsize(os.path.join(pdir, name))
        except OSError:
            continue
        if chosen and size + n > SPOOL_BATCH_MAX_BYTES:
            break
        chosen.append(name)
        size += n
    return chosen


def _claim(pdir, msg_name):
    """Claim a waiting message, under `_naming`. Returns its name, a new
    one when a record has it, or None when it cannot be claimed."""
    src = path = os.path.join(pdir, msg_name)
    try:
        if _taken(src + _CLAIM):
            return None  # another message, cut off; never overwritten
        if _recorded(pdir, msg_name):
            ms, _, label = msg_name[:-4].partition("-")
            if not ms.isdigit():
                return None  # not a name of ours; left as it is
            _ms, path = _unused_path(pdir, int(ms), label)
        os.rename(src, path + _CLAIM)
    except OSError:
        return None  # claimed by a concurrent pass
    return os.path.basename(path)


def _deliver(project, pdir, msg_names):
    """Claim, deliver as one prompt, and file the messages. Returns
    True on delivery.

    Each message keeps its own envelope, in queue order. On any
    failure before the first key every claimed message is renamed back
    to pending and retried on a later pass. From then on, none is (see
    the module docstring)."""
    claimed = []
    try:
        with _naming(pdir):
            for msg_name in msg_names:
                name = _claim(pdir, msg_name)
                if name:
                    claimed.append(name)
    except OSError:
        ccm_core.log_caught_exception("spool-claim")
    if not claimed:
        return False
    locked = []
    try:
        return _deliver_claimed(project, pdir, claimed, locked)
    finally:
        for f in locked:
            f.close()


def _deliver_claimed(project, pdir, claimed, locked):
    """`_deliver` once the messages are claimed. The files appended to
    `locked` stay locked until the caller closes them."""
    def recorded(name):
        return os.path.join(pdir, "held", name)

    def put_back():
        with _naming(pdir):
            for name in claimed:
                src = os.path.join(pdir, name)
                os.rename(recorded(name) if name in moved else src + _CLAIM, src)

    moved = set()
    typing = False

    try:
        # The window by its id: the one settled for this queue, even
        # if windows were renumbered since the list was read. Without
        # one there is no window to type into safely.
        pane_id = None
        if ccm_core.is_window_id(project.window_id or ""):
            pane_id, _reason = _deliverable_pane(project.window_id)
        if pane_id is None:
            put_back()
            return False
        now = time.time()
        mark = secrets.token_hex(3)
        items = []
        for name in list(claimed):
            parsed = _parse_msg_name(name)
            queued, sender = parsed if parsed else (None, "unknown")
            with open(os.path.join(pdir, name + _CLAIM),
                      encoding="utf-8", newline="") as f:
                body = f.read()
            try:
                body = ccm_send.clean_message(body)
            except ValueError:
                # A body that `enqueue` did not check (written into the
                # spool by hand or by an earlier version). Typing it would
                # press keys the sender never meant, and putting it back
                # would retry it every pass: retire it unsent, where
                # `ccm spool list` shows it, and deliver the rest.
                os.makedirs(os.path.join(pdir, "expired"), exist_ok=True)
                os.rename(os.path.join(pdir, name + _CLAIM),
                          os.path.join(pdir, "expired", name))
                claimed.remove(name)
                continue
            items.append((sender, queued, body))
        if not items:
            return False

        def compose():
            n = len(items)
            return "\n\n".join(
                _envelope(sender, queued, now, mark=f"{mark} {i}/{n}")
                + "\n\n" + body
                for i, (sender, queued, body) in enumerate(items, 1))
        # The held check reads the start of the prompt, and the input
        # box shows only the last rows of a tall one. So messages join
        # the oldest only while the whole prompt still fits; the rest
        # go back to pending for the next idle moment.
        box = ccm_send.composer_capacity(pane_id) if len(items) > 1 else None
        while len(items) > 1 and (
                box is None
                or ccm_send.body_rows(compose(), box[0]) > box[1]):
            src = os.path.join(pdir, claimed[-1])
            with _naming(pdir):
                os.rename(src + _CLAIM, src)
            claimed.pop()
            items.pop()
        text = compose()
        # The pane was chosen before the bodies were read; it must still
        # be in the settled window when the first key goes.
        if not ccm_send.pane_in_window(pane_id, project.window_id):
            put_back()
            return False
        os.makedirs(os.path.join(pdir, "held"), exist_ok=True)
        for name in claimed:
            path = os.path.join(pdir, name + _CLAIM)
            locked.append(open(path, "rb"))
            fcntl.flock(locked[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.rename(path, recorded(name))
            moved.add(name)
        ccm_send._send_keys(pane_id, "-X", "cancel", label="spool-pre-cancel")
        # A failure from here on does not say which keys arrived.
        typing = True
        ccm_send._type_body(pane_id, text.split("\n"), checked=True)
        ccm_send._send_keys(pane_id, "Enter", label="spool-submit",
                            checked=True)
        held = ccm_send.held_after_submit(pane_id, message=text, unread=True)
    except Exception:
        ccm_core.log_caught_exception("spool-deliver")
        if not typing:
            try:
                put_back()
            except OSError:
                ccm_core.log_caught_exception("spool-put-back")
            return False
        held = True
    # Held: the session shows the prompt as waiting for its user to
    # confirm (one it rewrote), or it is not known to have taken it.
    # Recording it as delivered would lose it while saying it arrived,
    # and putting it back in the queue would type it a second time:
    # once the user confirms the copy in the composer, the next pass
    # finds an empty composer and cannot tell that from a message never
    # delivered. So it stays in `held/`, where `ccm spool list` and
    # `ccm doctor` name it and the reader decides.
    if held:
        return False
    try:
        os.makedirs(os.path.join(pdir, "delivered"), exist_ok=True)
        for name in claimed:
            os.rename(recorded(name), os.path.join(pdir, "delivered", name))
    except OSError:
        ccm_core.log_caught_exception("spool-file")  # stays listed as held
    return True


_UNREAD = object()


registered_windows = ccm_core.registered_windows


resolve_window = ccm_core.resolve_window


def _still_registered(registry, name, project):
    """Whether `name` is still registered on exactly one window, that is
    `project`'s, and no other project has its queue directory."""
    windows = registry()
    return (windows is not None
            and windows.get(name, set()) == {project.window_id}
            and _own_queue(name, windows))


@_waiting_once()
def reconcile_spools(projects, registry=None, resolve=resolve_window):
    """One delivery pass over every project spool.

    Called from the `inject-status` full pass (periodic, under its
    flock) — the single delivery driver in v1. Runs BEFORE
    auto_exit_idle so a session with a pending message is used, not
    closed. Per project: expire first, then deliver the oldest waiting
    messages as one prompt (`_batch`, `_deliver`), and only to a
    project that currently reads IDLE.

    A queue names its project, not a window. With `registry` (called
    once a pass when some queue has messages, and once more for each
    queue about to be delivered: see `registered_windows`), a queue is
    delivered only when exactly one window is registered under its
    name, both when the pass reaches it and again under its lock just
    before typing, and to that window: the
    list's Project when it is that window, else `resolve(window_id,
    name)` (a second window of a directory, which the list shows
    once). A name on two windows, or none, holds its messages, and so
    does one whose directory is another name's too (`_sharing`), and so
    does a window whose detection failed this pass and again on its
    own. A queue that was empty when the pass reached it waits for
    the next pass.
    """
    here = root()
    try:
        entries = sorted(os.listdir(here))
    except FileNotFoundError:
        return  # nothing was ever queued in this server
    try:
        make_private(here)
    except OSError:
        ccm_core.log_caught_exception("spool-permissions")
    regular_pending = set(pending_counts())
    by_name = {}
    for p in projects:
        by_name.setdefault(p.name, p)
    now = time.time()
    windows = _UNREAD
    senders = _sender_projects(by_name)
    for entry in entries:
        pdir = os.path.join(here, entry)
        if not os.path.isdir(pdir):
            continue
        try:
            _requeue_interrupted(pdir)
        except OSError:
            ccm_core.log_caught_exception("spool-requeue")
        waiting = bool(_pending(pdir))
        if waiting:
            regular_pending.add(entry)
        project = by_name.get(entry)
        # Only a queue whose window was settled here is delivered this
        # pass; one that fills after this check waits for the next.
        settled = True
        if registry is not None:
            settled = waiting
            if settled:
                if windows is _UNREAD:
                    windows = registry()
                ids = (windows.get(entry, set()) if windows is not None
                       else set())
                if len(ids) != 1 or not _own_queue(entry, windows):
                    project = None
                else:
                    (window_id,) = ids
                    if (project is None or project.window_id != window_id
                            or project.detect_failed):
                        project = resolve(window_id, entry)
        elif project is not None and project.detect_failed:
            project = None
        state = _delivery_state(project)
        try:
            note_pass(pdir, state, now)
            fresh = _expire_and_prune(pdir, now, senders)
        except Exception:
            # Which ones are too old is not known, so none is delivered.
            ccm_core.log_caught_exception("spool-expire")
            continue
        if not fresh or not settled:
            continue
        if state != "IDLE":
            continue
        if not _acquire_lock(pdir):
            continue
        try:
            # Re-list inside the lock; the first pass's view may be
            # stale by the time the lock is taken.
            pending = [n for n in _pending(pdir) if n in fresh]
            if pending and (registry is None
                            or _still_registered(registry, entry, project)):
                _deliver(project, pdir, _batch(pdir, pending))
        finally:
            _release_lock(pdir)

    import ccm_sidekick_notify
    ccm_sidekick_notify.reconcile(projects, regular_pending)


# ─── ccm spool list / cancel ───

def _msg_age(now, queued_ts):
    minutes = int((now - queued_ts) // 60)
    if minutes < 60:
        return f"{minutes}m ago"
    return f"{minutes // 60}h{minutes % 60:02d}m ago"


def _preview(path, limit=60):
    try:
        with open(path, encoding="utf-8") as f:
            body = f.read()
    except (OSError, UnicodeError):
        return "(unreadable)"
    first = next((ln.strip() for ln in body.split("\n") if ln.strip()), "")
    if len(first) > limit:
        first = first[:limit] + "..."
    return first or "(empty)"


def _iter_project_dirs(only=None, within=None):
    try:
        within = within or root()
        entries = sorted(os.listdir(within))
    except OSError:
        return
    for entry in entries:
        if only is not None and entry != only:
            continue
        pdir = os.path.join(within, entry)
        if os.path.isdir(pdir):
            yield entry, pdir


def _cmd_list(rest):
    project = rest[0] if rest else None
    now = time.time()
    shown = 0
    for name, pdir in _iter_project_dirs(only=project):
        pending = _pending(pdir)
        claimed = _claimed(pdir)
        expired = _in_subdir(pdir, "expired")
        held = _in_subdir(pdir, "held")
        n_expired, n_held = len(expired), len(held)
        # A project whose queue is empty can still be the one holding
        # the record of a message that never arrived. Skipping it
        # because nothing is pending hides that record in the command
        # `ccm doctor` sends the reader to.
        if not pending and not claimed and not n_expired and not n_held:
            continue
        print(f"{name}:")
        for fname in pending:
            parsed = _parse_msg_name(fname)
            queued, _sender = parsed if parsed else (None, None)
            age = _msg_age(now, queued) if queued else "?"
            msg_id = fname[:-4]
            print(f"  {msg_id}  ({age})  {_preview(os.path.join(pdir, fname))}")
        for fname in claimed:
            print(f"  {fname[:-len('.msg' + _CLAIM)]}  (claimed for delivery; "
                  f"waits again if that fails)  "
                  f"{_preview(os.path.join(pdir, fname))}")
        for fname in held:
            msg_id = fname[:-4]
            print(f"  {msg_id}  (held)  "
                  f"{_preview(os.path.join(pdir, 'held', fname))}")
        if n_held:
            print(f"  ({n_held} last seen waiting in the session's input "
                  f"box, or typed (perhaps in part) without ccm seeing it "
                  f"taken. Compare it with the conversation and the input "
                  f"box there, send or clear what still waits, then `ccm spool clear-held {name}`. "
                  f"ccm does not retype or withdraw them.)")
        if n_expired:
            print(f"  ({n_expired} expired — never delivered)")
            for fname in expired:
                parsed = _parse_msg_name(fname)
                queued, sender = parsed if parsed else (None, "unknown")
                age = _msg_age(now, queued) if queued is not None else "unknown"
                path = os.path.abspath(os.path.join(pdir, "expired", fname))
                print(f"  {fname[:-4]}  (expired; from: {sender}; queued: {age})  "
                      f"{_preview(path)}")
                print(f"    Review full text: {shlex.join(['cat', '--', path])}")
                print("    If still needed, send as NEW: "
                      + shlex.join(['ccm', 'send', '--file', path, '--', name]))
            print("  After reviewing ALL expired records above: "
                  + shlex.join(['ccm', 'spool', 'clear-expired', name])
                  + " — deletes this project's expired records only; sends nothing.")
        shown += 1
    for name, directory in unreadable_records(only=project):
        print(f"{name}: records cannot be read, and may hold undelivered "
              f"messages: {os.path.abspath(directory)}")
        shown += 1
    if shown:
        return
    if project is not None:
        ccm_core.ccm_info(f"No queued messages for {project}.")
    else:
        ccm_core.ccm_info("No queued messages.")


def _cmd_cancel(rest):
    if not rest:
        ccm_core.ccm_die(_SPOOL_USAGE)
    target = rest[0]
    project = rest[1] if len(rest) > 1 else None

    if target == "--all":
        n = 0
        for name, pdir in _iter_project_dirs(only=project):
            for fname in _pending(pdir):
                try:
                    os.unlink(os.path.join(pdir, fname))
                    n += 1
                except OSError:
                    pass
        scope = project or "all projects"
        ccm_core.ccm_info(f"Cancelled {n} queued message(s) for {scope}.")
        return

    matches = []
    for name, pdir in _iter_project_dirs(only=project):
        path = os.path.join(pdir, target + ".msg")
        if os.path.isfile(path):
            matches.append((name, path))
    if not matches:
        ccm_core.ccm_die(
            f"No queued message with id {target}"
            + (f" for {project}." if project else ".")
            + "  `ccm spool list` shows live ids."
        )
    if len(matches) > 1:
        ccm_core.ccm_die(
            f"Id {target} exists in several projects "
            f"({', '.join(n for n, _ in matches)}) — repeat with the "
            "project name: `ccm spool cancel <id> <project>`."
        )
    name, path = matches[0]
    try:
        os.unlink(path)
    except OSError as e:
        ccm_core.ccm_die(f"Failed to cancel {target}: {e}")
    ccm_core.ccm_info(f"Cancelled {target} ({name}).")


def _cmd_clear_expired(rest):
    """Drop the records of messages that expired undelivered.

    They are kept as evidence and warned about until they age out;
    this is how the reader says "seen". A warning that cannot be
    answered is one the reader learns to scroll past — the same reason
    `ccm errors` has `--clear`. Deleting the evidence is the
    acknowledgement; nothing else is affected, since a queued message
    lives elsewhere.
    """
    project = rest[0] if rest else None
    removed = 0
    for name, pdir in _iter_project_dirs(only=project):
        edir = os.path.join(pdir, "expired")
        try:
            names = os.listdir(edir)
        except OSError:
            continue
        for n in names:
            if not n.endswith(".msg"):
                continue
            try:
                os.unlink(os.path.join(edir, n))
            except OSError:
                continue
            if n + HANDED_BACK not in names:
                removed += 1
            for suffix in (HANDBACK, HANDED_BACK):
                try:
                    os.unlink(os.path.join(edir, n + suffix))
                except OSError:
                    pass
    if removed:
        ccm_core.ccm_info(
            f"Cleared {removed} expired message record(s)."
            + (f" ({project})" if project else ""))
    else:
        ccm_core.ccm_info("No expired message records to clear.")


def _cmd_clear_held(rest):
    """Drop the records of messages a session was holding.

    ccm cannot see how one ended: whether its user pressed Enter on
    the copy in the composer or cleared it away, the composer is
    empty afterwards either way — which is why these are not queued
    again. The record says "this was last seen waiting"; saying
    "dealt with" is the reader's to do, and this is where they say
    it. Nothing is sent, withdrawn or typed here.
    """
    project = rest[0] if rest else None
    removed = 0
    for name, pdir in _iter_project_dirs(only=project):
        hdir = os.path.join(pdir, "held")
        for n in _in_subdir(pdir, "held"):
            path = os.path.join(hdir, n)
            try:
                settled = _lock_settled(path)
                if settled is None:
                    continue
                with settled:
                    os.unlink(path)
                removed += 1
            except OSError:
                pass
    if removed:
        ccm_core.ccm_info(f"Cleared {removed} held message record(s).")
    else:
        ccm_core.ccm_info("No held message records to clear.")


def attention_records():
    """Read-only, stable keys for the records that need a decision."""
    records = []
    now = time.time()
    for project, pdir in _iter_project_dirs():
        if os.path.islink(pdir):
            continue
        for kind in ("expired", "held"):
            for filename in _in_subdir(pdir, kind):
                parsed = _parse_msg_name(filename)
                if parsed is None:
                    continue
                queued, sender = parsed
                records.append({"project": project, "kind": kind,
                                "id": filename[:-4], "sender": sender,
                                "age": _msg_age(now, queued),
                                "preview": _preview(os.path.join(pdir, kind, filename))})
    import ccm_sidekick_notify
    return records + ccm_sidekick_notify.attention_records()


def record_actions(kind):
    """UI affordances only; record operations re-read and validate the target."""
    if kind == "expired":
        return ("read", "discard", "open", "resend")
    if kind == "held":
        return ("read", "discard", "open")
    if kind.startswith("notice-"):
        import ccm_sidekick_notify
        return ccm_sidekick_notify.record_actions(kind)
    return ()


def _record_path(kind, msg_id, project):
    if (kind not in ("expired", "held")
            or any(not value or value in (".", "..")
                   or os.path.basename(value) != value
                   for value in (msg_id, project))
            or _parse_msg_name(msg_id + ".msg") is None):
        ccm_core.ccm_die("Invalid spool record.")
    pdir = _project_dir(project)
    path = os.path.join(pdir, kind, msg_id + ".msg")
    if any(os.path.islink(p) for p in (pdir, os.path.dirname(path), path)):
        ccm_core.ccm_die("Refusing a linked spool record.")
    try:
        other = spelled_otherwise(project)
    except OSError as e:
        ccm_core.ccm_die(f"Cannot read spool record: {e}")
    if other is not None:
        ccm_core.ccm_die(f"{project} has no such record; {other} has its directory.")
    return path


def read_record(kind, msg_id, project):
    if kind.startswith("notice-"):
        import ccm_sidekick_notify
        return ccm_sidekick_notify.read_record(kind, msg_id, project)
    path = _record_path(kind, msg_id, project)
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeError) as e:
        ccm_core.ccm_die(f"Cannot read spool record: {e}")


def _cmd_record(action, rest):
    yes = "--yes" in rest or "-y" in rest
    start = "--start" in rest
    args = [arg for arg in rest if arg not in ("--yes", "-y", "--start")]
    if len(args) != 3 or (start and action != "resend"):
        ccm_core.ccm_die(_SPOOL_USAGE)
    kind, msg_id, project = args
    if kind.startswith("notice-"):
        import ccm_sidekick_notify
        return ccm_sidekick_notify.record_action(action, kind, msg_id, project, yes)
    path = _record_path(kind, msg_id, project)
    if action == "resend" and kind != "expired":
        ccm_core.ccm_die("Held records cannot be resent; inspect the target input box.")
    if not os.path.isfile(path):
        ccm_core.ccm_die("No such spool record.")
    if action == "show":
        print(read_record(kind, msg_id, project))
        return
    if not yes:
        import sys
        if not sys.stdin.isatty():
            ccm_core.ccm_die("Confirmation required; review the record and pass --yes.")
        verb = "Start Claude if needed and resend" if start else action.capitalize()
        try:
            confirmed = input(f"{verb} {kind} record {msg_id} for {project}? [y/N] ")
        except EOFError:
            confirmed = ""
        if confirmed.lower() != "y":
            ccm_core.ccm_die("Cancelled; record kept.")
    pdir = _project_dir(project)
    if not _acquire_lock(pdir):
        ccm_core.ccm_die("Spool is busy; record kept. Retry later.")
    settled = None
    try:
        if kind == "held":
            settled = _lock_settled(path)
            if settled is None:
                ccm_core.ccm_die("This message is being typed; record kept. Retry later.")
        body = read_record(kind, msg_id, project)
        before = os.stat(path)
        if action == "resend":
            # --now makes every deferred delivery an error. A normal
            # return means the shared send acceptance check passed.
            send_args = ["--now", "--yes", "--file", path]
            if start:
                send_args.append("--start")
            ccm_send.cmd_send(send_args + ["--", project])
        # Do not remove a replacement created while the send waited.
        after = os.stat(path)
        if ((before.st_ino, before.st_mtime_ns, before.st_size)
                != (after.st_ino, after.st_mtime_ns, after.st_size)
                or read_record(kind, msg_id, project) != body):
            ccm_core.ccm_die("Record changed; kept for review.")
        os.unlink(path)
    except OSError as e:
        ccm_core.ccm_die(f"Could not finish {action}: {e}. Review the record before retrying.")
    finally:
        if settled:
            settled.close()
        _release_lock(pdir)
    ccm_core.ccm_info(f"{'Resent and cleared' if action == 'resend' else 'Discarded'} {msg_id} ({project}).")


def cmd_spool(args):
    """Inspect and withdraw queued (store-and-forward) messages.

    Usage:
      ccm spool list [project]          Inspect pending, held and expired messages
      ccm spool cancel <id> [project]   Withdraw one
      ccm spool cancel --all [project]  Withdraw all
      ccm spool clear-expired [project] Acknowledge the undelivered
      ccm spool clear-held [project]    Acknowledge the held
    """
    if not args or args[0] in ("-h", "--help"):
        print(_SPOOL_USAGE)
        return
    sub, rest = args[0], args[1:]
    try:
        root()
    except OSError as exc:
        ccm_core.ccm_die(f"The queues of this tmux server cannot be found: {exc}. "
                         "Nothing was changed; run this inside tmux.")
    if sub in ("show", "discard", "resend"):
        _cmd_record(sub, rest)
    elif sub == "list":
        _cmd_list(rest)
    elif sub == "cancel":
        _cmd_cancel(rest)
    elif sub == "clear-expired":
        _cmd_clear_expired(rest)
    elif sub == "clear-held":
        _cmd_clear_held(rest)
    else:
        ccm_core.ccm_die(_SPOOL_USAGE)
