"""Taking a queued message back: one lock decides between the withdrawal and the claim (#856)."""

from __future__ import annotations

import contextlib
import inspect
import os
import threading
import time

import pytest

from arena.relay import exchange, store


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
        if self != path:  # the draft of the lock is deleted too (#855); this is about the queued file
            return real_unlink(self, *args, **kwargs)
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


def test_a_withdrawal_that_cannot_write_its_mark_never_makes_a_lock(tmp_path, monkeypatch):
    """Before #855 a mark and an unlink that both failed left an empty lock, and the message could not be claimed."""
    msg = store.send_message(tmp_path, "q")
    lock = store.claim_lock_path(tmp_path, _queued_file(tmp_path, msg.id).name)
    _undeletable(monkeypatch, lock)
    _unmarkable(monkeypatch)

    assert exchange.withdraw(tmp_path, msg.id, pause=None) is False
    monkeypatch.undo()
    assert not lock.exists()
    assert store.claim_next(tmp_path).id == msg.id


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


def test_a_prune_while_the_mark_is_written_finds_no_lock_to_remove(tmp_path, monkeypatch):
    """Before #855 the lock was empty at this moment, and a prune of everything could remove it."""
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    _undeletable(monkeypatch, path)
    _prune_before_the_mark(monkeypatch, tmp_path, store.claim_lock_path(tmp_path, path.name))

    assert exchange.withdraw(tmp_path, msg.id, pause=None) is True
    monkeypatch.undo()
    assert store.claim_next(tmp_path) is None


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
