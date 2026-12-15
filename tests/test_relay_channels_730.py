"""Named relay channels (#730): a channel is a sub-mailbox, nothing more."""

from __future__ import annotations

import hashlib

import pytest

from arena.relay import channels, store


def test_empty_name_is_the_original_mailbox(tmp_path):
    assert channels.channel_root(tmp_path) == tmp_path
    assert channels.channel_root(tmp_path, "") == tmp_path
    assert channels.channel_root(tmp_path, None) == tmp_path


def test_named_channel_lives_under_channels_dir(tmp_path):
    assert channels.channel_root(tmp_path, "Andy") == tmp_path / "channels" / "andy"


@pytest.mark.parametrize("bad", ["../x", "a/b", "a\\b", ".", "..", "-lead", "_lead", "a b", "x" * 33, "ж"])
def test_names_that_could_escape_or_confuse_are_refused(tmp_path, bad):
    with pytest.raises(ValueError, match="channel must be"):
        channels.channel_root(tmp_path, bad)


@pytest.mark.parametrize("good", ["a", "a1", "andy-v2", "bot_1", "x" * 32, "0day"])
def test_plain_slugs_are_accepted(good):
    assert channels.normalize_channel(good) == good


def test_channels_do_not_see_each_other(tmp_path):
    one = channels.channel_root(tmp_path, "one")
    two = channels.channel_root(tmp_path, "two")
    store.send_message(one, "for one")
    assert store.claim_next(two) is None
    assert store.claim_next(tmp_path) is None
    assert store.claim_next(one).body == "for one"


def test_list_channels_is_sorted_and_ignores_strays(tmp_path):
    assert channels.list_channels(tmp_path) == []
    for name in ("zeta", "alpha"):
        store.send_message(channels.channel_root(tmp_path, name), "x")
    (tmp_path / "channels" / "Not A Channel").mkdir()
    (tmp_path / "channels" / "file").write_text("x", encoding="utf-8")
    assert channels.list_channels(tmp_path) == ["alpha", "zeta"]


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("andy", "andy"),
        ("gpt-4o", "gpt-4o"),
        ("andy-v2", "andy-v2"),
        ("0day", "0day"),
        ("x" * 32, "x" * 32),
    ],
)
def test_a_label_that_is_already_a_channel_keeps_its_name(label, expected):
    assert channels.slug_channel(label) == expected


@pytest.mark.parametrize(
    ("label", "prefix"),
    [
        ("gateway/Andy.v2", "andy-v2"),
        ("openai/gpt-5.4-mini", "gpt-5-4-mini"),
        ("  Mixed Case  ", "mixed-case"),
        ("a" * 40, "a" * 23),
        ("x" * 31 + "-y", "x" * 23),
    ],
)
def test_a_folded_label_becomes_a_valid_channel_with_that_prefix(label, prefix):
    slug = channels.slug_channel(label)
    assert slug.startswith(f"{prefix}-")
    assert channels.normalize_channel(slug) == slug


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("", "agent"),
        (None, "agent"),
        ("///", "agent"),
        ("--", "agent"),
        ("ж", "agent"),
    ],
)
def test_a_label_with_nothing_usable_in_it_falls_back(label, expected):
    assert channels.slug_channel(label) == expected


def test_labels_that_fold_to_the_same_words_get_different_channels():
    """A shared mailbox is the cross-talk channels exist to prevent."""
    pairs = (
        ("foo.bar", "foo-bar"),  # both fold to "foo-bar"
        ("gateway/Andy.v2", "tool/Andy.v2"),  # the path segment used to be dropped
        ("a" * 40, "a" * 39 + "b"),  # both cut at 32 characters
        ("Andy.", "andy"),  # both fold to "andy"
        ("  Mixed Case  ", "mixed-case"),  # the padded one used to equal the clean one
    )
    for left, right in pairs:
        first, second = channels.slug_channel(left), channels.slug_channel(right)
        assert first != second, (left, right, first)
        assert len(first) <= channels.MAX_CHANNEL_LEN
        assert channels.normalize_channel(first) == first
        assert channels.normalize_channel(second) == second


def test_the_same_label_always_gets_the_same_channel():
    """The suffix is a function of the label, so an agent can poll a lane again."""
    def expected(label: str) -> str:
        folded = label.strip().lower()
        digest = hashlib.blake2b(folded.encode("utf-8", "surrogatepass"), digest_size=4).hexdigest()
        return f"andy-v2-{digest}"

    assert channels.slug_channel("gateway/Andy.v2") == expected("gateway/andy.v2")
    assert channels.slug_channel("gateway/Andy.v2") == channels.slug_channel(" gateway/ANDY.v2 ")


def test_slug_fallback_is_configurable():
    assert channels.slug_channel("", fallback="other") == "other"


@pytest.mark.parametrize("blank", [" ", "   ", "\t", "\n"])
def test_a_blank_channel_does_not_reach_the_operators_own_queue(blank, tmp_path):
    """`""` is the root mailbox; whitespace-only text is a client mistake."""
    with pytest.raises(ValueError, match="blank"):
        channels.normalize_channel(blank)
    with pytest.raises(ValueError, match="blank"):
        channels.channel_root(tmp_path, blank)


def test_nothing_still_reaches_the_root_by_accident(tmp_path):
    assert channels.channel_root(tmp_path, "") == tmp_path
    assert channels.channel_root(tmp_path, None) == tmp_path
    assert channels.channel_root(tmp_path, "probe") == tmp_path / "channels" / "probe"
