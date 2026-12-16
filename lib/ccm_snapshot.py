"""Project-state persistence: save / load / list / delete snapshots.

A snapshot is a JSON manifest at
`$CCM_SNAPSHOT_DIR/<name>.json` recording every ccm-tagged tmux
window and its observed pane layout (v2). The `_autosave` snapshot
written by `cmd_snapshot_save("_autosave", quiet=True)` is the
restore point for `ccm start _autosave`; lifecycle commands
trigger it via `ccm_commands._autosave_trigger`.

Names are sanitized through `_sanitize_snapshot_name` to prevent
path traversal — the only legal forms are basename strings without
`..` components. The classic safety story for any user-supplied
filename hitting `os.path.join`.
"""

import glob
import json
import os

import ccm_core  # late-bound for tmux_cmd / ccm_die / fzf_select / etc.
import ccm_render
import ccm_owner as owner
import ccm_snapshot_store as store
import ccm_restore


def _sanitize_snapshot_name(name):
    """Sanitize a snapshot name to prevent path traversal. Strips
    path components and leading/trailing dots; aborts on empty
    result. The only legal forms are basename strings."""
    name = os.path.basename(name)
    name = name.strip(".")
    if not name:
        ccm_core.ccm_die(
            "Invalid snapshot name (alphanumerics / hyphens / underscores "
            "only; no path components)"
        )
    return name


def _autosave_standing():
    """(this tmux server, its standing), refusing one that may not change
    `_autosave` even when asked. Caller holds `store.locked()`."""
    me = owner.current()
    standing = owner.standing(me)
    if not owner.may_take(standing, asked=True):
        raise store.SnapshotError(f"_autosave is unchanged: {owner.REASONS[standing]}")
    return me, standing


def _refuse_autosave_variant(name):
    """Stop on `_autosave` in another letter case, unless the volume
    tells the two apart: there it may be a snapshot of its own."""
    if name == "_autosave" or name.casefold() != "_autosave":
        return
    try:
        separate = not os.path.samefile(store.directory() / f"{name}.json",
                                        store.directory() / "_autosave.json")
    except FileNotFoundError:
        separate = True  # at most one of them exists
    except OSError as exc:
        raise store.SnapshotError(f"Cannot tell {name} from _autosave ({exc}); nothing was changed")
    if not separate:
        raise store.SnapshotError(f"{name} is _autosave on this volume; use that name")


def cmd_snapshot_save(name="", quiet=False):
    """Capture under the same lock used by prepare, cancel and recovery."""
    if not name:
        try:
            name = input("Snapshot name: ").strip()
        except (EOFError, KeyboardInterrupt):
            return
    return save_outcome(name, quiet) == "saved"


def save_outcome(name, quiet=True, asked=None):
    """Save `name` and say how it ended: "saved", "unchanged" (already
    held the same content), "protected" (a sealed `_autosave` was left
    as it is), "paused" (a restore is incomplete, nothing was read),
    "elsewhere" (`_autosave` belongs to another tmux server, see
    ccm_owner) or "empty" (there was no project to save). `asked` (by
    default, unless `quiet`): the user asked for this save."""
    name = _sanitize_snapshot_name(name)
    if name != "_autosave" and name.casefold() == "_autosave":
        reason = "Invalid snapshot name: it differs from _autosave only in letter case"
        if quiet:
            raise store.SnapshotError(reason)
        ccm_core.ccm_die(reason)
    # A background autosave during a restore would only wait for the
    # restore's writer lock to learn it may not save; say so at once. The
    # check under the lock below still decides.
    if quiet and ccm_restore.paused() and ccm_restore.blocks(owner.current()):
        return "paused"
    try:
        with store.locked():
            return _save_locked(name, quiet, asked=not quiet if asked is None else asked)
    except (store.SnapshotError, OSError, ValueError) as exc:
        if quiet:
            raise
        ccm_core.ccm_die(str(exc))


def _save_locked(name, quiet, seen=None, asked=False):
    """`save_outcome` for a caller that holds `store.locked()`. With
    `seen` (a list), the windows that were read are added to it."""
    autosave = name == "_autosave"
    leftover = ccm_restore.paused()
    me = owner.current() if autosave or leftover else None
    if leftover and ccm_restore.blocks(me):
        if not quiet:
            ccm_core.ccm_warn("Restore incomplete; retry the same snapshot before saving")
        return "paused"
    if autosave:
        # Before the protection below: that of another server's
        # checkpoint says nothing about the windows here.
        standing = owner.standing(me)
        if not owner.may_take(standing, asked):
            if not quiet:
                raise store.SnapshotError(f"Not saved: {owner.REASONS[standing]}")
            return "elsewhere"
        if store.sealed(store.read(store.directory() / "_autosave.json")):
            if not quiet:
                ccm_core.ccm_info("Snapshot protected: _autosave; use ccm prepare-logout --cancel to unseal")
            return "protected"
    try:
        data = store.collect(name, seen=seen)
    except store.EmptySnapshot:
        if quiet:
            return "empty"
        raise
    changed = store.write(name, data)
    if autosave:
        _taken(me, standing)
    if not quiet:
        ccm_core.ccm_info(f"Snapshot {'saved' if changed else 'unchanged'}: {name}")
    return "saved" if changed else "unchanged"


def _taken(me, standing):
    """After this server wrote `_autosave`: record it as the owner, and
    drop the record of a restore that no longer holds saving back."""
    owner.take(me, standing)
    ccm_restore.forget()


def autosave_and(then):
    """Save `_autosave`, then run `then(outcome, windows)` under the
    same hold on the snapshot lock, which keeps out other saves and v2
    restores meanwhile. `windows` is the (window id, project) of each
    window the snapshot was checked against. The outcome is one of
    `save_outcome`'s, or "outdated": the sealed checkpoint does not
    describe the project windows as they are now (a window added or
    changed since `ccm prepare-logout` would not come back)."""
    with store.locked():
        windows = []
        outcome = _save_locked("_autosave", True, windows)
        if outcome == "protected":
            old = store.read(store.directory() / "_autosave.json")
            try:
                now = store.collect("_autosave", sealed=True, seen=windows)
            except store.SnapshotError:
                now = None
            if now is None or old["projects"] != now["projects"]:
                outcome = "outdated"
        return then(outcome, windows)


def _confirmation():
    """Read a short terminal answer; Escape cancels without requiring Enter."""
    import sys
    import termios
    import tty
    fd = sys.stdin.fileno()
    previous = termios.tcgetattr(fd)
    answer = bytearray()
    try:
        tty.setraw(fd)
        print("Save anyway? [y/N] ", end="", flush=True)
        while True:
            char = os.read(fd, 1)
            if char in (b'', b'\x1b', b'\x03', b'\x04'):
                return ''
            if char in (b'\r', b'\n'):
                return answer.decode('ascii', errors='replace')
            if char in (b'\x7f', b'\x08'):
                if answer:
                    answer.pop()
                    print('\b \b', end='', flush=True)
            elif len(answer) < 32:
                answer.extend(char)
                print(char.decode('ascii', errors='replace'), end='', flush=True)
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, previous)
        print()


def cmd_prepare_logout(args):
    """Save and seal a checkpoint, or explicitly release its protection."""
    import argparse
    import sys
    parser = argparse.ArgumentParser(prog="ccm prepare-logout")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--cancel", action="store_true", help="Unseal without deleting the checkpoint")
    group.add_argument("-y", "--yes", action="store_true", help="Save even when projects are PERMIT or BUSY")
    opts = parser.parse_args(args)
    try:
        with store.locked():
            me, standing = _autosave_standing()
            if ccm_restore.blocks(me):
                raise store.SnapshotError("Restore incomplete; retry the same snapshot before preparing or unsealing")
            path = store.directory() / "_autosave.json"
            if opts.cancel:
                data = store.read(path)
                if not data:
                    raise store.SnapshotError("No _autosave checkpoint to unseal")
                if store.sealed(data):
                    data['checkpoint']['sealed'] = False
                    store.write("_autosave", data, backup=False)
                ccm_core.ccm_info("Snapshot protection released: _autosave (checkpoint retained)")
                return
            data = store.collect("_autosave", sealed=True)
            interrupted = data['checkpoint']['interrupted']
            if interrupted:
                for project in interrupted:
                    print(f"{project['name']}: {project['state']}")
                if not opts.yes:
                    if not sys.stdin.isatty():
                        raise store.SnapshotError("PERMIT/BUSY projects: non-interactive save refused; use -y to save anyway")
                    try:
                        answer = _confirmation().strip().lower()
                    except (EOFError, KeyboardInterrupt):
                        answer = ''
                    if answer != 'y':
                        raise store.SnapshotError("Save cancelled; checkpoint unchanged")
                    fresh = store.collect("_autosave", sealed=True)
                    if store.comparable(fresh) != store.comparable(data):
                        raise store.SnapshotError("Projects changed during confirmation; checkpoint unchanged, retry")
                    data = fresh
            store.write("_autosave", data)
            _taken(me, standing)
        ccm_core.ccm_info("Checkpoint saved and protected: _autosave (windows and agents are still running)")
    except (store.SnapshotError, OSError, ValueError) as exc:
        ccm_core.ccm_die(str(exc))


def cmd_finish_restore(args):
    """Keep what an incomplete restore restored and resume autosave."""
    import argparse
    import sys
    parser = argparse.ArgumentParser(prog="ccm finish-restore")
    parser.add_argument("-y", "--yes", action="store_true", help="Do not ask for confirmation")
    opts = parser.parse_args(args)

    def confirm(plan):
        source, dropped, archive = plan['source'], plan['dropped'], plan['archive']
        if archive:
            print(f"Checkpoint {source}: {len(dropped)} project(s) will no longer be restored from it:")
        else:
            print(f"This restore of snapshot {source} ends without {len(dropped)} project(s):")
        for name in dropped:
            print(f"  {name}")
        if archive:
            print(f"The full checkpoint is kept as {archive}; restore it later with: ccm start {archive}")
        else:
            print(f"Snapshot {source} itself is unchanged; loading it again restores all its projects.")
        print("Windows held back keep running as plain tmux windows, outside ccm.")
        if opts.yes:
            return True
        if not sys.stdin.isatty():
            raise store.SnapshotError("Non-interactive finish refused; use -y to confirm")
        try:
            return _confirmation().strip().lower() == 'y'
        except (EOFError, KeyboardInterrupt):
            return False

    try:
        result = ccm_restore.finish(confirm)
    except (store.SnapshotError, OSError, ValueError) as exc:
        ccm_core.ccm_die(str(exc))
    for line in result.get('fixed', ()):
        ccm_core.ccm_warn(line)
    done = f"Restore finished without {len(result['dropped'])} project(s)"
    if result['autosave'] == 'elsewhere':
        ccm_core.ccm_info(f"{done}. _autosave is unchanged: this tmux server is not the one that saves it")
    elif result['autosave'] == 'sealed':
        ccm_core.ccm_info(f"{done}. Autosave stays paused: _autosave is protected for logout; "
                          "release it with ccm prepare-logout --cancel")
    elif result['source'] == '_autosave' and result['autosave'] == 'absent':
        ccm_core.ccm_info(f"{done}. No project is in use, so _autosave was removed (kept as "
                          f"{result['archive']}); autosave starts again once a project is open")
    elif result['source'] == '_autosave':
        ccm_core.ccm_info(f"{done}. _autosave now holds the projects in use; autosave resumes")
    else:
        ccm_core.ccm_info(f"{done}. Snapshot {result['source']} is unchanged; autosave resumes")


def snapshot_diagnostics():
    """Read only: doctor must not recover, create files or acquire a write lock."""
    rows = []
    try:
        me = owner.current()
        if ccm_restore.blocks(me):
            rows.append((True, 'restore incomplete; retry the same snapshot load, or ccm finish-restore, '
                               'to resume autosave'))
        if (store.directory() / '.snapshot-transaction').exists():
            rows.append((True, "snapshot transaction pending; next snapshot write will recover it"))
        data = store.read(store.directory() / '_autosave.json')
        if data:
            meta = data['checkpoint'] if data['version'] == 2 else {}
            rows.append((False, f"_autosave v{data['version']}: "
                         f"{'sealed' if store.sealed(data) else 'unsealed'}, {data.get('created', '?')}"))
            for p in meta.get('interrupted', []):
                rows.append((False, f"interrupted at save: {p['name']} ({p['state']})"))
        if store.read(store.directory() / '_autosave.prev'):
            rows.append((False, "previous checkpoint available: _autosave.prev"))
        standing = owner.standing(me)
        if not owner.may_take(standing):
            rows.append((True, f"not autosaved from this tmux server: {owner.REASONS[standing]}"))
    except (store.SnapshotError, OSError, ValueError) as exc:
        rows.append((True, str(exc)))
    return rows


def cmd_snapshot_load(name="", startup=False):
    """Restore a snapshot. Empty `name` opens an fzf picker over
    the existing snapshots. `startup`: see `ccm_restore.load`."""
    ccm_core.init_dirs()
    if not name:
        files = sorted(glob.glob(os.path.join(ccm_core.CCM_SNAPSHOT_DIR, "*.json")))
        if not files:
            ccm_core.ccm_die("No snapshots found")
        items = [os.path.splitext(os.path.basename(f))[0] for f in files]
        name = ccm_core.fzf_select(items, "Select snapshot: ")
        if not name:
            return

    name = _sanitize_snapshot_name(name)
    try:
        _refuse_autosave_variant(name)
    except store.SnapshotError as exc:
        ccm_core.ccm_die(str(exc))
    file_path = os.path.join(ccm_core.CCM_SNAPSHOT_DIR, f"{name}.json")
    # Open directly rather than exists-then-open: the file can vanish
    # between the two calls (concurrent delete, a sync client), and a
    # malformed snapshot (truncated write, hand-edit) must die with a
    # message instead of a traceback.
    try:
        with open(file_path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        ccm_core.ccm_die(f"Snapshot not found: {name}")
    except (json.JSONDecodeError, OSError) as e:
        ccm_core.ccm_die(f"Snapshot unreadable: {name} ({e})")

    # json.load accepts a top-level array / scalar / null without
    # raising, so a hand-edited or truncated snapshot can parse to a
    # non-dict. Guard before `.get` or it crashes with AttributeError
    # instead of the readable die this function promises.
    if not isinstance(data, dict):
        ccm_core.ccm_die(f"Snapshot malformed: {name} (top level is not an object)")

    try:
        store.validate(data)
    except store.SnapshotError as exc:
        ccm_core.ccm_die(str(exc))
    if data['version'] == 2:
        return ccm_restore.load(name, startup)
    try:
        # Both locks until the last window is open: a save in between
        # would hold only the windows opened so far.
        with ccm_restore.exclusive(name), store.locked():
            if store.read(store.directory() / f"{name}.json") != data:
                raise store.SnapshotError(f"Snapshot {name} changed while waiting to load it; retry")
            _load_v1(name, data, startup)
    except (store.SnapshotError, OSError, ValueError) as exc:
        ccm_core.ccm_die(str(exc))


def _load_v1(name, data, startup):
    """Open the projects of a v1 snapshot. Caller holds the run lock and
    `store.locked()`."""
    # Deferred to avoid the circular `ccm_snapshot ↔ ccm_commands`
    # dep (this creates project windows; cmd_add
    # triggers _autosave_trigger which calls back into snapshot
    # save).
    from ccm_commands import cmd_add

    if startup:
        refused = ccm_restore.startup_refusal(owner.standing(owner.current()))
        if refused is not None:
            if refused:
                print(f"Auto-restore skipped: {refused}")
            return
    if ccm_restore.blocks(owner.current()):
        ccm_core.ccm_die('Restore incomplete; finish the same v2 snapshot before loading another snapshot')

    snap_projects = data.get("projects", [])
    if not isinstance(snap_projects, list):
        ccm_core.ccm_die(f"Snapshot malformed: {name} (projects is not a list)")
    print(f"Loading snapshot: {name} ({len(snap_projects)} projects)")

    session = ccm_core.require_session()
    for proj in snap_projects:
        if not isinstance(proj, dict):
            ccm_core.ccm_warn(f"Skipping malformed snapshot entry: {proj!r}")
            continue
        proj_name = proj.get("name", "")
        proj_dir = proj.get("dir", "")
        if not proj_name or proj_name == "null":
            continue
        if not proj_dir or proj_dir == "null":
            continue
        proj_dir = os.path.expanduser(proj_dir)
        try:
            proj_dir = os.path.realpath(proj_dir)
        except OSError:
            pass

        if ccm_core.project_exists(session, proj_name):
            ccm_core.ccm_warn(
                f"Project window already exists, skipping: {proj_name}"
            )
            continue
        if not os.path.isdir(proj_dir):
            ccm_core.ccm_warn(
                f"Directory not found, skipping: {proj_name} ({proj_dir})"
            )
            continue

        # Don't auto-start Claude on restore — saves resources.
        cmd_add(proj_dir, proj_name, start_claude=False, _loading=True)

    # Save autosave after all projects loaded. The user asked for them
    # here, so this server also takes over an _autosave its owner left.
    try:
        if _save_locked("_autosave", quiet=True, asked=True) == "elsewhere":
            ccm_core.ccm_warn("Windows restored here are not autosaved: "
                              + owner.REASONS[owner.standing(owner.current())])
    except Exception:
        ccm_core.ccm_warn("Failed to save autosave snapshot after load")

    ccm_core.ccm_info(f"Snapshot loaded: {name}")


def cmd_auto_restore():
    """Restore `_autosave` as a tmux server starts (`@ccm-auto-restore`).

    Does nothing when this server already has project windows, or when
    `_autosave` belongs to another server; the reason for the latter is
    printed. ccm.tmux appends the output to a log, which a restore that
    goes ahead starts afresh."""
    import sys
    import time
    ccm_core.init_dirs()
    try:
        reason = ccm_restore.startup_refusal(owner.standing(owner.current()))
    except store.SnapshotError as exc:
        ccm_core.ccm_die(f"Auto-restore skipped: {exc}")
    if reason is not None:
        if reason:
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} Auto-restore skipped: {reason}")
        return
    try:
        os.ftruncate(sys.stdout.fileno(), 0)
    except (OSError, ValueError):
        pass  # a terminal or a pipe
    cmd_snapshot_load("_autosave", startup=True)


def cmd_snapshot_list():
    """Print a table of available snapshots: `NAME / CREATED /
    PROJECTS-COUNT`."""
    ccm_core.init_dirs()
    files = sorted(glob.glob(os.path.join(ccm_core.CCM_SNAPSHOT_DIR, "*.json")))
    if not files:
        print("No snapshots.")
        return

    # The file name is the name `ccm start` and `snapshot delete` take.
    names = [os.path.splitext(os.path.basename(fp))[0] for fp in files]
    width = max([20] + [ccm_render.display_width(n) for n in names])
    print(f"{ccm_core._C_BOLD}{'NAME':<{width}} {'CREATED':<24} "
          f"{'PROJECTS'}{ccm_core._C_RESET}")
    print(f"{'----':<{width}} {'-------':<24} {'--------'}")

    for fp, name in zip(files, names):
        try:
            with open(fp, encoding="utf-8") as f:
                data = json.load(f)
            created = data.get("created", "-")
            count = len(data.get("projects", []))
            print(
                f"{ccm_render.pad_to_width(name, width)} "
                f"{ccm_render.pad_to_width(created, 24)} {count}"
            )
        except (json.JSONDecodeError, OSError):
            pass


def cmd_snapshot_delete(name=""):
    """Delete a snapshot. Empty `name` opens an fzf picker."""
    ccm_core.init_dirs()
    if not name:
        files = sorted(glob.glob(os.path.join(ccm_core.CCM_SNAPSHOT_DIR, "*.json")))
        if not files:
            ccm_core.ccm_die("No snapshots found")
        items = [os.path.splitext(os.path.basename(f))[0] for f in files]
        name = ccm_core.fzf_select(items, "Delete snapshot: ")
        if not name:
            return

    name = _sanitize_snapshot_name(name)
    file_path = os.path.join(ccm_core.CCM_SNAPSHOT_DIR, f"{name}.json")
    try:
        with store.locked():
            _refuse_autosave_variant(name)
            if name == "_autosave":
                _autosave_standing()
            if ccm_restore.paused() and ccm_restore.blocks(owner.current()):
                raise store.SnapshotError("Restore incomplete; retry the same snapshot before deleting")
            if name == "_autosave" and store.sealed(store.read(store.directory() / f"{name}.json")):
                raise store.SnapshotError("Snapshot protected; run ccm prepare-logout --cancel before deleting")
            os.unlink(file_path)
            # Without its snapshot, what another server left of a restore
            # cannot be continued by anyone.
            ccm_restore.forget(name)
    except (OSError, store.SnapshotError) as exc:
        ccm_core.ccm_die(str(exc))
    ccm_core.ccm_info(f"Snapshot deleted: {name}")
