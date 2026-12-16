"""Each tmux server has its own message queues (`ccm_spool.root`)."""
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import ccm_core
import ccm_send
import ccm_sidekick_notify as notify
import ccm_spool

HOUR = 3600
REAL_SOCKET = ccm_core.tmux_socket


@pytest.fixture
def on(monkeypatch):
    """Talk to the tmux server on the given socket from here on."""
    def use(socket_path):
        monkeypatch.setattr(ccm_core, "tmux_socket", lambda: socket_path)
    use("/sockets/a")
    return use


@pytest.fixture
def typed(monkeypatch):
    """Deliveries, each as the list of message bodies."""
    sent = []

    def deliver(project, pdir, names):
        sent.append([Path(pdir, n).read_text() for n in names])
        for n in names:
            os.makedirs(os.path.join(pdir, "delivered"), exist_ok=True)
            os.rename(os.path.join(pdir, n), os.path.join(pdir, "delivered", n))
        return True
    monkeypatch.setattr(ccm_spool, "_deliver", deliver)
    monkeypatch.setattr(ccm_spool.ccm_notify, "notify", lambda *a: None)
    return sent


def project(name, state="IDLE", window_id="@5"):
    return SimpleNamespace(name=name, state=state, win_target="0:5", dir="",
                           cached_session_id="", window_id=window_id,
                           detect_failed=False, window_ref=window_id)


def demo(state="IDLE"):
    return project("demo", state)


def files():
    parent = Path(ccm_spool.SPOOL_ROOT).parent
    return {str(p.relative_to(parent)): p.read_bytes()
            for p in parent.rglob("*") if p.is_file()}


def test_a_server_on_the_default_socket_has_the_usual_place(on):
    ccm_spool.enqueue("demo", "tester", "for a")
    assert ccm_spool.root() == ccm_spool.SPOOL_ROOT
    on("/sockets/b")
    assert ccm_spool.root() != ccm_spool.SPOOL_ROOT
    ccm_spool.enqueue("demo", "tester", "for b")
    assert ccm_spool.pending_counts() == {"demo": 1}
    on("/sockets/a")
    assert ccm_spool.root() == ccm_spool.SPOOL_ROOT
    assert ccm_spool.pending_counts() == {"demo": 1}


def test_a_message_reaches_only_the_server_it_was_queued_in(on, typed):
    ccm_spool.enqueue("demo", "tester", "for a")
    on("/sockets/b")
    ccm_spool.reconcile_spools([demo()])
    assert typed == []
    on("/sockets/a")
    ccm_spool.reconcile_spools([demo()])
    assert typed == [["for a"]]


def test_another_server_neither_ages_nor_expires_the_messages(on, typed, monkeypatch):
    ccm_spool.enqueue("demo", "tester", "for a")
    before = files()
    now = time.time()
    on("/sockets/b")
    monkeypatch.setattr(time, "time", lambda: now + 2 * 24 * HOUR)
    ccm_spool.reconcile_spools([demo("PERMIT")])
    assert files() == before


@pytest.mark.parametrize("command", [
    ["cancel", "--all"], ["cancel", "--all", "demo"], ["clear-expired"], ["clear-held"]])
def test_commands_act_on_the_queues_of_their_server(on, command, capsys):
    ccm_spool.enqueue("demo", "tester", "for a")
    for sub in ("expired", "held"):
        d = Path(ccm_spool.root(), "demo", sub)
        d.mkdir()
        (d / "1700000000000-tester.msg").write_text("x")
    before = files()
    on("/sockets/b")
    ccm_spool.cmd_spool(["list"])
    assert "No queued messages" in capsys.readouterr().out
    ccm_spool.cmd_spool(command)
    assert files() == before


def test_looking_writes_nothing(on):
    for socket_path in ("/sockets/a", "/sockets/b"):
        on(socket_path)
        ccm_spool.pending_counts()
        ccm_spool.cmd_spool(["list"])
        ccm_spool.attention_records()
        ccm_spool.reconcile_spools([demo()])
    assert list(Path(ccm_spool.SPOOL_ROOT).parent.glob("spool*")) == []


@pytest.mark.parametrize("name", ["demo", ".demo"])
def test_messages_from_before_are_those_of_the_default_server(on, typed, name):
    pdir = Path(ccm_spool.SPOOL_ROOT, name)
    pdir.mkdir(parents=True)
    (pdir / f"{int(time.time() * 1000)}-tester.msg").write_text("earlier")
    before = files()
    on("/sockets/b")
    assert ccm_spool.pending_counts() == {}
    ccm_spool.reconcile_spools([project(name)])
    ccm_spool.cmd_spool(["cancel", "--all"])
    assert files() == before
    ccm_spool.enqueue(name, "tester", "for b")
    on("/sockets/a")
    ccm_spool.reconcile_spools([project(name)])
    assert typed == [["earlier"]]
    on("/sockets/b")
    assert ccm_spool.pending_counts() == {name: 1}


def test_what_may_still_wait_for_a_project(on, monkeypatch):
    assert not ccm_spool.may_have_waiting("demo")
    ccm_spool.enqueue("demo", "tester", "for a")
    assert ccm_spool.may_have_waiting("demo")
    (message,) = Path(ccm_spool.root(), "demo").glob("*.msg")
    claimed = message.rename(f"{message}.delivering")
    assert ccm_spool.may_have_waiting("demo")
    (message.parent / "held").mkdir()
    claimed.rename(message.parent / "held" / message.name)
    assert not ccm_spool.may_have_waiting("demo")
    on(None)
    assert ccm_spool.may_have_waiting("demo")
    on("/sockets/a")
    monkeypatch.setattr(os, "listdir", Mock(side_effect=PermissionError))
    assert ccm_spool.may_have_waiting("demo")


@pytest.mark.parametrize("state", ["IDLE", "BUSY"])
def test_a_message_whose_delivery_was_cut_off_waits_again(on, typed, state):
    ccm_spool.enqueue("demo", "tester", "for a")
    pdir = Path(ccm_spool.root(), "demo")
    (message,) = pdir.glob("*.msg")
    message.rename(f"{message}.delivering")
    lock = Path(f"{pdir}.lock")
    lock.mkdir()  # still being delivered
    ccm_spool.reconcile_spools([demo(state)])
    assert not message.exists()
    assert typed == []
    past = time.time() - ccm_spool._LOCK_STALE_SEC - 60
    os.utime(lock, (past, past))
    ccm_spool.reconcile_spools([demo(state)])
    assert typed == ([["for a"]] if state == "IDLE" else [])
    assert ccm_spool.pending_counts() == ({} if state == "IDLE" else {"demo": 1})


def same_name(body_cut_off, body_waiting):
    """Two messages of one name in demo's queue, one of them claimed."""
    ccm_spool.enqueue("demo", "tester", body_cut_off)
    pdir = Path(ccm_spool.root(), "demo")
    (message,) = pdir.glob("*.msg")
    message.rename(f"{message}.delivering")
    message.write_text(body_waiting)
    return message


def test_a_message_put_back_replaces_no_other(on, typed):
    message = same_name("first", "second")
    ccm_spool.reconcile_spools([demo("BUSY")])
    waiting = sorted(message.parent.glob("*.msg"))
    assert [m.read_text() for m in waiting] == ["second", "first"]
    assert list(message.parent.glob("*.delivering")) == []


def test_a_claim_replaces_no_other(on, monkeypatch):
    monkeypatch.setattr(ccm_spool, "_deliverable_pane", lambda win: (None, "busy"))
    message = same_name("first", "second")
    assert ccm_spool._deliver(demo(), str(message.parent), [message.name]) is False
    assert Path(f"{message}.delivering").read_text() == "first"
    assert message.read_text() == "second"


def test_a_name_that_cannot_be_looked_up_is_not_taken_for_free(on, monkeypatch):
    message = same_name("first", "second")
    before = files()
    with monkeypatch.context() as m:
        m.setattr(os, "lstat", Mock(side_effect=PermissionError))
        assert ccm_spool._deliver(demo(), str(message.parent), [message.name]) is False
        with pytest.raises(PermissionError):
            ccm_spool._requeue_interrupted(str(message.parent))
        with pytest.raises(PermissionError):
            ccm_spool.enqueue("demo", "tester", "third")
    assert files() == before


def test_a_new_message_takes_no_name_in_delivery(on, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    ccm_spool.enqueue("demo", "tester", "first")
    (message,) = Path(ccm_spool.root(), "demo").glob("*.msg")
    message.rename(f"{message}.delivering")
    ccm_spool.enqueue("demo", "tester", "second")
    assert not message.exists()


@pytest.mark.parametrize("call", ["rename", "makedirs"])
@pytest.mark.parametrize("registry", [None, lambda: {"demo": {"@5"}}])
def test_an_expired_message_that_cannot_be_put_away_is_not_delivered(
        on, typed, monkeypatch, call, registry):
    ccm_spool.enqueue("demo", "tester", "late")
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + ccm_spool.SPOOL_MAX_AGE_SEC + 60)
    ccm_spool.enqueue("demo", "tester", "fresh")
    real = getattr(os, call)

    def refuse(*args, **kwargs):
        if any(f"{os.sep}expired" in str(a) for a in args):
            raise PermissionError(args)
        return real(*args, **kwargs)
    with monkeypatch.context() as m:
        m.setattr(os, call, refuse)
        ccm_spool.reconcile_spools([demo()], registry=registry)
    # With no telling how far the sorting out came, nothing is delivered.
    assert typed == ([["fresh"]] if call == "rename" else [])
    assert ccm_spool.pending_counts() == {"demo": 1 if call == "rename" else 2}


def test_one_unreadable_message_hides_no_other(on, monkeypatch):
    ccm_spool.enqueue("demo", "one", "first")
    ccm_spool.enqueue("demo", "two", "second")
    stat = os.stat

    def refuse(path, *args, **kwargs):
        if str(path).endswith("-one.msg"):
            raise PermissionError(path)
        return stat(path, *args, **kwargs)
    monkeypatch.setattr(os, "stat", refuse)
    assert ccm_spool.pending_counts() == {"demo": 1}


def test_queues_that_cannot_be_read_fail_the_pass(on, monkeypatch):
    ccm_spool.enqueue("demo", "tester", "for a")
    listdir = os.listdir

    def refuse(path="."):
        if str(path) == ccm_spool.SPOOL_ROOT:
            raise PermissionError(path)
        return listdir(path)
    monkeypatch.setattr(os, "listdir", refuse)
    with pytest.raises(PermissionError):
        ccm_spool.reconcile_spools([demo()])


def test_a_server_that_cannot_be_told_queues_nothing(on, monkeypatch):
    on(None)
    monkeypatch.setattr(ccm_send, "_sender_label", lambda: "tester")
    with ccm_core.raise_on_die(), pytest.raises(ccm_core.CCMError, match="Not queued for demo"):
        ccm_send._queue_message("demo", "hello", "busy")
    assert files() == {}


@pytest.mark.parametrize("command", [
    ["list"], ["cancel", "--all"], ["clear-expired"], ["clear-held"],
    ["resend", "expired", "1700000000000-tester", "demo", "--yes"],
    ["discard", "expired", "1700000000000-tester", "demo", "--yes"]])
def test_outside_any_server_the_queues_of_one_are_left_alone(on, command):
    ccm_spool.enqueue("demo", "tester", "for a")
    d = Path(ccm_spool.root(), "demo", "expired")
    d.mkdir()
    (d / "1700000000000-tester.msg").write_text("x")
    before = files()
    on(None)
    assert ccm_spool.pending_counts() == {}
    assert ccm_spool.expired_counts() == {}
    with ccm_core.raise_on_die(), pytest.raises(ccm_core.CCMError, match="could not be identified"):
        ccm_spool.cmd_spool(command)
    assert files() == before


def test_an_expired_message_is_handed_back_in_its_own_server(on, typed, monkeypatch):
    on("/sockets/b")
    ccm_spool.enqueue("demo", "sender", "late")
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 2 * 24 * HOUR)
    sender = project("sender", "BUSY", "@6")
    ccm_spool.reconcile_spools([demo("BUSY"), sender])
    assert ccm_spool.pending_counts() == {"sender": 1}
    assert ccm_spool.expired_counts() == {"demo": 1}
    # Told there, the record no longer counts as undelivered.
    ccm_spool.reconcile_spools([demo("BUSY"), project("sender", "IDLE", "@6")])
    ccm_spool.reconcile_spools([demo("BUSY"), project("sender", "IDLE", "@6")])
    assert len(typed) == 1
    assert ccm_spool.expired_counts() == {}
    on("/sockets/a")
    assert ccm_spool.pending_counts() == {}


def test_doctor_counts_what_waits_for_other_servers(on):
    ccm_spool.enqueue("demo", "tester", "for a")
    assert ccm_spool.queued_elsewhere() == 0
    on("/sockets/b")
    assert ccm_spool.queued_elsewhere() == 1


def test_the_queues_of_another_server_are_never_removed(on, typed):
    on("/sockets/b")
    ccm_spool.enqueue("demo", "tester", "for b")
    past = time.time() - 30 * 24 * HOUR
    for path in Path(ccm_spool.root()).rglob("*"):
        os.utime(path, (past, past))
    before = files()
    on("/sockets/a")
    ccm_spool.reconcile_spools([])
    assert files() == before


def test_sidekick_records_of_another_server_are_left_alone(on, typed, monkeypatch):
    state = notify._state_path("1:2:/sockets/a", "@5")
    notify._write(state, {"binding": {"project": "demo", "server": "1:2:/sockets/a", "window": "@5"},
                          "waits": {"x": {}}, "received": 1, "desktop_pending": True})
    ccm_spool.enqueue("demo", "tester", "for a")
    before = files()
    on("/sockets/b")
    ccm_spool.reconcile_spools([demo()])
    assert files() == before


def test_removing_the_hooks_withdraws_notices_of_every_server(on, monkeypatch):
    withdrawn = []
    monkeypatch.setattr(notify, "_withdraw_in", withdrawn.append)
    ccm_spool.enqueue("demo", "tester", "for a")
    on("/sockets/b")
    ccm_spool.enqueue("demo", "tester", "for b")
    here = ccm_spool.root()
    switch = notify._disabled_path()
    notify._withdraw()
    assert sorted(withdrawn) == sorted([ccm_spool.SPOOL_ROOT, here])
    on("/sockets/a")
    assert notify._disabled_path() == switch
    assert switch.exists()


# ─── which socket ───

def test_the_default_socket_is_where_plain_tmux_puts_it():
    code = "import ccm_core; print(ccm_core.DEFAULT_SOCKET)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         cwd=Path(ccm_core.__file__).parent).stdout.strip()
    assert out == f"{os.path.realpath('/tmp')}/tmux-{os.getuid()}/default"


def test_tmux_names_its_socket_in_the_environment(monkeypatch):
    monkeypatch.setenv("TMUX", "/sockets/with,comma,12,0")
    assert REAL_SOCKET() == "/sockets/with,comma"


def test_outside_tmux_the_default_server_is_asked_once(monkeypatch):
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(ccm_core, "_socket_seen", None)
    answers = ["", "/sockets/default"]
    monkeypatch.setattr(ccm_core, "tmux_query", lambda *a: answers.pop(0))
    assert REAL_SOCKET() is None
    assert REAL_SOCKET() == "/sockets/default"
    assert REAL_SOCKET() == "/sockets/default"
