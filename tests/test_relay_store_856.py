"""The mailbox rules that the review of #856 changed.

A question may grant its answer more room than an operator note gets, a
reader that only looks creates nothing, and one reply is taken per question.
"""

from __future__ import annotations

import json

import pytest

from arena.relay import lifecycle, store


@pytest.fixture(name="root")
def _root(tmp_path):
    return tmp_path / "relay"


def _claimed(root, body="question", meta=None):
    sent = store.send_message(root, body, store.Envelope(meta=meta))
    assert store.claim_next(root).id == sent.id
    return sent.id


def _tree(root):
    return sorted(str(path.relative_to(root)) for path in root.rglob("*")) if root.exists() else []


# --- the size of a reply ---------------------------------------------------------


def test_a_reply_may_be_as_long_as_the_question_granted(root):
    message_id = _claimed(root, meta={"reply_max_bytes": 200_000})
    with pytest.raises(ValueError, match=r"^reply is 200001 bytes; cap is 200000$"):
        store.post_reply(root, message_id, "x" * 200_001)
    reply = store.post_reply(root, message_id, "x" * 200_000)
    assert store.read_replies(root, in_reply_to=message_id)[0].id == reply.id


def test_a_grant_is_capped_whatever_the_question_says(root):
    message_id = _claimed(root, meta={"reply_max_bytes": 10**12})
    ceiling = store.MAX_GRANTED_REPLY_BYTES
    assert ceiling == 1024 * 1024
    with pytest.raises(ValueError, match=rf"^reply is {ceiling + 1} bytes; cap is {ceiling}$"):
        store.post_reply(root, message_id, "x" * (ceiling + 1))
    store.post_reply(root, message_id, "x" * ceiling)


@pytest.mark.parametrize("grant", [None, True, "200000", 200000.0, -5, 0, [200000]])
def test_a_grant_that_is_not_a_positive_whole_number_grants_nothing(root, grant):
    message_id = _claimed(root, meta={"reply_max_bytes": grant})
    with pytest.raises(ValueError, match=rf"cap is {store.MAX_BODY_BYTES}$"):
        store.post_reply(root, message_id, "x" * (store.MAX_BODY_BYTES + 1))
    store.post_reply(root, message_id, "x" * store.MAX_BODY_BYTES)


def test_a_grant_smaller_than_the_default_does_not_shrink_the_reply(root):
    message_id = _claimed(root, meta={"reply_max_bytes": 10})
    store.post_reply(root, message_id, "x" * store.MAX_BODY_BYTES)


def test_the_grant_of_one_question_is_not_the_grant_of_another(root):
    generous = _claimed(root, "first", meta={"reply_max_bytes": 200_000})
    plain = _claimed(root, "second")
    with pytest.raises(ValueError, match=rf"cap is {store.MAX_BODY_BYTES}$"):
        store.post_reply(root, plain, "x" * 100_000)
    store.post_reply(root, generous, "x" * 100_000)


def test_a_reply_to_a_question_nobody_claimed_gets_the_default_cap(root):
    sent = store.send_message(root, "still queued", store.Envelope(meta={"reply_max_bytes": 200_000}))
    with pytest.raises(ValueError, match=rf"cap is {store.MAX_BODY_BYTES}$"):
        store.post_reply(root, sent.id, "x" * 100_000)


def test_an_explicit_cap_of_the_replier_still_counts(root):
    message_id = _claimed(root)
    store.post_reply(root, message_id, "x" * 100_000, store.Envelope(sender="agent", max_bytes=150_000))


# --- where the grant is read from -------------------------------------------------


def _claimed_file(root, message_id):
    (path,) = (root / "claimed").glob(f"*-{message_id}.json")
    return path


def test_the_grant_is_read_past_a_corrupt_file_and_a_file_that_lies_about_its_id(root):
    message_id = _claimed(root, meta={"reply_max_bytes": 100_000})
    claimed = root / "claimed"
    (claimed / f"00000000000000000000-{message_id}.json").write_text("{not json", encoding="utf-8")
    (claimed / f"00000000000000000001-{message_id}.json").write_text(
        json.dumps({"id": "f" * 12, "meta": {"reply_max_bytes": 900_000}}), encoding="utf-8"
    )
    (claimed / f"00000000000000000002-{message_id}.json").write_text(json.dumps(["a", "list"]), encoding="utf-8")
    with pytest.raises(ValueError, match=r"^reply is 100001 bytes; cap is 100000$"):
        store.post_reply(root, message_id, "x" * 100_001)
    store.post_reply(root, message_id, "x" * 100_000)


def test_a_question_whose_meta_is_not_an_object_grants_nothing(root):
    message_id = _claimed(root)
    path = _claimed_file(root, message_id)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["meta"] = "text"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match=rf"cap is {store.MAX_BODY_BYTES}$"):
        store.post_reply(root, message_id, "x" * (store.MAX_BODY_BYTES + 1))


def test_a_reply_to_an_id_that_is_not_an_id_is_refused_before_anything_is_looked_up(root):
    for bad in ("../../etc", "*", "not-an-id"):
        with pytest.raises(ValueError):
            store.post_reply(root, bad, "x")
    assert _tree(root) == []


def test_a_reply_file_that_is_not_an_object_does_not_block_the_replies_after_it(root):
    """Read without a filter, a file holding a JSON list raised AttributeError and no reply could be read."""
    message_id = _claimed(root)
    replies = root / "replies"
    replies.mkdir(exist_ok=True)
    stray = replies / "00000000000000000000-aaaaaaaaaaaa.json"
    stray.write_text('["not", "a", "reply"]', encoding="utf-8")
    empty = replies / "00000000000000000001-bbbbbbbbbbbb.json"
    empty.write_text("{}", encoding="utf-8")
    reply = store.post_reply(root, message_id, "the real one")

    assert [found.id for found in store.read_replies(root, consume=False)] == [reply.id]
    assert [found.id for found in store.read_replies(root)] == [reply.id]
    assert stray.exists(), "malformed history is passed over, not deleted"
    assert empty.exists()


# --- looking creates nothing ------------------------------------------------------


def test_reading_an_unused_mailbox_creates_no_directories(root):
    assert store.inbox_depth(root) == 0
    assert store.read_replies(root) == []
    assert store.read_replies(root, in_reply_to="0" * 12, consume=False) == []
    assert store.wait_for_reply(root, "0" * 12, timeout=0) is None
    assert lifecycle.outstanding_depth(root) == 0
    assert store.list_messages(root) == []
    assert store.prune(root) == {"removed": 0, "failed": 0, "remaining": 0}
    assert lifecycle.relay_snapshot(root)["messages"] == []
    assert _tree(root) == []


def test_mailbox_paths_names_the_directories_mailbox_dirs_creates(root):
    assert store.mailbox_paths(root) == (root / "inbox", root / "claimed", root / "replies")
    assert _tree(root) == []
    assert store.mailbox_dirs(root) == store.mailbox_paths(root)
    assert _tree(root) == ["claimed", "inbox", "replies"]


# --- one reply per question -------------------------------------------------------


def test_reading_with_a_limit_takes_the_oldest_and_leaves_the_rest(root):
    message_id = _claimed(root)
    first = store.post_reply(root, message_id, "first")
    second = store.post_reply(root, message_id, "second")
    taken = store.read_replies(root, in_reply_to=message_id, limit=1)
    assert [reply.id for reply in taken] == [first.id]
    left = store.read_replies(root, in_reply_to=message_id, consume=False)
    assert [reply.id for reply in left] == [second.id], "the reply that was not returned was not deleted"


def test_waiting_for_a_reply_consumes_only_the_one_it_returns(root):
    message_id = _claimed(root)
    store.post_reply(root, message_id, "first")
    store.post_reply(root, message_id, "second")
    assert store.wait_for_reply(root, message_id, timeout=0).body == "first"
    assert store.wait_for_reply(root, message_id, timeout=0).body == "second"
    assert store.wait_for_reply(root, message_id, timeout=0) is None


def test_reading_without_a_limit_still_takes_everything(root):
    message_id = _claimed(root)
    for body in ("a", "b", "c"):
        store.post_reply(root, message_id, body)
    assert [reply.body for reply in store.read_replies(root, in_reply_to=message_id)] == ["a", "b", "c"]
    assert store.read_replies(root, in_reply_to=message_id) == []


# --- the lock both claim paths share ----------------------------------------------


def test_take_lock_is_true_once(root):
    root.mkdir()
    lock = root / "one.lock"
    assert store.take_lock(lock) is True
    assert store.take_lock(lock) is False
    assert lock.read_bytes() == b""


def test_take_lock_in_a_directory_that_does_not_exist_is_not_ours(root):
    assert store.take_lock(root / "missing" / "one.lock") is False
    assert _tree(root) == []


def test_the_claim_lock_sits_beside_the_claimed_message(root):
    assert store.claim_lock_path(root, "0001-abc.json") == root / "claimed" / "0001-abc.json.lock"
