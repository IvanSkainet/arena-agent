"""The lock of a withdrawal has its mark from the moment it has its name (#855).

Before this the lock was created empty and marked afterwards. Two things
followed from the moment in between: a mark and an unlink that both failed
left an empty lock nobody owned, and `prune` could read the lock as empty
and remove it while its owner was about to mark it.
"""

from __future__ import annotations

import errno
import os
import threading

import pytest

from arena import private_paths
from arena.relay import exchange, lifecycle, store


def _queued_file(root, message_id):
    (path,) = (root / "inbox").glob(f"*-{message_id}.json")
    return path


def _lock_of(root, message_id):
    return store.claim_lock_path(root, _queued_file(root, message_id).name)


def _claimed(root):
    return sorted(entry.name for entry in (root / "claimed").iterdir())


def _age_and_prune(root):
    for entry in (root / "claimed").iterdir():
        os.utime(entry, (1, 1))
    return store.prune(root, older_than_seconds=0, keep_recent=0)


def _no_links(monkeypatch, code=errno.ENOSYS):
    """A file system that can publish a file under a second name in no way at all."""

    def refuse(source, destination, **kwargs):
        raise OSError(code, "not supported here")

    monkeypatch.setattr(store.private_paths, "link_without_replacing", refuse)


# --------------------------------------------------------------------
# The name of the lock appears with the mark in it, or not at all.
# --------------------------------------------------------------------


def test_the_lock_does_not_exist_while_the_mark_is_written(tmp_path, monkeypatch):
    msg = store.send_message(tmp_path, "q")
    lock = _lock_of(tmp_path, msg.id)
    real_write = os.write
    seen = []

    def watch(handle, data):
        if data == store.WITHDRAWN_MARK:
            seen.append(lock.exists())
        return real_write(handle, data)

    monkeypatch.setattr(store.os, "write", watch)
    assert exchange.withdraw(tmp_path, msg.id) is True
    assert seen == [False]
    assert lock.read_bytes() == store.WITHDRAWN_MARK


def test_the_lock_is_marked_at_the_moment_it_is_published(tmp_path, monkeypatch):
    msg = store.send_message(tmp_path, "q")
    lock = _lock_of(tmp_path, msg.id)
    real_link = private_paths.link_without_replacing
    seen = []

    def watch(source, destination, **kwargs):
        seen.append((lock.exists(), source.read_bytes()))
        real_link(source, destination, **kwargs)
        seen.append((lock.exists(), lock.read_bytes()))

    monkeypatch.setattr(store.private_paths, "link_without_replacing", watch)
    assert store.take_withdrawal_lock(lock) is True
    assert seen == [(False, store.WITHDRAWN_MARK), (True, store.WITHDRAWN_MARK)]


def test_a_withdrawal_leaves_the_lock_and_nothing_else(tmp_path):
    msg = store.send_message(tmp_path, "q")
    lock = _lock_of(tmp_path, msg.id)
    assert exchange.withdraw(tmp_path, msg.id) is True
    assert _claimed(tmp_path) == [lock.name]


def test_a_withdrawal_that_finds_the_lock_of_a_claimer_changes_nothing(tmp_path):
    msg = store.send_message(tmp_path, "q")
    lock = _lock_of(tmp_path, msg.id)
    assert store.take_lock(lock)  # a claimer between its lock and its move

    assert exchange.withdraw(tmp_path, msg.id) is False
    assert lock.read_bytes() == b"", "the lock of the claimer is still an empty lock"
    assert _claimed(tmp_path) == [lock.name], "the draft is gone"


def test_two_withdrawals_of_one_message_have_one_winner(tmp_path):
    msg = store.send_message(tmp_path, "q")
    lock = _lock_of(tmp_path, msg.id)
    start = threading.Barrier(8)
    won = []

    def take():
        start.wait()
        won.append(store.take_withdrawal_lock(lock))

    threads = [threading.Thread(target=take) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(won) == [False] * 7 + [True]
    assert lock.read_bytes() == store.WITHDRAWN_MARK
    assert _claimed(tmp_path) == [lock.name]


def test_many_withdrawals_and_claims_never_give_one_message_to_both(tmp_path):
    ids = [store.send_message(tmp_path, f"q{i}").id for i in range(40)]
    start = threading.Barrier(2)
    withdrawn, claimed = [], []

    def withdraw_all():
        start.wait()
        withdrawn.extend(i for i in ids if exchange.withdraw(tmp_path, i, pause=None))

    def claim_all():
        start.wait()
        while (message := store.claim_next(tmp_path)) is not None:
            claimed.append(message.id)

    threads = [threading.Thread(target=withdraw_all), threading.Thread(target=claim_all)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    while (message := store.claim_next(tmp_path)) is not None:
        claimed.append(message.id)

    assert not set(withdrawn) & set(claimed)
    assert sorted(withdrawn + claimed) == sorted(ids)


# --------------------------------------------------------------------
# What a failure leaves behind.
# --------------------------------------------------------------------


def test_a_draft_that_was_removed_before_it_was_published_takes_nothing_back(tmp_path, monkeypatch):
    """A caller that stalls for longer than `prune` leaves an entry alone loses its draft."""
    msg = store.send_message(tmp_path, "q")
    lock = _lock_of(tmp_path, msg.id)
    real_link = private_paths.link_without_replacing

    def prune_first(source, destination, **kwargs):
        assert _age_and_prune(tmp_path)["removed"] == 1
        real_link(source, destination, **kwargs)

    monkeypatch.setattr(store.private_paths, "link_without_replacing", prune_first)
    assert exchange.withdraw(tmp_path, msg.id, pause=None) is False
    monkeypatch.undo()

    assert not lock.exists()
    assert store.claim_next(tmp_path).id == msg.id


def test_a_draft_left_by_a_crash_is_pruned_and_takes_no_message_with_it(tmp_path):
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    lock = store.claim_lock_path(tmp_path, path.name)
    lock.parent.mkdir(parents=True, exist_ok=True)
    draft = lock.with_name(lock.name + ".0123456789abcdef" + store.DRAFT_SUFFIX)
    draft.write_bytes(store.WITHDRAWN_MARK)

    assert store.claim_next(tmp_path).id == msg.id, "a draft is not a lock"
    store.send_message(tmp_path, "second")
    assert not _age_and_prune(tmp_path)["failed"]
    assert not draft.exists()
    assert store.inbox_depth(tmp_path) == 1, "pruning a draft removes no queued message"


def test_a_draft_is_not_counted_as_a_message(tmp_path):
    msg = store.send_message(tmp_path, "q")
    lock = _lock_of(tmp_path, msg.id)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.with_name(lock.name + ".0123456789abcdef" + store.DRAFT_SUFFIX).write_bytes(store.WITHDRAWN_MARK)

    snapshot = lifecycle.relay_snapshot(tmp_path)
    assert (snapshot["queued_depth"], snapshot["claimed_depth"], snapshot["outstanding_depth"]) == (1, 0, 0)


# --------------------------------------------------------------------
# The answer of `withdraw` is given after the delete was tried.
# --------------------------------------------------------------------


def _undeletable(monkeypatch, path):
    real_unlink = type(path).unlink

    def refuse(self, *args, **kwargs):
        if self != path:
            return real_unlink(self, *args, **kwargs)
        raise PermissionError(32, "the file is open in another process")

    monkeypatch.setattr(type(path), "unlink", refuse)


def test_a_file_that_stays_behind_a_marked_lock_is_taken_back(tmp_path, monkeypatch):
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    _undeletable(monkeypatch, path)
    assert exchange.withdraw(tmp_path, msg.id, pause=None) is True
    assert path.exists()
    assert store.withdrawal_holds(tmp_path, path.name) is True


def test_a_file_that_stays_with_no_marked_lock_in_front_of_it_is_not_reported_as_taken_back(tmp_path, monkeypatch):
    """The lock was taken and is gone again by the time the delete has failed: an agent can claim the message."""
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    lock = store.claim_lock_path(tmp_path, path.name)
    _undeletable(monkeypatch, path)
    real_take = store.take_withdrawal_lock

    def take_then_lose(target):
        taken = real_take(target)
        target.unlink()
        return taken

    monkeypatch.setattr(store, "take_withdrawal_lock", take_then_lose)
    assert exchange.withdraw(tmp_path, msg.id, pause=None) is False
    monkeypatch.undo()
    assert not lock.exists()
    assert store.claim_next(tmp_path).id == msg.id


def test_a_cleanup_that_took_the_file_and_its_lock_before_the_answer_is_still_a_withdrawal(tmp_path, monkeypatch):
    """The delete fails, and `prune` removes the file with its marked lock before `withdraw` looks again."""
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    lock = store.claim_lock_path(tmp_path, path.name)

    def fail_then_prune(target, pause):
        assert _age_and_prune(tmp_path) == {"removed": 1, "failed": 0, "remaining": 0}
        return False

    monkeypatch.setattr(exchange, "_remove_queued", fail_then_prune)
    assert exchange.withdraw(tmp_path, msg.id, pause=None) is True
    assert not path.exists()
    assert not lock.exists()
    assert store.claim_next(tmp_path) is None


def test_the_lock_of_a_claimer_and_no_lock_at_all_do_not_hold_a_withdrawal(tmp_path):
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    assert store.withdrawal_holds(tmp_path, path.name) is False
    assert store.take_lock(store.claim_lock_path(tmp_path, path.name))
    assert store.withdrawal_holds(tmp_path, path.name) is False


def test_a_lock_that_cannot_be_read_at_the_moment_still_holds(tmp_path, monkeypatch):
    """Windows refuses to open a file another handle holds; the lock keeps claimers out by its name all the same."""
    msg = store.send_message(tmp_path, "q")
    path = _queued_file(tmp_path, msg.id)
    lock = store.claim_lock_path(tmp_path, path.name)
    _undeletable(monkeypatch, path)
    real_read = type(lock).read_bytes

    def busy(self):
        if self == lock:
            raise PermissionError(13, "the file is open in another process")
        return real_read(self)

    monkeypatch.setattr(type(lock), "read_bytes", busy)
    assert exchange.withdraw(tmp_path, msg.id, pause=None) is True
    monkeypatch.undo()
    assert lock.read_bytes() == store.WITHDRAWN_MARK
    assert store.claim_next(tmp_path) is None


# --------------------------------------------------------------------
# File systems without hard links.
# --------------------------------------------------------------------

linux_only = pytest.mark.skipif(not hasattr(os, "O_PATH") or os.name == "nt", reason="renameat2 is a Linux call")


@linux_only
def test_where_links_are_refused_the_draft_is_renamed_without_replacing(tmp_path, monkeypatch):
    """Android refuses `link()` for application data; the draft is then moved with RENAME_NOREPLACE."""

    def refused(source, destination, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(private_paths, "_os_link", refused)
    msg = store.send_message(tmp_path, "q")
    lock = _lock_of(tmp_path, msg.id)

    assert store.take_withdrawal_lock(lock) is True
    assert lock.read_bytes() == store.WITHDRAWN_MARK
    assert _claimed(tmp_path) == [lock.name]
    assert store.take_withdrawal_lock(lock) is False
    assert _claimed(tmp_path) == [lock.name]


@linux_only
def test_where_links_are_refused_the_lock_of_a_claimer_is_not_replaced(tmp_path, monkeypatch):
    def refused(source, destination, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(private_paths, "_os_link", refused)
    msg = store.send_message(tmp_path, "q")
    lock = _lock_of(tmp_path, msg.id)
    assert store.take_lock(lock)

    assert exchange.withdraw(tmp_path, msg.id) is False
    assert lock.read_bytes() == b""
    assert _claimed(tmp_path) == [lock.name]


windows_only = pytest.mark.skipif(os.name != "nt", reason="os.rename refuses an existing file on Windows only")
posix_only = pytest.mark.skipif(os.name == "nt", reason="Windows publishes the draft with os.rename")


@windows_only
def test_with_no_links_windows_publishes_the_draft_with_a_rename(tmp_path, monkeypatch):
    _no_links(monkeypatch)
    msg = store.send_message(tmp_path, "q")
    lock = _lock_of(tmp_path, msg.id)

    assert exchange.withdraw(tmp_path, msg.id) is True
    assert lock.read_bytes() == store.WITHDRAWN_MARK
    assert _claimed(tmp_path) == [lock.name]
    assert store.take_withdrawal_lock(lock) is False
    assert lock.read_bytes() == store.WITHDRAWN_MARK
    assert _claimed(tmp_path) == [lock.name]


@posix_only
def test_with_no_way_to_publish_a_draft_nothing_is_taken_back_and_no_lock_is_made(tmp_path, monkeypatch):
    """No lock that is created empty and marked afterwards: the message stays in the queue for an agent."""
    _no_links(monkeypatch)
    msg = store.send_message(tmp_path, "q")
    lock = _lock_of(tmp_path, msg.id)

    assert exchange.withdraw(tmp_path, msg.id) is False
    assert not lock.exists()
    assert not _claimed(tmp_path), "the draft is gone as well"
    assert store.claim_next(tmp_path).id == msg.id


def test_with_no_way_to_publish_a_draft_the_lock_of_a_claimer_is_not_replaced(tmp_path, monkeypatch):
    _no_links(monkeypatch)
    msg = store.send_message(tmp_path, "q")
    lock = _lock_of(tmp_path, msg.id)
    assert store.take_lock(lock)

    assert exchange.withdraw(tmp_path, msg.id) is False
    assert lock.read_bytes() == b""
    assert _claimed(tmp_path) == [lock.name]


def test_the_rename_that_windows_falls_back_to_is_tried_only_there(tmp_path, monkeypatch):
    """`os.rename` replaces an existing file on POSIX, so it must never publish a lock there."""
    _no_links(monkeypatch)
    renamed = []
    real_rename = os.rename

    def watch(source, destination, **kwargs):
        renamed.append(os.fspath(destination))
        return real_rename(source, destination, **kwargs)

    monkeypatch.setattr(store.os, "rename", watch)
    msg = store.send_message(tmp_path, "q")
    lock = _lock_of(tmp_path, msg.id)
    assert store.take_withdrawal_lock(lock) is (os.name == "nt")
    assert (os.fspath(lock) in renamed) is (os.name == "nt")
