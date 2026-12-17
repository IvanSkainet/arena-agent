"""Named relay channels (#730): a channel is a sub-mailbox, nothing more."""

from __future__ import annotations

import hashlib
import re
import threading
from pathlib import Path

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


DEVICE_NAMES = ["con", "prn", "aux", "nul", "com0", "com1", "com9", "lpt0", "lpt1", "lpt9"]


@pytest.mark.parametrize("name", DEVICE_NAMES + ["CON", " Nul "])
def test_a_windows_device_name_is_refused_as_a_channel(name, tmp_path):
    """`con` passes the character rule and cannot be a directory on Windows (#856)."""
    with pytest.raises(ValueError, match="device name on Windows"):
        channels.normalize_channel(name)
    with pytest.raises(ValueError, match="device name on Windows"):
        channels.channel_root(tmp_path, name)


@pytest.mark.parametrize("name", ["cons", "con1", "com10", "lpt", "null", "aux-1", "com", "console"])
def test_a_name_that_only_resembles_a_device_is_a_channel(name):
    assert channels.normalize_channel(name) == name
    assert channels.slug_channel(name) == name


@pytest.mark.parametrize("label", DEVICE_NAMES + ["NUL", "Com1"])
def test_a_model_called_like_a_device_gets_a_channel_it_can_have(label):
    got = channels.slug_channel(label)
    assert got.startswith(label.lower() + "-")
    assert channels.normalize_channel(got) == got
    assert channels.slug_channel(label) == got


@pytest.mark.parametrize("label", ["team_", "team-", "a-", "x_", "0-_-", "ab__"])
def test_a_channel_name_that_ends_in_a_separator_is_still_that_channel(label):
    """`team_` is a valid channel; folding it sent the gateway to another mailbox than the agent polled (#856)."""
    assert channels.normalize_channel(label) == label
    assert channels.slug_channel(label) == label


def test_the_documented_folding_example_is_what_the_code_returns():
    """docs/RELAY.md and CHANGELOG.md quote this value; a made-up digest selects another mailbox (#856)."""
    assert channels.slug_channel("gateway/Andy.v2") == "andy-v2-26d9513a"
    assert channels.slug_channel("andy-v2-26d9513a") == "andy-v2-26d9513a"


@pytest.mark.parametrize("document", ["docs/RELAY.md", "CHANGELOG.md", "arena/relay/channels.py"])
def test_every_place_that_quotes_the_folding_example_quotes_the_real_digest(document):
    """The test above pins the code; this one reads the three texts that repeat the value."""
    text = (Path(__file__).resolve().parents[1] / document).read_text(encoding="utf-8")
    quoted = set(re.findall(r"andy-v2-[0-9a-f]{8}", text))
    assert quoted == {channels.slug_channel("gateway/Andy.v2")}


def _symlink_or_skip(link, target):
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:  # Windows without the privilege
        pytest.skip(f"cannot create a symlink here: {exc}")


def _junction_or_skip(link, target):
    """A directory junction: the link Windows lets any user make."""
    winapi = pytest.importorskip("_winapi", reason="junctions are a Windows thing")
    try:
        winapi.CreateJunction(str(target), str(link))
    except (AttributeError, OSError) as exc:
        pytest.skip(f"cannot create a junction here: {exc}")


def test_a_channel_directory_that_is_a_junction_is_refused(tmp_path):
    root = tmp_path / "relay"
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / channels.CHANNELS_DIR).mkdir(parents=True)
    _junction_or_skip(root / channels.CHANNELS_DIR / "bot", outside)
    with pytest.raises(ValueError, match="channel 'bot' is refused"):
        channels.channel_root(root, "bot")


def _ask_until(stop, root, refusals):
    while not stop.is_set():
        try:
            channels.channel_root(root, "andy")
        except ValueError as exc:
            refusals.append(str(exc))


def test_a_channel_that_is_being_created_is_not_taken_for_a_link(tmp_path):
    """An agent polls a channel in the moment the first request to it makes the directories."""
    # On Windows `Path.resolve` gives such a path in the extended-length
    # spelling, and a check that compared resolved paths answered that poll
    # with "is refused": two to seven tests of the gateway failed on every
    # Windows job. Elsewhere this test cannot fail and only says what must
    # stay true.
    refusals = []
    for index in range(40):
        root = tmp_path / f"relay{index}"
        root.mkdir()
        stop = threading.Event()
        asker = threading.Thread(target=_ask_until, args=(stop, root, refusals))
        asker.start()
        (root / channels.CHANNELS_DIR / "andy" / "inbox").mkdir(parents=True)
        stop.set()
        asker.join()
    assert refusals == []


def test_a_channel_directory_that_is_a_link_out_of_the_relay_is_refused(tmp_path):
    root = tmp_path / "relay"
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / channels.CHANNELS_DIR).mkdir(parents=True)
    _symlink_or_skip(root / channels.CHANNELS_DIR / "bot", outside)
    with pytest.raises(ValueError, match="channel 'bot' is refused"):
        channels.channel_root(root, "bot")
    assert list(outside.iterdir()) == []
    assert channels.list_channels(root) == []


def test_a_channel_directory_that_is_a_link_to_another_channel_is_refused(tmp_path):
    """Two names, one mailbox: the cross-talk channels exist to prevent."""
    real = channels.channel_root(tmp_path, "real")
    real.mkdir(parents=True)
    _symlink_or_skip(tmp_path / channels.CHANNELS_DIR / "alias", real)
    with pytest.raises(ValueError, match="channel 'alias' is refused"):
        channels.channel_root(tmp_path, "alias")
    assert channels.channel_root(tmp_path, "real") == real
    assert channels.list_channels(tmp_path) == ["real"]


def test_a_channels_directory_that_is_itself_a_link_is_refused(tmp_path):
    root = tmp_path / "relay"
    root.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _symlink_or_skip(root / channels.CHANNELS_DIR, elsewhere)
    with pytest.raises(ValueError, match="channel 'bot' is refused"):
        channels.channel_root(root, "bot")


def test_a_relay_root_reached_through_a_link_still_works(tmp_path):
    """Only the channel's own place is checked; where the root lives is the operator's business."""
    real_root = tmp_path / "real"
    real_root.mkdir()
    link_root = tmp_path / "link"
    _symlink_or_skip(link_root, real_root)
    got = channels.channel_root(link_root, "bot")
    assert got == link_root / channels.CHANNELS_DIR / "bot"
    store.send_message(got, "hello")
    assert channels.list_channels(link_root) == ["bot"]
    assert (real_root / channels.CHANNELS_DIR / "bot" / "inbox").is_dir()


def test_a_channel_that_does_not_exist_yet_is_not_created_by_asking_for_its_root(tmp_path):
    got = channels.channel_root(tmp_path, "later")
    assert not got.exists()
    assert channels.list_channels(tmp_path) == []


def test_list_channels_reports_a_directory_it_cannot_read(tmp_path):
    """An empty list would say "nothing exists" when the truth is "could not look" (#856)."""
    (tmp_path / channels.CHANNELS_DIR).write_text("a file where the directory should be", encoding="utf-8")
    with pytest.raises(OSError):
        channels.list_channels(tmp_path)


def test_list_channels_leaves_out_names_no_caller_could_use(tmp_path):
    base = tmp_path / channels.CHANNELS_DIR
    for name in ("ok", "UPPER", "con-1", "x" * 33, ".hidden"):
        (base / name).mkdir(parents=True)
    (base / "note.txt").write_text("stray", encoding="utf-8")
    assert channels.list_channels(tmp_path) == ["con-1", "ok"]
