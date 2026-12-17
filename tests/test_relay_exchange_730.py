"""Waiting for the agent's answer without lying about who is there (#730)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import time

import pytest

from arena.relay import exchange, store


class _Clock:
    """Deterministic time: every sleep advances it, nothing really waits."""

    def __init__(self):
        self.now = 0.0
        self.on_sleep = []

    def clock(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds
        for hook in list(self.on_sleep):
            hook(self.now)


async def _run(func):
    return func()


def _hooks(clk, **extra):
    return exchange.Hooks(run=_run, clock=clk.clock, sleep=clk.sleep, **extra)


def _run_wait(root, message_id, policy, hooks):
    return asyncio.run(exchange.await_reply(root, message_id, policy, hooks))


def _wait(root, message_id, clk, policy=None):
    policy = policy or exchange.WaitPolicy(timeout_s=10.0, absent_grace_s=2.0, interval_s=0.5)
    return _run_wait(root, message_id, policy, _hooks(clk))


def test_reply_already_there_is_returned_at_once(tmp_path):
    msg = store.send_message(tmp_path, "q")
    store.claim_next(tmp_path)
    store.post_reply(tmp_path, msg.id, "a")
    clk = _Clock()
    out = _wait(tmp_path, msg.id, clk)
    assert out.status == exchange.REPLIED
    assert out.reply.body == "a"
    assert out.waited_s == pytest.approx(0.0)
    assert clk.now == pytest.approx(0.0)


def test_reply_arriving_later_is_picked_up(tmp_path):
    msg = store.send_message(tmp_path, "q")
    store.record_agent_poll(tmp_path)
    clk = _Clock()

    def answer(now):
        if now == pytest.approx(1.5):
            store.claim_next(tmp_path)
            store.post_reply(tmp_path, msg.id, "late")

    clk.on_sleep.append(answer)
    out = _wait(tmp_path, msg.id, clk)
    assert out.status == exchange.REPLIED
    assert out.reply.body == "late"
    assert out.waited_s == pytest.approx(1.5)


def test_nobody_polling_is_reported_after_the_grace_and_message_withdrawn(tmp_path):
    msg = store.send_message(tmp_path, "q")
    clk = _Clock()
    out = _wait(tmp_path, msg.id, clk)
    assert out.status == exchange.NO_AGENT
    assert out.reply is None
    assert out.waited_s == pytest.approx(2.0)
    assert store.inbox_depth(tmp_path) == 0, "an unanswerable message must not wait for a later agent"


def test_a_deadline_shorter_than_the_grace_still_says_nobody_was_there(tmp_path):
    """The order of the last two checks is not free.

    A caller may ask for one second of patience (`X-Relay-Timeout: 1`) on a
    channel nothing has ever polled. The deadline arrives first, and reporting
    it as a timeout says an agent was there and was slow -- which is a lie,
    and the wrong advice: a timeout is marked `x-should-retry: false`, while
    an absent agent is a 503 with `Retry-After`. Found by the fuzz gate on
    #856, where the generated case was exactly this request.
    """
    msg = store.send_message(tmp_path, "q")
    clk = _Clock()
    out = _wait(tmp_path, msg.id, clk, policy=exchange.WaitPolicy(timeout_s=1.0, absent_grace_s=20.0, interval_s=0.5))
    assert out.status == exchange.NO_AGENT
    assert out.waited_s == pytest.approx(1.0)
    assert store.inbox_depth(tmp_path) == 0


def test_a_deadline_on_a_listening_channel_is_still_a_timeout(tmp_path):
    """The other side of that ordering: an agent that is there is slow, not absent."""
    msg = store.send_message(tmp_path, "q")
    store.record_agent_poll(tmp_path)
    clk = _Clock()
    out = _wait(tmp_path, msg.id, clk, policy=exchange.WaitPolicy(timeout_s=1.0, absent_grace_s=20.0, interval_s=0.5))
    assert out.status == exchange.TIMEOUT
    assert store.inbox_depth(tmp_path) == 0


def test_a_reply_that_lands_while_the_deadline_is_read_is_still_delivered(tmp_path):
    """The mailbox is read once more before a timeout is declared.

    The first read and the deadline decision are two moments, and the agent can
    answer between them; a client that holds an answer in its hand must not be
    told the request failed (#856, cubic P3).
    """
    msg = store.send_message(tmp_path, "q")
    store.record_agent_poll(tmp_path)
    clk = _Clock()
    original = clk.clock
    landed: list[float] = []

    def clock():
        value = original()
        if value >= 1.0 and not landed:
            landed.append(value)
            store.claim_next(tmp_path)
            store.post_reply(tmp_path, msg.id, "at the bell")
        return value

    clk.clock = clock
    out = _wait(tmp_path, msg.id, clk, policy=exchange.WaitPolicy(timeout_s=1.0, absent_grace_s=20.0, interval_s=0.5))
    assert landed == [1.0]
    assert out.status == exchange.REPLIED
    assert out.reply.body == "at the bell"


@pytest.mark.skipif(os.name != "posix", reason="a Windows directory has no mode to assert")
def test_attachments_are_not_readable_by_the_rest_of_the_machine(tmp_path):
    folder = exchange.new_attachment_dir(tmp_path, "d" * 12)
    mode = folder.stat().st_mode & 0o777
    assert mode == 0o700, oct(mode)


def test_grace_is_not_cut_short(tmp_path):
    msg = store.send_message(tmp_path, "q")
    clk = _Clock()
    seen = []
    clk.on_sleep.append(lambda now: seen.append((now, store.inbox_depth(tmp_path))))
    _wait(tmp_path, msg.id, clk)
    assert seen == [(0.5, 1), (1.0, 1), (1.5, 1), (2.0, 1)]


def test_a_fresh_poll_means_someone_is_there_so_wait_for_the_timeout(tmp_path):
    msg = store.send_message(tmp_path, "q")
    clk = _Clock()
    clk.on_sleep.append(lambda now: store.record_agent_poll(tmp_path))
    out = _wait(tmp_path, msg.id, clk)
    assert out.status == exchange.TIMEOUT
    assert out.waited_s == pytest.approx(10.0)
    assert store.inbox_depth(tmp_path) == 0


def test_a_claimed_message_is_never_no_agent(tmp_path):
    """Claimed means somebody is working; a stale heartbeat does not change that."""
    msg = store.send_message(tmp_path, "q")
    store.claim_next(tmp_path)
    assert store.agent_poll_age(tmp_path) is None
    clk = _Clock()
    out = _wait(tmp_path, msg.id, clk)
    assert out.status == exchange.TIMEOUT


def test_stale_heartbeat_counts_as_absent(tmp_path):
    msg = store.send_message(tmp_path, "q")
    store.record_agent_poll(tmp_path, now=lambda: time.time() - store.POLL_FRESH_S - 1)
    assert exchange.agent_present(tmp_path, msg.id) is False
    store.record_agent_poll(tmp_path, now=lambda: time.time() - store.POLL_FRESH_S + 5)
    assert exchange.agent_present(tmp_path, msg.id) is True


def test_reply_wins_over_a_deadline_in_the_same_turn(tmp_path):
    msg = store.send_message(tmp_path, "q")
    store.claim_next(tmp_path)
    clk = _Clock()

    def answer(now):
        if now == pytest.approx(10.0):
            store.post_reply(tmp_path, msg.id, "just in time")

    clk.on_sleep.append(answer)
    out = _wait(tmp_path, msg.id, clk)
    assert out.status == exchange.REPLIED
    assert out.waited_s == pytest.approx(10.0)


def test_caller_hanging_up_stops_the_wait_and_withdraws(tmp_path):
    msg = store.send_message(tmp_path, "q")
    store.record_agent_poll(tmp_path)
    clk = _Clock()

    def gone():
        return clk.now >= 1.0

    out = _run_wait(
        tmp_path, msg.id, exchange.WaitPolicy(timeout_s=10.0, absent_grace_s=2.0, interval_s=0.5), _hooks(clk, is_gone=gone)
    )
    assert out.status == exchange.DISCONNECTED
    assert out.waited_s == pytest.approx(1.0)
    assert store.inbox_depth(tmp_path) == 0


def test_tick_runs_every_turn(tmp_path):
    msg = store.send_message(tmp_path, "q")
    store.claim_next(tmp_path)
    clk = _Clock()
    ticks = []

    async def tick():
        ticks.append(clk.now)

    policy = exchange.WaitPolicy(timeout_s=1.0, absent_grace_s=5.0, interval_s=0.5)
    _run_wait(tmp_path, msg.id, policy, _hooks(clk, tick=tick))
    assert ticks == [0.0, 0.5]


def test_withdraw_only_takes_unclaimed_messages(tmp_path):
    msg = store.send_message(tmp_path, "q")
    assert exchange.is_queued(tmp_path, msg.id) is True
    assert exchange.withdraw(tmp_path, msg.id) is True
    assert exchange.is_queued(tmp_path, msg.id) is False
    assert exchange.withdraw(tmp_path, msg.id) is False
    other = store.send_message(tmp_path, "q2")
    store.claim_next(tmp_path)
    assert exchange.withdraw(tmp_path, other.id) is False


def test_withdraw_leaves_other_messages_alone(tmp_path):
    keep = store.send_message(tmp_path, "keep")
    drop = store.send_message(tmp_path, "drop")
    assert exchange.withdraw(tmp_path, drop.id) is True
    assert store.claim_next(tmp_path).id == keep.id


def test_withdraw_rejects_a_malformed_id(tmp_path):
    with pytest.raises(ValueError, match="12 lowercase hexadecimal"):
        exchange.withdraw(tmp_path, "../../etc")


def test_default_policy_and_statuses():
    policy = exchange.WaitPolicy()
    assert (policy.timeout_s, policy.absent_grace_s, policy.interval_s) == (300.0, 20.0, 0.25)
    assert {exchange.REPLIED, exchange.NO_AGENT, exchange.TIMEOUT, exchange.DISCONNECTED} == {
        "replied",
        "no_agent",
        "timeout",
        "disconnected",
    }


def test_attachment_dir_and_prune(tmp_path):
    old = exchange.new_attachment_dir(tmp_path, "a" * 12)
    new = exchange.new_attachment_dir(tmp_path, "b" * 12)
    assert old == tmp_path / "requests" / ("a" * 12)
    (old / "request.json").write_text("{}", encoding="utf-8")
    stray = tmp_path / "requests" / "stray.txt"
    stray.write_text("x", encoding="utf-8")
    now = time.time()
    os.utime(old, (now - 90_000, now - 90_000))
    os.utime(stray, (now - 90_000, now - 90_000))
    assert exchange.prune_attachments(tmp_path, now=lambda: now) == 1
    assert not old.exists()
    assert new.exists()
    assert stray.exists(), "only request folders are pruned"


def test_prune_boundary_and_missing_dir(tmp_path):
    assert exchange.prune_attachments(tmp_path) == 0
    folder = exchange.new_attachment_dir(tmp_path, "c" * 12)
    stamp = folder.stat().st_mtime
    assert exchange.prune_attachments(tmp_path, older_than_seconds=100, now=lambda: stamp + 100) == 0
    assert exchange.prune_attachments(tmp_path, older_than_seconds=100, now=lambda: stamp + 100.5) == 1


def test_attachment_dir_rejects_a_traversal_token(tmp_path):
    with pytest.raises(ValueError, match="12 lowercase hexadecimal"):
        exchange.new_attachment_dir(tmp_path, "../escape")


# --- #856: the withdrawal and the claim are decided by one lock -----------------


def _queued_file(root, message_id):
    (path,) = (root / "inbox").glob(f"*-{message_id}.json")
    return path


def test_a_withdrawn_message_can_never_be_claimed(tmp_path):
    msg = store.send_message(tmp_path, "q")
    name = _queued_file(tmp_path, msg.id).name
    assert exchange.withdraw(tmp_path, msg.id) is True
    assert store.claim_lock_path(tmp_path, name).exists(), "the lock is the tombstone"
    assert store.claim_next(tmp_path) is None
    assert exchange.withdraw(tmp_path, msg.id) is False, "there is nothing left to take back"


def test_a_message_whose_claim_has_begun_is_not_withdrawn(tmp_path):
    """`claim_next` holds its lock and reads the message before it moves the file.

    Deleting the inbox file in that window used to succeed and return True,
    and the agent got the message anyway: the caller was told nobody was
    there, retried, and the agent answered both copies.
    """
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    assert store.take_lock(store.claim_lock_path(tmp_path, path.name)), "the agent's claim is under way"
    assert exchange.withdraw(tmp_path, msg.id) is False
    assert path.exists(), "the file is the claimer's to move"


def test_withdraw_and_claim_race_has_exactly_one_winner(tmp_path):
    """Sixteen rounds, two threads each: the message is withdrawn or delivered, never both, never neither."""
    import threading

    for _ in range(16):
        msg = store.send_message(tmp_path, "q")
        got = {}
        start = threading.Barrier(2)

        def claim(got=got, start=start):
            start.wait()
            got["claimed"] = store.claim_next(tmp_path)

        def take_back(got=got, start=start, message_id=msg.id):
            start.wait()
            got["withdrawn"] = exchange.withdraw(tmp_path, message_id)

        threads = [threading.Thread(target=claim), threading.Thread(target=take_back)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert (got["claimed"] is not None) != got["withdrawn"], got
        assert store.inbox_depth(tmp_path) == 0


def test_withdraw_retries_a_delete_the_filesystem_refuses_for_a_moment(tmp_path, monkeypatch):
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    real_unlink = type(path).unlink
    calls = []

    def flaky(self, *args, **kwargs):
        calls.append(self.name)
        if len(calls) < 3:
            raise PermissionError(32, "the file is open in another process")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "unlink", flaky)
    naps = []
    assert exchange.withdraw(tmp_path, msg.id, pause=naps.append) is True
    assert len(calls) == 3
    assert naps == [exchange.WITHDRAW_RETRY_S] * 2
    assert not path.exists()


def test_a_file_that_cannot_be_deleted_is_still_out_of_reach_of_an_agent(tmp_path, monkeypatch):
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    naps = []

    def refuse(self, *args, **kwargs):
        raise PermissionError(32, "the file is open in another process")

    monkeypatch.setattr(type(path), "unlink", refuse)
    assert exchange.withdraw(tmp_path, msg.id, pause=naps.append) is True
    assert naps == [exchange.WITHDRAW_RETRY_S] * (exchange.WITHDRAW_TRIES - 1), "no sleep after the last try"
    monkeypatch.undo()
    assert path.exists()
    assert store.claim_next(tmp_path) is None, "the lock, not the delete, is what keeps it from an agent"


def _undeletable(monkeypatch, path):
    """Make every delete of ``path`` fail the way Windows fails for an open file; return the list of tries."""
    real_unlink = type(path).unlink
    tries = []

    def refuse(self, *args, **kwargs):
        if self != path:
            return real_unlink(self, *args, **kwargs)
        tries.append(self.name)
        raise PermissionError(32, "the file is open in another process")

    monkeypatch.setattr(type(path), "unlink", refuse)
    return tries


def test_withdraw_without_a_pause_tries_the_delete_once(tmp_path, monkeypatch):
    msg = store.send_message(tmp_path, "q")
    tries = _undeletable(monkeypatch, _queued_file(tmp_path, msg.id))
    assert exchange.withdraw(tmp_path, msg.id, pause=None) is True
    assert len(tries) == 1


def test_withdraw_pauses_on_the_real_clock_unless_told_otherwise():
    assert inspect.signature(exchange.withdraw).parameters["pause"].default is time.sleep
    assert exchange.WITHDRAW_TRIES == 3
    assert exchange.WITHDRAW_RETRY_S == 0.02


def _prune_everything(root):
    """Prune `claimed/` as if all of it were old."""
    # The entries are aged by hand: `prune` keeps a file whose mtime is not
    # before "now", and on Windows `time.time()` of Python 3.11 and 3.12 is
    # coarser than the filesystem clock, so a file written a moment ago can
    # carry the same time or a later one.
    for entry in (root / "claimed").iterdir():
        os.utime(entry, (1, 1))
    return store.prune(root, older_than_seconds=0, keep_recent=0)


def test_a_withdrawn_file_that_could_not_be_deleted_does_not_come_back_when_its_lock_is_pruned(tmp_path, monkeypatch):
    """The lock is what keeps the message from an agent, and `prune` removes old locks."""
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    _undeletable(monkeypatch, path)
    assert exchange.withdraw(tmp_path, msg.id, pause=None) is True
    monkeypatch.undo()
    lock = store.claim_lock_path(tmp_path, path.name)
    assert lock.read_bytes() == store.WITHDRAWN_MARK

    assert _prune_everything(tmp_path) == {"removed": 1, "failed": 0, "remaining": 0}
    assert not path.exists()
    assert store.claim_next(tmp_path) is None


def test_a_withdrawal_lock_is_marked_whether_or_not_the_file_could_be_deleted(tmp_path):
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    assert exchange.withdraw(tmp_path, msg.id) is True
    assert not path.exists()
    assert store.claim_lock_path(tmp_path, path.name).read_bytes() == store.WITHDRAWN_MARK
    assert _prune_everything(tmp_path) == {"removed": 1, "failed": 0, "remaining": 0}


def _unmarkable(monkeypatch, written=None):
    """Make the write of the mark fail (a full disk), or come up short when ``written`` is a number."""
    real_write = os.write

    def refuse(handle, data):
        if data != store.WITHDRAWN_MARK:
            return real_write(handle, data)
        if written is None:
            raise OSError(28, "no space left on device")
        return real_write(handle, data[:written])

    monkeypatch.setattr(store.os, "write", refuse)


@pytest.mark.parametrize("written", [None, 3])
def test_a_withdrawal_that_cannot_write_its_mark_takes_nothing_back(tmp_path, monkeypatch, written):
    """Neither the delete nor the mark works: the caller must not be told the message is gone."""
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    _undeletable(monkeypatch, path)
    _unmarkable(monkeypatch, written)

    assert exchange.withdraw(tmp_path, msg.id, pause=None) is False
    monkeypatch.undo()

    assert not store.claim_lock_path(tmp_path, path.name).exists(), "an unmarked lock would free the file a week later"
    assert store.claim_next(tmp_path).id == msg.id


def test_a_lock_that_can_be_neither_marked_nor_given_up_is_not_a_withdrawal(tmp_path, monkeypatch):
    msg = store.send_message(tmp_path, "q")
    lock = store.claim_lock_path(tmp_path, _queued_file(tmp_path, msg.id).name)
    _undeletable(monkeypatch, lock)
    _unmarkable(monkeypatch)

    assert exchange.withdraw(tmp_path, msg.id, pause=None) is False
    monkeypatch.undo()
    assert lock.read_bytes() == b""


def test_pruning_the_lock_of_an_interrupted_claim_keeps_the_message(tmp_path):
    """Only a withdrawal's lock takes its inbox file with it: an unmarked one guards words nobody has read."""
    msg = store.send_message(tmp_path, "operator words")
    path = _queued_file(tmp_path, msg.id)
    assert store.take_lock(store.claim_lock_path(tmp_path, path.name))  # a claimer that died before the move
    assert store.claim_next(tmp_path) is None

    assert _prune_everything(tmp_path)["removed"] == 1
    assert path.exists()
    assert store.claim_next(tmp_path).id == msg.id


def test_prune_reads_the_mark_only_in_claim_locks(tmp_path):
    """A file of `claimed/` that merely contains the mark is not a lock and guards nothing."""
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    (tmp_path / "claimed" / path.name).write_bytes(store.WITHDRAWN_MARK)
    (tmp_path / "claimed" / (path.name + ".lock.txt")).write_bytes(store.WITHDRAWN_MARK)

    assert _prune_everything(tmp_path)["removed"] == 2
    assert path.exists()


def test_prune_leaves_an_entry_younger_than_a_minute_whatever_it_is_asked_for(tmp_path):
    """A lock that young may belong to a claim or a withdrawal that is still under way."""
    store.send_message(tmp_path, "q")
    assert store.claim_next(tmp_path) is not None
    everything = {"older_than_seconds": 0, "keep_recent": 0}
    assert store.prune(tmp_path, **everything)["removed"] == 0

    now = time.time()
    for entry in (tmp_path / "claimed").iterdir():
        os.utime(entry, (now - 30, now - 30))
    assert store.prune(tmp_path, **everything)["removed"] == 0
    for entry in (tmp_path / "claimed").iterdir():
        os.utime(entry, (now - 90, now - 90))
    assert store.prune(tmp_path, **everything) == {"removed": 2, "failed": 0, "remaining": 0}


def test_a_prune_between_the_lock_and_its_mark_does_not_free_the_message(tmp_path, monkeypatch):
    """The lock is empty for a moment after it is created; a prune of everything runs in that moment."""
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    _undeletable(monkeypatch, path)
    real_write = os.write
    pruned = []

    def prune_first(handle, data):
        if data == store.WITHDRAWN_MARK:
            pruned.append(store.prune(tmp_path, older_than_seconds=0, keep_recent=0)["removed"])
        return real_write(handle, data)

    monkeypatch.setattr(store.os, "write", prune_first)
    assert exchange.withdraw(tmp_path, msg.id, pause=None) is True
    monkeypatch.undo()

    assert pruned == [0]
    assert store.claim_lock_path(tmp_path, path.name).read_bytes() == store.WITHDRAWN_MARK
    assert store.claim_next(tmp_path) is None


def _prune_before_the_mark(monkeypatch, root, lock, then=None):
    """Age the new, still empty lock and prune everything at the moment its mark is about to be written."""
    real_write = os.write

    def prune_first(handle, data):
        if data != store.WITHDRAWN_MARK:
            return real_write(handle, data)
        with contextlib.suppress(OSError):  # Windows does not change the times of a file that is open
            os.utime(lock, (1, 1))
        store.prune(root, older_than_seconds=0, keep_recent=0)
        if then is not None:
            then()
        return real_write(handle, data)

    monkeypatch.setattr(store.os, "write", prune_first)


def test_taken_back_and_claimable_are_never_both_true_when_the_empty_lock_was_pruned(tmp_path, monkeypatch):
    """A process that stalls between creating the lock and marking it, for longer than the floor of `prune`."""
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    _undeletable(monkeypatch, path)
    _prune_before_the_mark(monkeypatch, tmp_path, store.claim_lock_path(tmp_path, path.name))

    taken = exchange.withdraw(tmp_path, msg.id, pause=None)
    monkeypatch.undo()

    assert taken is (store.claim_next(tmp_path) is None)


posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows does not delete a lock that is open")


@posix_only
def test_a_withdrawal_whose_empty_lock_was_pruned_is_not_reported(tmp_path, monkeypatch):
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    _undeletable(monkeypatch, path)
    _prune_before_the_mark(monkeypatch, tmp_path, store.claim_lock_path(tmp_path, path.name))

    assert exchange.withdraw(tmp_path, msg.id, pause=None) is False
    monkeypatch.undo()
    assert store.claim_next(tmp_path).id == msg.id


@posix_only
def test_a_withdrawal_that_lost_its_lock_leaves_the_lock_of_the_claimer_alone(tmp_path, monkeypatch):
    """The empty lock is pruned, an agent claims the message, and then the mark cannot be written."""
    msg = store.send_message(tmp_path, "q")
    lock = store.claim_lock_path(tmp_path, _queued_file(tmp_path, msg.id).name)
    claimed = []

    def claim_then_fail():
        claimed.append(store.claim_next(tmp_path).id)
        raise OSError(28, "no space left on device")

    _prune_before_the_mark(monkeypatch, tmp_path, lock, then=claim_then_fail)

    assert exchange.withdraw(tmp_path, msg.id, pause=None) is False
    monkeypatch.undo()
    assert claimed == [msg.id]
    assert lock.exists(), "the lock that is there now belongs to the agent that claimed the message"


def test_a_withdrawal_lock_in_a_directory_that_does_not_exist_is_not_ours(tmp_path):
    assert store.take_withdrawal_lock(tmp_path / "no-such-directory" / "x.lock") is False
    assert list(tmp_path.iterdir()) == []


def test_a_withdrawal_lock_is_ours_once(tmp_path):
    lock = tmp_path / "one.lock"
    assert store.take_withdrawal_lock(lock) is True
    assert store.take_withdrawal_lock(lock) is False
    assert store.take_lock(lock) is False


def test_an_agent_that_claims_between_the_check_and_the_withdrawal_is_waited_for(tmp_path, monkeypatch):
    """The grace check says nobody is there; the agent polls and claims before the withdrawal.

    That used to end in NO_AGENT (a 503 with Retry-After) for a message an
    agent was already answering.
    """
    msg = store.send_message(tmp_path, "q")
    clk = _Clock()
    real_present = exchange.agent_present
    answers_due = ["made it"]

    def answer(now):
        if now < 4.0:
            return
        while answers_due:
            store.post_reply(tmp_path, msg.id, answers_due.pop())

    def claim():
        store.record_agent_poll(tmp_path)
        assert store.claim_next(tmp_path).id == msg.id
        clk.on_sleep.append(answer)

    claims_due = [claim]

    def present_then_claim(root, message_id):
        seen = real_present(root, message_id)
        while claims_due:
            assert seen is False, "the check said nobody was there before the agent claimed"
            claims_due.pop()()
        return seen

    monkeypatch.setattr(exchange, "agent_present", present_then_claim)
    out = _wait(tmp_path, msg.id, clk)
    assert claims_due == []
    assert out.status == exchange.REPLIED
    assert out.reply.body == "made it"


def test_a_message_claimed_at_the_deadline_is_a_timeout_not_an_absence(tmp_path, monkeypatch):
    """At the deadline with no listener: if the withdrawal loses to a claim, an agent has the message."""
    msg = store.send_message(tmp_path, "q")
    clk = _Clock()
    real_listener = exchange.has_listener

    def no_listener_then_claim(root):
        heard = real_listener(root)
        if clk.now >= 1.0 and store.inbox_depth(root):
            assert store.claim_next(root).id == msg.id
        return heard

    monkeypatch.setattr(exchange, "has_listener", no_listener_then_claim)
    out = _wait(tmp_path, msg.id, clk, policy=exchange.WaitPolicy(timeout_s=1.0, absent_grace_s=20.0, interval_s=0.5))
    assert out.status == exchange.TIMEOUT
    assert out.waited_s == pytest.approx(1.0)


# --- #856: one reply is taken, the rest stay ----------------------------------


def test_a_second_reply_to_the_same_request_is_not_consumed_with_the_first(tmp_path):
    msg = store.send_message(tmp_path, "q")
    store.claim_next(tmp_path)
    store.post_reply(tmp_path, msg.id, "first")
    store.post_reply(tmp_path, msg.id, "second")
    out = _wait(tmp_path, msg.id, _Clock())
    assert out.status == exchange.REPLIED
    assert out.reply.body == "first"
    left = store.read_replies(tmp_path, in_reply_to=msg.id, consume=False)
    assert [reply.body for reply in left] == ["second"], "the surplus reply is still on disk to be read"


def test_read_replies_limit_stops_consuming(tmp_path):
    msg = store.send_message(tmp_path, "q")
    other = store.send_message(tmp_path, "q2")
    for body in ("a", "b", "c"):
        store.post_reply(tmp_path, msg.id, body)
    store.post_reply(tmp_path, other.id, "x")
    assert [r.body for r in store.read_replies(tmp_path, in_reply_to=msg.id, limit=2)] == ["a", "b"]
    assert [r.body for r in store.read_replies(tmp_path, consume=False)] == ["c", "x"]
    assert [r.body for r in store.read_replies(tmp_path, limit=0)] == ["c", "x"], "0 means all"
    assert store.read_replies(tmp_path, limit=1) == []


def test_wait_for_reply_takes_one_reply_and_leaves_the_next(tmp_path):
    """The operator's long-poll had the same defect: `found[0]` of everything consumed."""
    msg = store.send_message(tmp_path, "q")
    store.post_reply(tmp_path, msg.id, "first")
    store.post_reply(tmp_path, msg.id, "second")
    assert store.wait_for_reply(tmp_path, msg.id, timeout=0).body == "first"
    assert store.wait_for_reply(tmp_path, msg.id, timeout=0).body == "second"
    assert store.wait_for_reply(tmp_path, msg.id, timeout=0) is None
