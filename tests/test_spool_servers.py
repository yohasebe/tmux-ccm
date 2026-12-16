"""Each tmux server has its own message queues (`ccm_spool.root`)."""
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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


def test_removing_the_hooks_makes_the_queues_private(on):
    old = os.umask(0o022)
    try:
        notify._withdraw()
    finally:
        os.umask(old)
    assert notify._disabled_path().exists()
    assert Path(ccm_spool.SPOOL_ROOT).stat().st_mode & 0o777 == 0o700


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


# ─── who can read the queues ───

@pytest.mark.parametrize("socket_path", ["/sockets/a", "/sockets/b"])
def test_queues_are_closed_to_other_users(on, socket_path):
    on(socket_path)
    old = os.umask(0o022)
    try:
        ccm_spool.enqueue("demo", "tester", "queued words")
        assert Path(ccm_spool.root()).stat().st_mode & 0o777 == 0o700
        # One made by an earlier version, closed by the next message or pass.
        for use in (lambda: ccm_spool.enqueue("demo", "tester", "more"),
                    lambda: ccm_spool.reconcile_spools([])):
            os.chmod(ccm_spool.root(), 0o755)
            use()
            assert Path(ccm_spool.root()).stat().st_mode & 0o777 == 0o700
    finally:
        os.umask(old)


@pytest.mark.parametrize("linked", [False, True])
def test_a_file_in_the_place_of_the_queues_keeps_its_permissions(on, tmp_path, linked):
    place = Path(ccm_spool.SPOOL_ROOT)
    place.parent.mkdir(parents=True, exist_ok=True)
    file = tmp_path / "a-file" if linked else place
    file.write_text("x")
    file.chmod(0o644)
    if linked:
        place.symlink_to(file)
    with pytest.raises(OSError):
        ccm_spool.enqueue("demo", "tester", "x")
    assert file.stat().st_mode & 0o777 == 0o644


def test_a_linked_directory_is_used_with_its_permissions(on, tmp_path):
    place = Path(ccm_spool.SPOOL_ROOT)
    place.parent.mkdir(parents=True, exist_ok=True)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    place.symlink_to(shared)
    ccm_spool.enqueue("demo", "tester", "x")
    ccm_spool.reconcile_spools([])
    assert shared.stat().st_mode & 0o777 == 0o755
    assert ccm_spool.pending_counts() == {"demo": 1}


def _together(*calls):
    """Run the calls at the same time, and raise what one raised."""
    with ThreadPoolExecutor(len(calls)) as pool:
        for done in [pool.submit(call) for call in calls]:
            done.result(timeout=10)


def _send_at_one_moment(body):
    return lambda: ccm_spool.enqueue("demo", "tester", body)


def _waiting():
    pdir = Path(ccm_spool.SPOOL_ROOT) / "demo"
    return sorted(f.read_text() for f in pdir.glob("*.msg"))


@pytest.fixture
def slow_naming(on, monkeypatch):
    """Time stands still, and others have time to act between the
    choice of a name and its use."""
    monkeypatch.setattr(ccm_spool.time, "time", lambda: 1000.0)
    choose = ccm_spool._unused_path

    def unused(*args):
        chosen = choose(*args)
        threading.Event().wait(0.1)
        return chosen
    monkeypatch.setattr(ccm_spool, "_unused_path", unused)


def test_sends_at_one_moment_all_wait(slow_naming):
    _together(*map(_send_at_one_moment, "abc"))
    assert _waiting() == ["a", "b", "c"]


def test_a_send_replaces_no_message_on_its_way_back(slow_naming):
    """The message cut off takes the next free name, which is also the
    first one free for the new message."""
    ccm_spool.enqueue("demo", "tester", "waiting")
    pdir = Path(ccm_spool.SPOOL_ROOT) / "demo"
    (message,) = pdir.glob("*.msg")
    Path(f"{message}.delivering").write_text("cut off")
    _together(lambda: ccm_spool._requeue_interrupted(str(pdir)),
              _send_at_one_moment("new"))
    assert _waiting() == ["cut off", "new", "waiting"]


@pytest.mark.parametrize("back", ["interrupted", "not deliverable"])
def test_a_send_sees_a_message_that_returns_to_its_name(on, monkeypatch, back):
    """It returns after the send found that name free among the
    waiting and before it looked among the claimed."""
    monkeypatch.setattr(ccm_spool.time, "time", lambda: 1000.0)
    ccm_spool.enqueue("demo", "tester", "claimed")
    pdir = Path(ccm_spool.SPOOL_ROOT) / "demo"
    (message,) = pdir.glob("*.msg")
    looked, returned, claimed = (threading.Event() for _ in range(3))
    taken = ccm_spool._taken

    def look(path):
        found = taken(path)
        if (path == str(message) and not found and not looked.is_set()
                and threading.current_thread() is not main):
            looked.set()
            returned.wait(0.3)
        return found

    def no_pane(*args):
        claimed.set()
        assert looked.wait(5)
        return None, "busy"

    main = threading.current_thread()
    monkeypatch.setattr(ccm_spool, "_taken", look)
    monkeypatch.setattr(ccm_spool, "_deliverable_pane", no_pane)
    if back == "interrupted":
        message.rename(f"{message}.delivering")
        claimed.set()
    with ThreadPoolExecutor(1) as pool:
        def send():
            assert claimed.wait(5)
            ccm_spool.enqueue("demo", "tester", "new")
        sent = pool.submit(send)
        if back == "interrupted":
            assert looked.wait(5)
            ccm_spool._requeue_interrupted(str(pdir))
        else:
            ccm_spool._deliver(SimpleNamespace(window_id="@1"), str(pdir), [message.name])
        returned.set()
        sent.result(timeout=10)
    assert _waiting() == ["claimed", "new"]


@pytest.fixture
def one_waiting(on, monkeypatch):
    """One message, and a delivery that finds no pane for it."""
    monkeypatch.setattr(ccm_spool, "_NAMING_WAIT_SEC", 0.05)
    monkeypatch.setattr(ccm_spool, "_deliverable_pane", lambda *a: (None, "busy"))
    ccm_spool.enqueue("demo", "tester", "one body")
    pdir = Path(ccm_spool.SPOOL_ROOT) / "demo"
    (message,) = pdir.glob("*.msg")
    return pdir, message


def test_a_delivery_without_the_naming_lock_claims_nothing(one_waiting):
    pdir, message = one_waiting
    with ccm_spool._naming(str(pdir)):
        assert not ccm_spool._deliver(SimpleNamespace(window_id="@1"), str(pdir), [message.name])
        with pytest.raises(OSError):
            ccm_spool.enqueue("demo", "tester", "another body")
    assert _waiting() == ["one body"]
    assert not list(pdir.glob("*.delivering"))


def test_a_message_that_cannot_be_put_back_is_still_listed(
        one_waiting, monkeypatch, capsys):
    pdir, message = one_waiting
    naming, calls = ccm_spool._naming, []

    def once(directory):
        calls.append(directory)
        if len(calls) > 1:
            raise PermissionError(directory)
        return naming(directory)
    with monkeypatch.context() as m:
        m.setattr(ccm_spool, "_naming", once)
        assert not ccm_spool._deliver(SimpleNamespace(window_id="@1"), str(pdir), [message.name])
        ccm_spool.reconcile_spools([])
        assert _waiting() == []
        assert ccm_spool.pending_counts() == {"demo": 1}
        ccm_spool.cmd_spool(["list"])
        assert "(claimed for delivery" in capsys.readouterr().out
    ccm_spool.reconcile_spools([])
    assert _waiting() == ["one body"]


def test_a_pass_waits_for_a_held_lock_once(on, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(ccm_spool.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ccm_spool.time, "sleep",
                        lambda s: clock.__setitem__(0, clock[0] + s))
    held = []
    for name in ("first", "second", "third"):
        ccm_spool.enqueue(name, "tester", "body")
        pdir = Path(ccm_spool.SPOOL_ROOT) / name
        (message,) = pdir.glob("*.msg")
        message.rename(f"{message}.delivering")
        held.append(ccm_spool._naming(str(pdir)))
    for lock in held:
        lock.__enter__()
    for _ in range(2):  # each pass has its own wait
        before = clock[0]
        ccm_spool.reconcile_spools([])
        assert 2 <= clock[0] - before < 3
    for lock in held:
        lock.__exit__(None, None, None)
    before = clock[0]
    with ccm_spool._naming(str(pdir)), pytest.raises(OSError):
        ccm_spool.enqueue("third", "tester", "another")
    assert 2 <= clock[0] - before < 3  # a send outside a pass


@pytest.fixture
def told_late(on, monkeypatch):
    """Two messages older than the limit, one sent by a project, and
    the pass that looks at them."""
    monkeypatch.setattr(ccm_spool, "_NAMING_WAIT_SEC", 0)
    monkeypatch.setattr(ccm_spool, "_aged", lambda queued, now, spans: now - queued)
    monkeypatch.setattr(ccm_spool.ccm_notify, "notify", lambda *a: None)
    clock = [time.time()]
    monkeypatch.setattr(ccm_spool.time, "time", lambda: clock[0])
    for sender in ("source", "stranger"):
        ccm_spool.enqueue("demo", sender, "body")
    source = Path(ccm_spool.SPOOL_ROOT) / "source"
    source.mkdir()
    clock[0] += ccm_spool.SPOOL_TTL_SEC + 1
    projects = [SimpleNamespace(name=n, state="BUSY", raw_state="BUSY",
                                window_id="@1", detect_failed=False)
                for n in ("demo", "source")]
    return SimpleNamespace(
        source=source, clock=clock,
        run=lambda: ccm_spool.reconcile_spools(projects))


def test_a_message_expires_once_its_sender_can_be_told(told_late):
    with ccm_spool._naming(str(told_late.source)):
        for _ in range(2):
            told_late.run()
        assert ccm_spool.expired_counts() == {"demo": 1}  # the stranger's
        assert ccm_spool.pending_counts() == {"demo": 1}
    for _ in range(3):
        told_late.run()
    (notice,) = told_late.source.glob("*.msg")
    assert "Your message to demo" in notice.read_text()
    assert ccm_spool.expired_counts() == {"demo": 2}


def test_a_message_past_its_age_limit_waits_for_no_sender(told_late):
    told_late.clock[0] += ccm_spool.SPOOL_MAX_AGE_SEC
    with ccm_spool._naming(str(told_late.source)):
        told_late.run()
        assert ccm_spool.expired_counts() == {"demo": 2}
        assert ccm_spool.pending_counts() == {}


def test_a_message_is_queued_without_its_pause_record(on, monkeypatch):
    monkeypatch.setattr(ccm_spool, "_start_pauses", Mock(side_effect=OSError))
    ccm_spool.enqueue("demo", "tester", "x")
    assert ccm_spool.pending_counts() == {"demo": 1}


def test_records_that_cannot_be_listed_are_reported(on, monkeypatch, capsys):
    ccm_spool.enqueue("demo", "tester", "x")
    pdir = Path(ccm_spool.SPOOL_ROOT) / "demo"
    (message,) = pdir.glob("*.msg")
    (pdir / "held").mkdir()
    message.rename(pdir / "held" / message.name)
    listdir = os.listdir

    def refuse(path="."):
        if str(path) == str(pdir / "held"):
            raise PermissionError(path)
        return listdir(path)
    monkeypatch.setattr(os, "listdir", refuse)
    assert ccm_spool.unreadable_records() == [("demo", str(pdir / "held"))]
    ccm_spool.cmd_spool(["list"])
    out = capsys.readouterr().out
    assert "demo: records cannot be read" in out
    assert "No queued messages" not in out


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
