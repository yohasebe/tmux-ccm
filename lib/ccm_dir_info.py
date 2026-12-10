"""Git branch and listening ports of each project directory.

The values live in one small cache file per directory, which the
project list reads. A detached pass rewrites them, so no reader waits
on git or lsof."""

import fcntl
import os
import subprocess
import sys
import time

from ccm_constants import (
    CACHE_TTL,
    CCM_GIT_CACHE_DIR,
    CCM_PORT_CACHE_DIR,
    CCM_TMP_DIR,
)

_TIMEOUT = 5
# Ports from here up are the ones a system hands out for a moment's
# use (IANA's dynamic range); agent CLIs open several each. A server
# someone means to reach listens below.
_DYNAMIC_PORTS = 49152
_GIT_PINS = frozenset((
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE", "GIT_PREFIX"))


def _run(argv, env=None):
    """The command's stdout, or "" when it is missing, fails to start
    or takes too long."""
    try:
        done = subprocess.run(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=env, timeout=_TIMEOUT,
            check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.decode("utf-8", "replace")


def git_branch(directory):
    """`main`, `main*` with uncommitted changes to tracked files, or ""
    outside a repository and on a detached HEAD."""
    # A variable that pins the repository, work tree or index would
    # answer for another directory; the rest (search ceilings, config
    # choices) stay the user's. Without optional locks git does not
    # rewrite the index, so this read cannot hold up a git command the
    # user is running.
    env = {k: v for k, v in os.environ.items() if k not in _GIT_PINS}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    out = _run(["git", "-C", directory, "status", "--porcelain=v2",
                "--branch", "--untracked-files=no"], env=env)
    branch = ""
    dirty = False
    for line in out.splitlines():
        if line.startswith("# branch.head "):
            branch = line[len("# branch.head "):].strip()
        elif line and not line.startswith("#"):
            dirty = True
    if not branch or branch == "(detached)":
        return ""
    return branch + "*" if dirty else branch


def _lsof_fields(out):
    """`{pid: [value, …]}` from `lsof -F pn` output."""
    fields = {}
    pid = None
    for line in out.splitlines():
        if line.startswith("p"):
            pid = line[1:]
        elif line.startswith("n") and pid:
            fields.setdefault(pid, []).append(line[1:])
    return fields


def listening_ports(directories):
    """`{directory: "3000,8080"}` for the TCP ports that processes
    working under each directory listen on, dynamic ports left out. A
    process counts for the deepest directory that holds its working
    directory."""
    result = {d: "" for d in directories}
    listeners = _lsof_fields(
        _run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-F", "pn"]))
    if not listeners or not directories:
        return result
    cwds = _lsof_fields(_run(
        ["lsof", "-a", "-d", "cwd", "-p", ",".join(sorted(listeners)),
         "-F", "pn"]))
    by_depth = sorted(directories, key=len, reverse=True)
    found = {d: set() for d in directories}
    for pid, names in listeners.items():
        cwd = (cwds.get(pid) or [""])[0]
        owner = next((d for d in by_depth
                      if cwd == d or cwd.startswith(d.rstrip("/") + "/")),
                     None)
        if owner is None:
            continue
        for name in names:
            port = name.rsplit(":", 1)[-1]
            if port.isdigit() and int(port) < _DYNAMIC_PORTS:
                found[owner].add(int(port))
    for d, ports in found.items():
        result[d] = ",".join(str(p) for p in sorted(ports))
    return result


def _write(cache_dir, key, value):
    path = os.path.join(cache_dir, key)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(value)
        os.replace(tmp, path)
    except OSError:
        pass


def refresh(directories):
    """Rewrite the branch and port files of these directories. False
    when another refresh is still running: that one finishes alone."""
    import ccm_core
    try:
        lock = open(os.path.join(CCM_TMP_DIR, "dir-info.lock"), "w",
                    encoding="utf-8")
    except OSError:
        return False
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        _refresh(directories, ccm_core)
    return True


def _refresh(directories, ccm_core):
    dirs = {}
    for d in directories:
        real = ccm_core.canonical_dir(d)
        if os.path.isdir(real):
            dirs[real] = ccm_core.md5_hash(real)
    ports = listening_ports(list(dirs))
    for real, key in dirs.items():
        _write(CCM_GIT_CACHE_DIR, key, git_branch(real))
        _write(CCM_PORT_CACHE_DIR, key, ports[real])


def _spawn(directories):
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), *directories],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True)


def refresh_in_background(directories):
    """Start a detached refresh, at most once per `CACHE_TTL`."""
    directories = sorted({d for d in directories if d})
    if not directories:
        return
    marker = os.path.join(CCM_TMP_DIR, "dir-info-time")
    try:
        if time.time() - os.path.getmtime(marker) < CACHE_TTL:
            return
    except OSError:
        pass
    try:
        with open(marker, "w", encoding="utf-8"):
            pass
        _spawn(directories)
    except OSError:
        pass


if __name__ == "__main__":
    refresh(sys.argv[1:])
