"""Git branch and listening ports of a project directory."""

import os
import subprocess
import time
from types import SimpleNamespace

import pytest

import ccm_core
import ccm_dir_info


def _answers(table):
    """A `subprocess.run` that answers by the command's first word."""
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        out = table.get(argv[0], "")
        if isinstance(out, BaseException):
            raise out
        if callable(out):
            out = out(argv)
        return SimpleNamespace(stdout=out.encode("utf-8"))
    run.calls = calls
    return run


@pytest.mark.parametrize("out,expected", [
    ("refs/heads/main\n", "main"),
    ("refs/heads/feature/login\n", "feature/login"),
    # A branch whose own name starts with `heads/`.
    ("refs/heads/heads/main\n", "heads/main"),
    ("refs/remotes/origin/main\n", ""),
    ("", ""),
])
def test_git_branch(monkeypatch, out, expected):
    monkeypatch.setattr(subprocess, "run", _answers({"git": out}))
    assert ccm_dir_info.git_branch("proj") == expected


def test_git_branch_reads_only_head(monkeypatch):
    # `status` and `diff` examine tracked files, which can run a file
    # monitor or a content filter the repository's config names. The
    # full ref name is asked for: the short one is `heads/main` when a
    # tag is also named `main`.
    run = _answers({"git": "refs/heads/main\n"})
    monkeypatch.setattr(subprocess, "run", run)
    ccm_dir_info.git_branch("proj")
    assert [argv for argv, _ in run.calls] == [
        ["git", "-C", "proj", "symbolic-ref", "--quiet", "HEAD"]]


def test_git_branch_ignores_a_repository_pinned_by_the_environment(monkeypatch):
    run = _answers({"git": "refs/heads/main\n"})
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("GIT_DIR", "elsewhere/.git")
    monkeypatch.setenv("GIT_WORK_TREE", "elsewhere")
    monkeypatch.setenv("GIT_INDEX_FILE", "elsewhere/index")
    ccm_dir_info.git_branch("proj")
    env = run.calls[0][1]["env"]
    assert not {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"} & set(env)


def test_git_branch_keeps_the_search_and_config_bounds(monkeypatch):
    run = _answers({"git": "refs/heads/main\n"})
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", "above")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "chosen.config")
    ccm_dir_info.git_branch("proj")
    env = run.calls[0][1]["env"]
    assert env["GIT_CEILING_DIRECTORIES"] == "above"
    assert env["GIT_CONFIG_GLOBAL"] == "chosen.config"


@pytest.mark.parametrize("failure", [
    FileNotFoundError("git"),
    subprocess.TimeoutExpired("git", 5),
])
def test_git_branch_is_empty_when_git_cannot_answer(monkeypatch, failure):
    monkeypatch.setattr(subprocess, "run", _answers({"git": failure}))
    assert ccm_dir_info.git_branch("proj") == ""


def _lsof(listeners, cwds):
    def answer(argv):
        return cwds if "cwd" in argv else listeners
    return answer


def test_listening_ports_go_to_the_deepest_directory(monkeypatch):
    listeners = "p10\nn*:3000\nn[::1]:3000\np11\nn127.0.0.1:8080\np12\nn*:9000\n"
    cwds = "p10\nnapps/web\np11\nnapps/web/api/src\np12\nnelsewhere\n"
    run = _answers({"lsof": _lsof(listeners, cwds)})
    monkeypatch.setattr(subprocess, "run", run)
    ports = ccm_dir_info.listening_ports(["apps/web", "apps/web/api", "apps/webshop"])
    assert ports == {"apps/web": "3000", "apps/web/api": "8080", "apps/webshop": ""}
    # The working directories are asked for the listening processes only.
    assert run.calls[1][0][run.calls[1][0].index("-p") + 1] == "10,11,12"


def test_listening_ports_are_sorted_by_number(monkeypatch):
    listeners = "p10\nn*:8443\nn*:80\nn*:3000\n"
    monkeypatch.setattr(subprocess, "run",
                        _answers({"lsof": _lsof(listeners, "p10\nnproj\n")}))
    assert ccm_dir_info.listening_ports(["proj"]) == {"proj": "80,3000,8443"}


def test_dynamic_ports_are_left_out(monkeypatch):
    listeners = "p10\nn*:49151\nn127.0.0.1:49152\nn127.0.0.1:60000\n"
    monkeypatch.setattr(subprocess, "run",
                        _answers({"lsof": _lsof(listeners, "p10\nnproj\n")}))
    assert ccm_dir_info.listening_ports(["proj"]) == {"proj": "49151"}


def test_listening_ports_are_empty_without_lsof(monkeypatch):
    monkeypatch.setattr(subprocess, "run",
                        _answers({"lsof": FileNotFoundError("lsof")}))
    assert ccm_dir_info.listening_ports(["proj"]) == {"proj": ""}


@pytest.fixture
def caches(tmp_path, monkeypatch):
    git = tmp_path / "git-cache"
    port = tmp_path / "port-cache"
    git.mkdir()
    port.mkdir()
    monkeypatch.setattr(ccm_dir_info, "CCM_GIT_CACHE_DIR", str(git))
    monkeypatch.setattr(ccm_dir_info, "CCM_PORT_CACHE_DIR", str(port))
    monkeypatch.setattr(ccm_dir_info, "CCM_TMP_DIR", str(tmp_path))
    return git, port


def test_refresh_writes_what_the_project_list_reads(tmp_path, caches, monkeypatch):
    git, port = caches
    proj = tmp_path / "proj"
    proj.mkdir()
    real = ccm_core.canonical_dir(str(proj))
    monkeypatch.setattr(subprocess, "run", _answers({
        "git": "refs/heads/main\n",
        "lsof": _lsof("p10\nn*:3000\n", f"p10\nn{real}\n"),
    }))
    ccm_dir_info.refresh([str(proj), str(tmp_path / "gone")])
    assert ccm_core.read_cache_file(str(git), str(proj)) == "main"
    assert ccm_core.read_cache_file(str(port), str(proj)) == "3000"
    assert len(list(git.iterdir())) == 1


def test_a_value_stays_readable_while_its_refresh_runs(tmp_path, caches):
    git, _ = caches
    proj = tmp_path / "proj"
    proj.mkdir()
    ccm_dir_info._write(str(git), ccm_core.md5_hash(ccm_core.canonical_dir(str(proj))), "main")
    path = next(git.iterdir())
    old = time.time() - ccm_core.CACHE_TTL * 2
    os.utime(path, (old, old))
    assert ccm_core.read_cache_file(str(git), str(proj)) == "main"
    old = time.time() - ccm_core.CACHE_TTL * 5
    os.utime(path, (old, old))
    assert ccm_core.read_cache_file(str(git), str(proj)) == ""


def test_background_refresh_starts_once_per_ttl(caches, monkeypatch):
    started = []
    monkeypatch.setattr(ccm_dir_info, "_spawn", started.append)
    ccm_dir_info.refresh_in_background(["b", "a", "", "a"])
    ccm_dir_info.refresh_in_background(["a"])
    assert started == [["a", "b"]]
    marker = os.path.join(ccm_dir_info.CCM_TMP_DIR, "dir-info-time")
    old = time.time() - ccm_core.CACHE_TTL - 1
    os.utime(marker, (old, old))
    ccm_dir_info.refresh_in_background(["a"])
    assert started == [["a", "b"], ["a"]]


def test_background_refresh_starts_nothing_without_directories(caches, monkeypatch):
    started = []
    monkeypatch.setattr(ccm_dir_info, "_spawn", started.append)
    ccm_dir_info.refresh_in_background([])
    assert started == []


def test_a_refresh_leaves_a_running_one_alone(tmp_path, caches, monkeypatch):
    import fcntl
    git, _ = caches
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setattr(subprocess, "run", _answers({"git": "refs/heads/main\n"}))
    with open(tmp_path / "dir-info.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert ccm_dir_info.refresh([str(proj)]) is False
        assert list(git.iterdir()) == []
    assert ccm_dir_info.refresh([str(proj)]) is True
    assert ccm_core.read_cache_file(str(git), str(proj)) == "main"


@pytest.mark.parametrize("by_window", [False, True])
def test_the_project_list_works_out_each_directory_once(tmp_path, caches,
                                                         monkeypatch, by_window):
    git, port = caches
    monkeypatch.setattr(ccm_core, "CCM_GIT_CACHE_DIR", str(git))
    monkeypatch.setattr(ccm_core, "CCM_PORT_CACHE_DIR", str(port))
    projects = [tmp_path / "a", tmp_path / "b"]
    for proj in projects:
        proj.mkdir()
        key = ccm_core.md5_hash(ccm_core.canonical_dir(str(proj)))
        ccm_dir_info._write(str(git), key, f"branch-{proj.name}")
        ccm_dir_info._write(str(port), key, "3000")
    windows = "\n".join(
        f"s:{i}\t{p.name}\t{p}\tIDLE\t0\t0\t\t\t\t\t\t\t\t\t@{i}\t\t"
        for i, p in enumerate(projects))
    monkeypatch.setattr(ccm_core, "tmux_cmd", lambda *a, **k: "")
    real, asked = ccm_core.canonical_dir, []
    monkeypatch.setattr(ccm_core, "canonical_dir",
                        lambda path: asked.append(path) or real(path))
    built = ccm_core.build_project_list(fast=True, windows=windows,
                                        by_window=by_window)
    assert [(p.branch, p.ports) for p in built] == [
        ("branch-a", "3000"), ("branch-b", "3000")]
    assert sorted(asked) == sorted(str(p) for p in projects)
