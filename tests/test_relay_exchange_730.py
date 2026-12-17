"""Waiting for the agent's answer without lying about who is there (#730)."""

from __future__ import annotations

import asyncio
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
