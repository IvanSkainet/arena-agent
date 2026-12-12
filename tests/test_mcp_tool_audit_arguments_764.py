"""What the audit copy of the arguments of a tool call keeps, and what it leaves out (#764)."""
from __future__ import annotations

import json
import secrets

import pytest

from arena.mcp.call_audit import bounded_request_id, sanitize_tool_arguments
from arena.observability.redact import register_literal_secret


def test_nested_arguments_lose_credentials_and_payloads():
    args = {
        "auth": {"type": "bearer", "value": "literal-private-token"},
        "headers": {"X-Api-Key": "header-secret", "Cookie": "session-cookie", "X-Trace": "plain-looking-value"},
        "files": [{"path": "note.txt", "content": "file contents"}],
        "runs": [{"code": "print('private')"}],
    }

    sanitized = sanitize_tool_arguments(args)

    assert sanitized["auth"] == "<redacted>"
    # Every header value goes, the one under a harmless name too: only the branch for `headers` hides that one.
    assert sanitized["headers"] == {"X-Api-Key": "<redacted>", "Cookie": "<redacted>", "X-Trace": "<redacted>"}
    assert sanitized["files"][0] == {"path": "note.txt", "content": "<omitted:13 chars>"}
    assert sanitized["runs"][0]["code"].startswith("<omitted:")


@pytest.mark.parametrize(("tool_arguments", "kept", "gone"), [
    # fs.edit: both snippets are file content.
    ({"path": "a.txt", "old_text": "PRIVATE before", "new_text": "PRIVATE after"}, "a.txt", ("old_text", "new_text")),
    # net.http: `json` is the request body under another name.
    ({"url": "https://example.test/", "json": {"note": "PRIVATE body"}}, "https://example.test/", ("json",)),
    # scenario.save: `yaml` is the legacy alias of `source`.
    ({"name": "nightly", "yaml": "steps:\n  - PRIVATE"}, "nightly", ("yaml",)),
])
def test_an_argument_that_carries_content_under_another_name_is_omitted(tool_arguments, kept, gone):
    sanitized = sanitize_tool_arguments(tool_arguments)

    assert kept in sanitized.values()
    assert "PRIVATE" not in repr(sanitized)
    for key in gone:
        assert sanitized[key].startswith("<omitted:")


def test_the_environment_given_to_a_server_loses_every_value():
    # mcp.add: `DATABASE_URL` does not look like a credential by its name and holds one.
    env = {"DATABASE_URL": "postgres://u:PRIVATE@h/db", "DEBUG": "1"}
    sanitized = sanitize_tool_arguments({"name": "db", "env": env})

    assert sanitized == {"name": "db", "env": {"DATABASE_URL": "<redacted>", "DEBUG": "<redacted>"}}


@pytest.mark.parametrize("key", [
    "auth", "basic_auth", "Authorization", "authToken", "x-authorized-by", "author_token",
    "authorisation", "Authorised-By", "authorizing_key",
    "private-key", "Private Key", "x-api-key",
    "passwd", "db_pwd", "jwt", "access_key", "aws-access-key-id", "ssh_key", "signing_key", "encryption_key",
])
def test_a_key_that_names_a_credential_loses_its_value(key):
    assert sanitize_tool_arguments({key: "value"}) == {key: "<redacted>"}


@pytest.mark.parametrize("key", ["author", "authors", "co_author", "authority", "author_isbn"])
def test_an_author_is_not_a_credential(key):
    assert sanitize_tool_arguments({key: "Ivan"}) == {key: "Ivan"}


@pytest.mark.parametrize("key", ["session", "session_id", "key", "keys", "cwd", "open_key"])
def test_an_argument_that_names_something_else_is_kept(key):
    # `session` is the name of a browser session, `key` a keyboard key or the key of a memory entry.
    assert sanitize_tool_arguments({key: "default"}) == {key: "default"}


def test_a_string_is_redacted_before_it_is_clipped():
    secret = secrets.token_urlsafe(32)
    register_literal_secret(secret, kind="test-secret")

    sanitized = sanitize_tool_arguments({"description": "x" * 1990 + secret})

    assert secret not in sanitized["description"]
    assert "<redacted" in sanitized["description"]
    assert "<truncated" in sanitized["description"]


def test_a_deep_argument_tree_is_cut_at_the_depth_limit():
    tree: dict = {"leaf": "bottom"}
    for _ in range(30):
        tree = {"next": tree}

    text = json.dumps(sanitize_tool_arguments(tree))

    assert "<omitted:depth limit>" in text
    assert "bottom" not in text
    assert text.count("next") == 8


def test_a_long_key_is_cut_with_a_mark():
    assert sanitize_tool_arguments({"k" * 300: 1}) == {"k" * 256 + "...<truncated 44>": 1}


def test_keys_that_become_one_once_redacted_all_keep_their_values():
    # The secret is used as a key below. Digits only: random letters spell `key` or `pwd` once in a few hundred
    # tries, and the key would then lose its value as the name of a credential.
    secret = "9" + str(secrets.randbits(128))
    # The kind is in the marker, and a key with `secret` in it would lose its value.
    register_literal_secret(secret, kind="test-literal")
    marker = sanitize_tool_arguments({"note": secret})["note"]

    # The third key redacts to the first, and the suffix it would get is the second.
    sanitized = sanitize_tool_arguments({marker: 1, f"{marker}#2": 2, secret: 3})

    assert sanitized == {marker: 1, f"{marker}#2": 2, f"{marker}#3": 3}


def test_a_wide_argument_tree_is_cut_at_the_node_budget():
    wide_list = sanitize_tool_arguments({"items": list(range(5000))})["items"]
    wide_map = sanitize_tool_arguments({f"k{index}": index for index in range(5000)})

    assert len(wide_list) == 255
    assert wide_list[-1] == "<omitted:node limit>"
    assert len(wide_map) == 256
    assert wide_map["<omitted>"] == "<omitted:node limit>"


@pytest.mark.parametrize("value", [[["X-Upstream", "plain"]], [{"name": "DEBUG", "value": "1"}], "A=1", ("a", "b")])
@pytest.mark.parametrize("mapping", ["headers", "env"])
def test_headers_and_env_that_are_not_an_object_are_redacted_whole(mapping, value):
    assert sanitize_tool_arguments({"request": {mapping: value}}) == {"request": {mapping: "<redacted>"}}


@pytest.mark.parametrize("mapping", ["headers", "env"])
def test_a_wide_mapping_of_redacted_values_is_cut_at_the_node_budget(mapping):
    # Its values are never visited, so the budget has to be charged where they are redacted.
    wide = sanitize_tool_arguments({mapping: {f"X-{index}": "v" for index in range(5000)}})[mapping]

    assert len(wide) == 255
    assert wide.pop("<omitted>") == "<omitted:node limit>"
    assert set(wide.values()) == {"<redacted>"}


def test_the_marker_of_the_node_limit_does_not_replace_an_argument():
    arguments = {"<omitted>": "kept", **{f"k{index}": index for index in range(400)}}

    sanitized = sanitize_tool_arguments(arguments)

    assert sanitized["<omitted>"] == "kept"
    assert sanitized["<omitted>#255"] == "<omitted:node limit>"
    assert len(sanitized) == 256


@pytest.mark.parametrize("key", ["arguments", "args", "test_arguments", "Arguments"])
def test_the_arguments_handed_on_to_another_tool_are_recorded_by_name_only(key):
    # mcp.ext_call: the names under `arguments` are those of a tool of an external server, and `note` may be
    # a page of a diary.
    forwarded = {"note": "PRIVATE diary entry", "cookie": "sid=PRIVATE", "n": 5, "nested": {"more": "PRIVATE"}}

    sanitized = sanitize_tool_arguments({"server": "notes", "tool": "write_note", key: forwarded})

    assert sanitized == {"server": "notes", "tool": "write_note", key: {
        "note": "<omitted:19 chars>", "cookie": "<redacted>", "n": "<omitted:payload>", "nested": "<omitted:payload>",
    }}


def test_the_arguments_of_a_step_are_recorded_by_name_only():
    # mission.autopilot_start, scenario.promote_from_run: a step names a tool and carries the arguments for it.
    steps = [
        {"id": "one", "tool": "custom.diary", "arguments": {"note": "PRIVATE"}},
        {"id": "two", "tool": "fs.list", "arguments": {"path": "."}},
    ]

    sanitized = sanitize_tool_arguments({"goal": "keep a diary", "steps": steps})

    assert sanitized == {"goal": "keep a diary", "steps": [
        {"id": "one", "tool": "custom.diary", "arguments": {"note": "<omitted:7 chars>"}},
        {"id": "two", "tool": "fs.list", "arguments": {"path": "<omitted:1 chars>"}},
    ]}


def test_a_command_line_under_the_name_of_forwarded_arguments_is_kept():
    # skill.run, mcp.add: `args` is a list of words there, not the arguments of a tool.
    assert sanitize_tool_arguments({"name": "s", "args": ["-y", "package"]}) == {"name": "s", "args": ["-y", "package"]}


def test_the_value_of_a_credential_flag_in_a_command_line_is_redacted():
    # mcp.add: `args` is the command line of the server it registers.
    words = [
        "-y", "server-package", "--password", "correct horse battery staple", "--api-key=abc123",
        "--port", "8080", "--token", 1234, "--verbose", "--name=db", "last",
        # A value that begins with a dash and spells a credential flag is a value all the same, and so is the
        # word after it, which may be the value of the flag it spells.
        "--password", "--token-private-value", "after", "kept",
    ]

    sanitized = sanitize_tool_arguments({"name": "db", "command": "npx", "args": words})

    assert sanitized["args"] == [
        "-y", "server-package", "--password", "<redacted>", "--api-key=<redacted>",
        "--port", "8080", "--token", "<redacted>", "--verbose", "--name=db", "last",
        "--password", "<redacted>", "<redacted>", "kept",
    ]


@pytest.mark.parametrize("flag", [
    "--pass", "-pass", "--PASS", "--db-pass", "--smtp_pass", "--pass-phrase", "--passcode",
])
def test_a_flag_spelled_pass_names_a_credential(flag):
    recorded = sanitize_tool_arguments({"name": "s", "args": [flag, "hunter2", f"{flag}=hunter2", "kept"]})

    assert recorded["args"] == [flag, "<redacted>", f"{flag}=<redacted>", "kept"]


@pytest.mark.parametrize("key", ["pass", "Pass", "db_pass", "smtp-pass", "userPass", "passcode"])
def test_an_argument_named_pass_is_a_credential(key):
    assert sanitize_tool_arguments({key: "hunter2"}) == {key: "<redacted>"}


@pytest.mark.parametrize("key", [
    "bypass", "passthrough", "passes", "passed", "compass", "passive", "passenger", "passport_country", "PASSED",
    "password_hint_shown", "pass_through",
])
def test_a_word_that_only_holds_pass_is_judged_by_the_rest_of_it(key):
    # `password_hint_shown` is redacted, by `password`, and `pass_through` because `pass` stands alone in it;
    # the others are not credentials.
    expected = "<redacted>" if key in {"password_hint_shown", "pass_through"} else "value"
    assert sanitize_tool_arguments({key: "value"}) == {key: expected}
    assert sanitize_tool_arguments({"args": [f"--{key}", "value"]})["args"] == [f"--{key}", expected]


def test_forwarded_arguments_are_charged_to_the_node_budget():
    steps = [{"arguments": {f"k{index}": "v" for index in range(100)}} for _ in range(5)]

    recorded = sanitize_tool_arguments({"steps": steps})["steps"]

    # 256 nodes: the arguments, `steps`, then two nodes and a hundred names for each of the first two steps.
    # The third step has 48 names left and the mark; the steps after it are not walked.
    assert [len(step["arguments"]) for step in recorded[:3]] == [100, 100, 49]
    assert recorded[2]["arguments"]["k47"] == "<omitted:1 chars>"
    assert recorded[2]["arguments"]["<omitted>"] == "<omitted:node limit>"
    assert recorded[3:] == ["<omitted:node limit>"]


def test_a_request_id_is_a_bounded_scalar():
    secret = secrets.token_urlsafe(32)
    register_literal_secret(secret, kind="test-secret")

    assert bounded_request_id("r" * 500) == "r" * 128 + "...<truncated>"
    assert bounded_request_id("r" * 128) == "r" * 128
    assert secret not in bounded_request_id("id-" + secret)
    assert bounded_request_id({"nested": "id"}) == "<invalid-request-id>"
    assert bounded_request_id(7) == 7
    assert bounded_request_id(None) is None


def test_a_number_that_json_cannot_spell_is_named_as_text():
    sanitized = sanitize_tool_arguments({"a": float("nan"), "b": [float("inf"), float("-inf")], "c": 1.5})

    assert sanitized == {"a": "<float:nan>", "b": ["<float:inf>", "<float:-inf>"], "c": 1.5}
    assert json.loads(json.dumps(sanitized, allow_nan=False)) == sanitized

    assert bounded_request_id(float("nan")) == "<float:nan>"
    assert bounded_request_id(2.5) == 2.5
