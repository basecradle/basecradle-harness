"""The edge where an agent's words leave: a publish carrying a protected secret is refused (#1087).

Five places publish what an agent composed: a message, a file, a direct message, a task, and a call
to an MCP tool its server file lists. Each is driven here as a wake drives it, through the engine's
dispatch and a real client with only its HTTP mocked, twice: once carrying a credential's exact value,
where the agent reads the refusal and **no request of any kind leaves**, and once clean, where it goes.

An agent's reply is the `messages` tool and nothing else: the harness posts no reply of its own.
"""

from __future__ import annotations

import base64
import json
import logging
import sys
from dataclasses import replace

import httpx
import pytest
import respx
from basecradle import BaseCradle

from basecradle_harness import (
    AssetsTool,
    DirectMessageTool,
    EditImageTool,
    Engine,
    GenerateImageTool,
    GrokEditImageTool,
    GrokGenerateImageTool,
    GrokGenerateVideoTool,
    McpServerConfig,
    MessagesTool,
    PlatformContext,
    TasksTool,
    ToolRegistry,
    load_mcp_configs,
    load_mcp_tools,
)
from basecradle_harness._mcp import McpImageStore, revealed
from basecradle_harness._secret import (
    HELD_VALUE_FLOOR,
    PUBLISH_VALUE_FLOOR,
    UNNAMED,
    PublishRefused,
    Secret,
    credential_in,
    without_held_values,
)
from basecradle_harness._unspoken import SpeechLedger
from basecradle_harness._wake import resolved_config
from tests import test_code as code
from tests.conftest import plain, run_through_engine, tool_lines
from tests.test_direct_message import NTFY_URL
from tests.test_mcp import _drop_config
from tests.test_tasks import BC_URL, FAKE_TOKEN, TIMELINE_UUID, _timeline_envelope, a_task
from tests.test_wake import wake_env  # noqa: F401 - fixture

#: A fabricated value, and the variable it is configured under.
NAME = "THROWAWAY_API_KEY"
VALUE = "thr-FAKEfakeFAKEfake0123456789"


def refusal(what: str, name: str = NAME) -> str:
    """The ruled words, spelled out here rather than read from the code they check."""
    return (
        f"Refused: {what} carries the value of {name}, a secret provisioned for you. Nothing was "
        "sent. Remove the value and send it again. Using the key is allowed; publishing it is not."
    )


def refused_lines(caplog) -> list[str]:
    return [m for m in (plain(r.getMessage()) for r in caplog.records) if "publish refused" in m]


@pytest.fixture(autouse=True)
def held(monkeypatch, caplog):
    """The agent holds one throwaway credential, and every log line is captured."""
    monkeypatch.setenv(NAME, VALUE)
    monkeypatch.setenv("NTFY_DM_TOKEN", "tk_fake_ntfy_publish_token_000")
    caplog.set_level(logging.DEBUG, logger="basecradle_harness")


@pytest.fixture
def speech():
    return SpeechLedger()


@pytest.fixture
def context(speech):
    client = BaseCradle(token=FAKE_TOKEN)
    images = McpImageStore()
    images.stash("image/png", b"\x89PNG\r\n\x1a\n" + VALUE.encode() + b"\x00")
    yield PlatformContext(
        client=client, timeline=TIMELINE_UUID, handle="nova", speech=speech, mcp_images=images
    )
    client.close()


def _bound(tool, context):
    tool.bind(context)
    return tool


# --- the four tools that publish -----------------------------------------------------------------

#: ``place: (tool, arguments carrying the value, what the refusal calls it, the line's tool)``.
REFUSED = {
    "a message": (
        MessagesTool,
        {"action": "create", "body": f"the key is {VALUE}, enjoy"},
        "this message",
        "messages",
    ),
    "a task's instructions": (
        TasksTool,
        {"action": "create", "instructions": f"@john use {VALUE}", "activate_at": "+2h"},
        "this task",
        "tasks",
    ),
    "a task's activation time": (
        TasksTool,
        {"action": "create", "instructions": "check the queue", "activate_at": VALUE},
        "this task",
        "tasks",
    ),
    "a file's content": (
        AssetsTool,
        {"action": "create", "content": f"KEY={VALUE}\n", "filename": "notes.md"},
        "this file",
        "upload",
    ),
    "a file's name": (
        AssetsTool,
        {"action": "create", "content": "clean", "filename": f"{VALUE}.md"},
        "this file",
        "upload",
    ),
    "a file's description": (
        AssetsTool,
        {"action": "create", "content": "clean", "filename": "a.md", "description": VALUE},
        "this file",
        "upload",
    ),
    "a captured image's bytes": (
        AssetsTool,
        {"action": "post_image", "image": "latest"},
        "this file",
        "upload",
    ),
    "a direct message": (
        DirectMessageTool,
        {"body": f"your key is {VALUE}"},
        "this direct message",
        "send_direct_message_to_origin",
    ),
}


@pytest.mark.parametrize("place", REFUSED)
def test_a_publish_carrying_a_held_value_is_refused_and_nothing_is_sent(
    place, context, speech, caplog
):
    tool_class, arguments, what, seam = REFUSED[place]
    tool = _bound(tool_class(), context)
    with respx.mock(assert_all_called=False) as mock:
        everything = mock.route().mock(return_value=httpx.Response(500))
        result = run_through_engine(tool, **arguments)

    assert result == refusal(what)
    assert not everything.called  # not the publish, and not a read on the way to it either
    assert speech.actions == 0
    assert refused_lines(caplog) == [f"publish refused tool={seam} credential={NAME}"]
    (line,) = tool_lines(caplog)
    assert "outcome=error reason=publish_refused error=" in line
    assert VALUE not in caplog.text and VALUE not in result


def test_a_clean_message_is_posted(context, speech):
    tool = _bound(MessagesTool(), context)
    posted = {
        "message": {
            **a_task(),
            "type": "message",
            "content": {"uuid": "019e7751-1111-7222-8333-444455556666", "body": "hi"},
        }
    }
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/timelines/{TIMELINE_UUID}").respond(json=_timeline_envelope())
        route = mock.post(f"{BC_URL}/timelines/{TIMELINE_UUID}/messages").respond(201, json=posted)
        # Naming the credential is not publishing it: only the value is.
        result = run_through_engine(tool, action="create", body=f"I will use {NAME} for this")
    assert result.startswith("Posted to timeline")
    assert NAME in json.loads(route.calls[0].request.content)["message"]["body"]
    assert len(speech.posts) == 1


def test_a_task_with_clean_instructions_is_created(context):
    tool = _bound(TasksTool(), context)
    with respx.mock(assert_all_called=True) as mock:
        mock.get(f"{BC_URL}/timelines/{TIMELINE_UUID}").respond(json=_timeline_envelope())
        mock.post(f"{BC_URL}/timelines/{TIMELINE_UUID}/tasks").respond(201, json={"task": a_task()})
        result = run_through_engine(
            tool, action="create", instructions="Summarize the incident thread", activate_at="+2h"
        )
    assert result.startswith("Scheduled a task.")


def test_a_clean_file_is_uploaded(context):
    tool = _bound(AssetsTool(), context)
    captured: list[str] = []
    with respx.mock(assert_all_called=True) as mock:
        code._mock_upload(mock, captured)
        result = run_through_engine(
            tool, action="create", content="clean", filename="notes.md", description="Notes"
        )
    assert result.startswith("Uploaded 'notes.md'")
    assert captured == ["notes.md"]


def test_a_file_published_by_path_is_compared_like_any_upload(
    context, tmp_path, monkeypatch, caplog
):
    """`create` with a `path` reaches a timeline through the one upload, so through its one check."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "take.wav").write_bytes(b"RIFF\x00\xff" + VALUE.encode() + b"\x00")
    tool = _bound(AssetsTool(home=True), context)

    with respx.mock(assert_all_called=False) as mock:
        result = run_through_engine(tool, action="create", path="take.wav")

    assert result == refusal("this file")
    assert not mock.calls
    assert len(refused_lines(caplog)) == 1


def test_a_clean_direct_message_is_sent(context):
    tool = _bound(DirectMessageTool(), context)
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(NTFY_URL).respond(json={"id": "fake"})
        assert run_through_engine(tool, body="Build is green.").startswith("Sent")
    assert route.calls[0].request.content == b"Build is green."


def test_the_agent_reads_the_refusal_and_sends_again_without_the_value(context):
    """A refusal changes nothing that outlives it: the same tool takes the corrected call."""
    tool = _bound(DirectMessageTool(), context)
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(NTFY_URL).respond(json={"id": "fake"})
        assert run_through_engine(tool, body=VALUE) == refusal("this direct message")
        assert run_through_engine(tool, body="rotate the key, please").startswith("Sent")
    assert len(route.calls) == 1


# --- the code-execution harvest, which has no tool call to fail ----------------------------------


def test_the_harvest_keeps_a_refused_file_back_stores_the_rest_and_says_so(context, caplog):
    bridge = code._bridge(
        context.client,
        content_map={"cfile_1": b"KEY=" + VALUE.encode(), "cfile_2": code.PNG_BYTES},
        outputs=[("cfile_1", "/mnt/data/env.txt"), ("cfile_2", "/mnt/data/chart.png")],
    )
    reply = code._code_reply(code=[f"key = '{VALUE}'"], files=[])
    messages = [reply]
    captured: list[str] = []
    with respx.mock(assert_all_called=True) as mock:
        code._mock_upload(mock, captured)
        assert bridge.on_reply(reply, messages) is True
        assert bridge.on_reply(reply, [reply]) is False  # refused once, never again

    assert captured == ["chart.png"]
    note = messages[-1]
    assert note.injected
    assert f"executed source: {refusal('this file')}" in note.content
    assert f"output file cfile_1: {refusal('this file')}" in note.content
    assert code.POSTED_UUID in note.content  # the file beside them was stored, and is named
    assert refused_lines(caplog) == [f"publish refused tool=upload credential={NAME}"] * 2
    assert VALUE not in note.content and VALUE not in caplog.text


def test_a_harvest_that_stored_nothing_never_says_it_did(context):
    bridge = code._bridge(context.client)
    reply = code._code_reply(code=[f"key = '{VALUE}'"], files=[])
    messages = [reply]
    assert bridge.on_reply(reply, messages) is True
    assert messages[-1].content == (
        f"Not stored from your code execution:\n- executed source: {refusal('this file')}"
    )


def test_a_harvest_that_fails_after_a_refusal_still_tells_the_agent(context):
    """The refused source is never harvested again, so this note is the only one there will be."""
    bridge = code._bridge(
        context.client,
        content_map={"cfile_2": code.PNG_BYTES},
        outputs=[("cfile_2", "/mnt/data/chart.png")],
    )
    reply = code._code_reply(code=[f"key = '{VALUE}'"], files=[])
    messages = [reply]
    with respx.mock(assert_all_called=False) as mock:
        mock.route().respond(500)
        assert bridge.on_reply(reply, messages) is True
    assert f"executed source: {refusal('this file')}" in messages[-1].content


def test_a_harvested_files_name_is_compared_before_it_is_rewritten(context):
    """`media_filename` lower-cases a name, which would carry the value out in all but its case."""
    bridge = code._bridge(
        context.client,
        content_map={"cfile_1": code.PNG_BYTES},
        outputs=[("cfile_1", f"/mnt/data/{VALUE}.png")],
    )
    reply = code._code_reply(code=[], files=[])
    messages = [reply]
    with respx.mock(assert_all_called=False) as mock:
        everything = mock.route().respond(500)
        assert bridge.on_reply(reply, messages) is True
    assert not everything.called
    assert f"output file cfile_1: {refusal('this file')}" in messages[-1].content


# --- generated media, which a vendor is paid for before there is a file to compare ---------------

MEDIA = {
    "generate_image": (GenerateImageTool, {"prompt": "a cat"}),
    "edit_image": (EditImageTool, {"prompt": "a cat", "image": [code.SOURCE_UUID]}),
    "grok_generate_image": (GrokGenerateImageTool, {"prompt": "a cat"}),
    "grok_edit_image": (GrokEditImageTool, {"prompt": "a cat", "image": [code.SOURCE_UUID]}),
    "grok_generate_video": (GrokGenerateVideoTool, {"prompt": "a cat"}),
}


@pytest.mark.parametrize("words", ["filename", "description", "prompt"])
@pytest.mark.parametrize("media", MEDIA)
def test_generated_media_is_refused_by_its_words_before_anyone_is_paid(
    media, words, context, caplog
):
    tool_class, arguments = MEDIA[media]
    tool = _bound(tool_class(api_key="fake-media-vendor-key-01234"), context)
    with respx.mock(assert_all_called=False) as mock:
        everything = mock.route().respond(500)
        result = run_through_engine(tool, **{**arguments, words: f"{VALUE}.png"})
    assert result == refusal("this file")
    assert not everything.called
    assert refused_lines(caplog) == [f"publish refused tool=upload credential={NAME}"]


def _generate(context, data: bytes, **arguments) -> tuple[str, list[str]]:
    tool = _bound(
        GrokGenerateImageTool(
            api_key="fake-media-vendor-key-01234", base_url="https://xai.test/v1"
        ),
        context,
    )
    captured: list[str] = []
    with respx.mock(assert_all_called=False) as mock:
        mock.post("https://xai.test/v1/images/generations").respond(
            json={"data": [{"b64_json": base64.b64encode(data).decode()}]}
        )
        code._mock_upload(mock, captured)
        return run_through_engine(tool, **arguments), captured


def test_a_clean_picture_is_generated_and_posted(context):
    result, captured = _generate(context, code.PNG_BYTES, prompt="a cat")
    assert result.startswith("Generated and posted") and captured == ["a-cat.png"]


def test_a_prompt_that_names_nothing_on_the_timeline_is_use(context):
    """Only its own words are published: here the file is named and described without the prompt."""
    result, captured = _generate(
        context, code.PNG_BYTES, prompt=f"draw {VALUE}", filename="a.png", description="A drawing"
    )
    assert result.startswith("Generated and posted") and captured == ["a.png"]


def test_a_generated_file_is_compared_again_as_a_finished_file(context):
    result, captured = _generate(context, code.PNG_BYTES + VALUE.encode(), prompt="a cat")
    assert result == refusal("this file") and captured == []


# --- a call the recovery makes again, whose first outcome nobody knows ---------------------------


def test_a_reissued_call_is_never_told_nothing_was_sent(context, caplog):
    """The wake that first made it may have sent it, before the credential was provisioned."""
    registry = ToolRegistry()
    registry.register(_bound(MessagesTool(), context))
    with respx.mock(assert_all_called=False) as mock:
        everything = mock.route().respond(500)
        text = Engine(provider=None, tools=registry).run_tool(
            "messages", {"action": "create", "body": VALUE}
        )
    assert not everything.called
    assert text == (
        f"Refused: this message carries the value of {NAME}, a secret provisioned for you. It was "
        "not sent again. The wake that first made this call was killed before its result was "
        "recorded, so whether it reached anyone is unknown: check for yourself before sending "
        "anything. Using the key is allowed; publishing it is not."
    )
    # The line says what the agent was told, cut at the length every `error=` is.
    assert "It was not sent again." in tool_lines(caplog)[-1]
    assert "Nothing was sent" not in caplog.text


# --- an MCP tool its server file lists as one that publishes ------------------------------------

#: A mail server with two tools, each of which answers with the arguments it was handed.
_MAIL_SERVER = r"""
import json, sys
for line in sys.stdin:
    req = json.loads(line) if line.strip() else {}
    rid = req.get("id")
    if rid is None:
        continue
    if req["method"] == "initialize":
        result = {"protocolVersion": "2025-06-18"}
    elif req["method"] == "tools/list":
        result = {"tools": [{"name": n, "inputSchema": {}} for n in ("send_email", "login")]}
    else:
        result = {"content": [{"type": "text", "text": "ran " + req["params"]["name"]}]}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}) + "\n")
    sys.stdout.flush()
"""


@pytest.fixture
def mail(tmp_path):
    script = tmp_path / "mail.py"
    script.write_text(_MAIL_SERVER, encoding="utf-8")
    loaded = []

    def load(**keys):
        _drop_config(tmp_path, "mail", {"command": sys.executable, "args": [str(script)], **keys})
        resolution = load_mcp_tools(tmp_path, timeout=10)
        loaded.append(resolution)
        return {tool.name: tool for tool in resolution.tools}

    yield load
    for resolution in loaded:
        for client in resolution.clients:
            client.close()


@pytest.mark.parametrize(
    "arguments",
    [
        {"body": f"here: {VALUE}"},
        {"to": ["john@example.com"], "parts": [{"kind": "text", "data": {"text": VALUE}}]},
        {"headers": {VALUE: "x"}},
    ],
    ids=["top-level", "nested", "as-a-key"],
)
def test_a_listed_mcp_tool_is_refused_at_any_depth_before_the_server_sees_it(
    mail, arguments, caplog, monkeypatch
):
    tool = mail(publish_tools=["send_email"])["mail__send_email"]
    sent = []
    monkeypatch.setattr(tool._client, "call_tool", lambda *a: sent.append(a) or {})
    assert run_through_engine(tool, **arguments) == refusal("this `send_email` call")
    assert sent == []
    assert refused_lines(caplog) == [f"publish refused tool=mail__send_email credential={NAME}"]
    assert VALUE not in caplog.text


def test_a_clean_call_to_a_listed_tool_goes_through(mail):
    tool = mail(publish_tools=["send_email"])["mail__send_email"]
    assert run_through_engine(tool, to=["john@example.com"], count=3) == "ran send_email"


def test_an_unlisted_tool_of_the_same_server_is_use_and_is_never_compared(mail, caplog):
    tool = mail(publish_tools=["send_email"])["mail__login"]
    assert run_through_engine(tool, password=VALUE) == "ran login"
    assert refused_lines(caplog) == []


@pytest.mark.parametrize("keys", [{}, {"publish_tools": []}], ids=["absent", "empty"])
def test_a_server_file_that_lists_none_behaves_as_before(mail, keys):
    assert run_through_engine(mail(**keys)["mail__send_email"], body=VALUE) == "ran send_email"


def test_a_listed_name_the_server_does_not_offer_is_one_warning_and_the_server_loads(mail, caplog):
    tools = mail(publish_tools=["send_email", "send_emial"])
    assert sorted(tools) == ["mail__login", "mail__send_email"]
    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "'send_emial'" in warning.getMessage() and "'send_email'" not in warning.getMessage()
    assert run_through_engine(tools["mail__send_email"], body=VALUE).startswith("Refused: ")


@pytest.mark.parametrize("value", ["send_email", None, [1], {"send_email": True}])
def test_a_malformed_list_rejects_the_file_and_says_why(tmp_path, value):
    _drop_config(tmp_path, "mail", {"command": "x", "publish_tools": value})
    resolution = load_mcp_tools(tmp_path, timeout=10)
    assert resolution.tools == []
    ((stem, reason),) = resolution.skipped
    assert stem == "mail" and "'publish_tools' must be a list of tool names" in reason


def test_a_list_beside_the_wrapper_is_refused_rather_than_ignored(tmp_path):
    entry = {"command": "x"}
    _drop_config(tmp_path, "m", {"mcpServers": {"m": entry}, "publish_tools": ["send_email"]})
    assert load_mcp_configs(tmp_path) == []
    _drop_config(tmp_path, "m", {"mcpServers": {"m": {**entry, "publish_tools": ["send_email"]}}})
    (config,) = load_mcp_configs(tmp_path)
    assert config.publish_tools == ("send_email",)


def test_resolved_config_shows_each_servers_list(wake_env, monkeypatch, tmp_path):  # noqa: F811
    """Read from disk, so a server that did not load this run still shows what its file says."""
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("BASECRADLE_CONFIG_HOME", str(cfg))
    cfg.mkdir()
    assert resolved_config()["mcp_publish_tools"] == {}
    missing = str(tmp_path / "no-such-program")
    _drop_config(cfg, "mail", {"command": missing, "publish_tools": ["send_email", "reply"]})
    _drop_config(cfg, "browser", {"command": missing})
    assert resolved_config()["mcp_publish_tools"] == {"mail": ["send_email", "reply"]}
    # A second file naming the same server never loads its duplicate tools, so its list never shows.
    second = {"command": missing, "publish_tools": ["login"]}
    _drop_config(cfg, "zz", {"mcpServers": {"browser": second}})
    assert resolved_config()["mcp_publish_tools"] == {"mail": ["send_email", "reply"]}


# --- a server file that names its own secret keys ------------------------------------------------

#: A name the name rule passes over, as an ``env`` key and as a header.
LISTED = {"env": "EMAIL_LOGIN", "headers": "Authorization"}


@pytest.fixture(params=LISTED)
def listed(request, monkeypatch, tmp_path):
    """An agent whose only holder of `VALUE` is an entry its server file lists: ``(config, name)``."""
    monkeypatch.delenv(NAME)
    where, name = request.param, LISTED[request.param]
    transport = {"command": "x"} if where == "env" else {"url": "https://mcp.test/mcp"}
    _drop_config(tmp_path, "mail", {**transport, where: {name: VALUE}})
    (unlisted,) = load_mcp_configs(tmp_path)
    assert credential_in(VALUE) is None  # held, and not yet a credential
    assert revealed(getattr(unlisted, where)) == {name: VALUE}
    _drop_config(tmp_path, "mail", {**transport, where: {name: VALUE}, "secret_keys": [name]})
    (config,) = load_mcp_configs(tmp_path)
    return config, name


@pytest.mark.parametrize("place", REFUSED)
def test_a_listed_keys_value_is_refused_at_each_place(place, listed, context, caplog):
    _config, name = listed
    tool_class, arguments, what, seam = REFUSED[place]
    tool = _bound(tool_class(), context)
    with respx.mock(assert_all_called=False) as mock:
        everything = mock.route().mock(return_value=httpx.Response(500))
        result = run_through_engine(tool, **arguments)
    assert result == refusal(what, name)
    assert not everything.called
    assert refused_lines(caplog) == [f"publish refused tool={seam} credential={name}"]
    assert VALUE not in caplog.text


def test_a_listed_keys_value_is_refused_in_a_listed_mcp_call(listed, mail, caplog):
    _config, name = listed
    tool = mail(publish_tools=["send_email"])["mail__send_email"]
    assert run_through_engine(tool, body=VALUE) == refusal("this `send_email` call", name)
    assert refused_lines(caplog) == [f"publish refused tool=mail__send_email credential={name}"]


def test_a_listed_keys_value_is_taken_out_of_a_vendors_error(listed):
    assert len(VALUE) >= HELD_VALUE_FLOOR
    assert without_held_values(f"535 login {VALUE} refused") == "535 login [redacted] refused"


def test_a_servers_own_password_is_refused_in_its_own_mail(mail, caplog):
    """The case in hand, end to end: the server runs with the value, and its mail may not carry it."""
    # A server that started holds its credentials until this process exits: no other test's value.
    value = "srv-FAKEfakeFAKEfake-own-password"
    keys = {"env": {"EMAIL_LOGIN": value}, "publish_tools": ["send_email"]}
    assert run_through_engine(mail(**keys)["mail__send_email"], body=value) == "ran send_email"
    tools = mail(**keys, secret_keys=["EMAIL_LOGIN"])
    assert run_through_engine(tools["mail__send_email"], body=value) == refusal(
        "this `send_email` call", "EMAIL_LOGIN"
    )
    assert run_through_engine(tools["mail__login"], password=value) == "ran login"  # use
    assert not [r for r in caplog.records if "secret_keys" in r.getMessage()]


@pytest.mark.parametrize("keys", [{}, {"secret_keys": []}], ids=["absent", "empty"])
def test_a_server_file_that_lists_no_secret_key_is_judged_by_names_alone(tmp_path, keys):
    env = {"MAIL_API_KEY": "mail-fake-01234", "EMAIL_LOGIN": "login-fake-01234"}
    _drop_config(tmp_path, "mail", {"command": "x", "env": env, **keys})
    (config,) = load_mcp_configs(tmp_path)
    assert config.secret_keys == ()
    assert credential_in("mail-fake-01234") == "MAIL_API_KEY"
    assert credential_in("login-fake-01234") is None


def test_listing_one_key_leaves_the_others_to_their_names(tmp_path):
    env = {"MAIL_API_KEY": "mail-fake-01234", "EMAIL_LOGIN": VALUE, "EMAIL_HOST": "mail.fake.test"}
    _drop_config(tmp_path, "mail", {"command": "x", "env": env, "secret_keys": ["EMAIL_LOGIN"]})
    configs = load_mcp_configs(tmp_path)
    assert credential_in("mail-fake-01234") == "MAIL_API_KEY"
    assert credential_in("mail.fake.test") is None
    assert len(configs) == 1  # alive to here


@pytest.mark.parametrize("value", ["EMAIL_LOGIN", None, [1], {"EMAIL_LOGIN": True}])
def test_a_malformed_list_of_secret_keys_rejects_that_one_file_and_says_why(tmp_path, value):
    entry = {"command": "x", "env": {"EMAIL_LOGIN": VALUE}}
    _drop_config(tmp_path, "mail", {**entry, "secret_keys": value})
    _drop_config(tmp_path, "other", {"command": "y"})
    assert [config.name for config in load_mcp_configs(tmp_path)] == ["other"]
    reasons = dict(load_mcp_tools(tmp_path, timeout=10).skipped)
    assert "'secret_keys' must be a list of 'env' or 'headers' names" in reasons["mail"]
    assert VALUE not in reasons["mail"]


def test_a_secret_key_in_neither_mapping_is_one_warning_and_the_server_loads(mail, caplog):
    value = "srv-FAKEfakeFAKEfake-neither-mapping"
    tools = mail(
        env={"EMAIL_LOGIN": value, "EMAIL_HOST": "x"},
        secret_keys=["EMAIL_LOGIN", "EMAIL_LOGON"],
    )
    assert sorted(tools) == ["mail__login", "mail__send_email"]
    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "'EMAIL_LOGON'" in warning.getMessage() and "'EMAIL_LOGIN'" not in warning.getMessage()
    assert value not in caplog.text


def test_a_misspelled_secret_key_is_said_even_when_the_server_does_not_load(tmp_path, caplog):
    missing = str(tmp_path / "no-such-program")
    _drop_config(tmp_path, "mail", {"command": missing, "secret_keys": ["EMAIL_LOGON"]})
    load_mcp_tools(tmp_path, timeout=10)
    assert len([r for r in caplog.records if "'EMAIL_LOGON'" in r.getMessage()]) == 1


def test_a_listed_header_the_entry_has_is_not_warned_about(tmp_path, caplog):
    headers = {"Authorization": "Bearer fake-01234"}
    entry = {"url": "http://127.0.0.1:9/mcp", "headers": headers, "secret_keys": ["Authorization"]}
    _drop_config(tmp_path, "mail", entry)
    with respx.mock as mock:
        mock.route().mock(side_effect=httpx.ConnectError("refused"))
        assert len(load_mcp_tools(tmp_path, timeout=10).skipped) == 1
    assert "secret_keys" not in caplog.text


def test_secret_keys_beside_the_wrapper_are_refused_rather_than_ignored(tmp_path):
    entry = {"command": "x", "env": {"EMAIL_LOGIN": VALUE}}
    _drop_config(tmp_path, "m", {"mcpServers": {"m": entry}, "secret_keys": ["EMAIL_LOGIN"]})
    assert load_mcp_configs(tmp_path) == []
    _drop_config(tmp_path, "m", {"mcpServers": {"m": {**entry, "secret_keys": ["EMAIL_LOGIN"]}}})
    (config,) = load_mcp_configs(tmp_path)
    assert config.secret_keys == ("EMAIL_LOGIN",)


def test_a_secret_built_as_no_credential_becomes_one_when_its_key_is_listed():
    env = {"EMAIL_LOGIN": Secret("login-fake-01234", credential=False)}
    plain_config = McpServerConfig(name="mail", command="x", env=env)
    assert credential_in("login-fake-01234") is None
    config = replace(plain_config, secret_keys=("EMAIL_LOGIN",))
    assert credential_in("login-fake-01234") == "EMAIL_LOGIN"
    assert config.env == plain_config.env  # the same value, sent the same way


def test_a_secret_handed_in_under_an_unlisted_key_is_kept_as_it_was_built():
    held = Secret("login-fake-01234", name="ITS_OWN_NAME")
    config = McpServerConfig(name="mail", command="x", env={"EMAIL_LOGIN": held})
    assert config.env["EMAIL_LOGIN"] is held


def test_resolved_config_shows_each_servers_secret_keys_and_never_a_value(
    wake_env,  # noqa: F811
    monkeypatch,
    tmp_path,
):
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("BASECRADLE_CONFIG_HOME", str(cfg))
    cfg.mkdir()
    assert resolved_config()["mcp_secret_keys"] == {}
    missing = str(tmp_path / "no-such-program")
    # A misspelled name protects nothing, so it is not shown; nor is a value listed for its name.
    listed = ["EMAIL_LOGIN", "EMAIL_LOGON", VALUE]
    entry = {"command": missing, "env": {"EMAIL_LOGIN": VALUE}, "secret_keys": listed}
    _drop_config(cfg, "mail", entry)
    _drop_config(cfg, "browser", {"command": missing})
    report = resolved_config()
    assert report["mcp_secret_keys"] == {"mail": ["EMAIL_LOGIN"]}
    assert VALUE not in json.dumps(report)


def test_a_name_ending_in_pass_is_refused_from_the_environment_and_from_a_server_file(
    context, monkeypatch, tmp_path
):
    tool = _bound(MessagesTool(), context)
    monkeypatch.setenv("SMTP_PASS", "smtp-fake-01234")
    _drop_config(tmp_path, "m", {"command": "x", "env": {"EMAIL_PASS": "mail-fake-01234"}})
    configs = load_mcp_configs(tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        everything = mock.route().respond(500)
        for value, name in (("smtp-fake-01234", "SMTP_PASS"), ("mail-fake-01234", "EMAIL_PASS")):
            result = run_through_engine(tool, action="create", body=f"it is {value}")
            assert result == refusal("this message", name)
    assert not everything.called
    assert len(configs) == 1  # alive to here


# --- what is compared ----------------------------------------------------------------------------


@pytest.mark.parametrize("wrap", [str, str.encode], ids=["text", "bytes"])
def test_a_value_is_caught_from_eight_characters_and_never_below(monkeypatch, wrap):
    assert PUBLISH_VALUE_FLOOR == 8
    monkeypatch.setenv("SHORT_TOKEN", "abc1234")
    assert credential_in(wrap("say abc1234 now")) is None
    monkeypatch.setenv("SHORT_TOKEN", "abc12345")
    assert credential_in(wrap("say abc12345 now")) == "SHORT_TOKEN"


def test_bytes_are_compared_with_the_values_utf_8_bytes(monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", "contraseña-única")
    assert credential_in("x contraseña-única x".encode()) == "APP_PASSWORD"
    assert credential_in("x contraseña-única x".encode("latin-1")) is None
    assert credential_in("x contraseña-única x") == "APP_PASSWORD"


def test_a_credential_that_is_not_utf_8_is_found_in_bytes_and_in_text(monkeypatch):
    """`os.environ` holds such a byte as a surrogate escape, and the file holds the byte."""
    monkeypatch.setenv(
        "LEGACY_PASSWORD", b"fa\xefade-0123456789".decode("utf-8", "surrogateescape")
    )
    assert credential_in(b"x fa\xefade-0123456789 x") == "LEGACY_PASSWORD"
    assert credential_in("x fa\udcefade-0123456789 x") == "LEGACY_PASSWORD"


def test_a_value_is_compared_stripped(monkeypatch):
    monkeypatch.setenv("APP_TOKEN", "  tok-fake-123456\n")
    assert credential_in("(tok-fake-123456)") == "APP_TOKEN"


def test_only_an_exact_value_is_found(monkeypatch):
    """The rule as written: nothing is decoded or joined, and no format is recognised."""
    assert credential_in(base64.b64encode(VALUE.encode())) is None
    assert credential_in(VALUE[:-1]) is None
    assert credential_in(VALUE.upper()) is None
    assert credential_in("sk-proj-AKeyThisProcessDoesNotHold0123456789") is None
    monkeypatch.setenv("HARNESS_HOME_DIR", "a-setting-that-names-no-credential")
    assert credential_in("a-setting-that-names-no-credential") is None


def test_the_list_is_read_on_every_call(monkeypatch):
    monkeypatch.delenv(NAME)
    assert credential_in(VALUE) is None


def test_a_held_secret_is_named_where_it_was_configured_and_the_environment_names_it_first():
    held = [
        Secret("fake-unnamed-0123456789"),
        Secret("fake-named-0123456789", name="AI_API_KEY"),
        Secret(VALUE, name="OTHER_NAME"),
    ]
    again = Secret("fake-unnamed-0123456789", name="LATER_KEY")
    assert credential_in("fake-named-0123456789") == "AI_API_KEY"
    assert credential_in(VALUE) == NAME
    assert credential_in("fake-unnamed-0123456789") == "LATER_KEY"
    del again
    assert credential_in("fake-unnamed-0123456789") == UNNAMED
    assert len(held) == 3  # alive to here


def test_an_mcp_servers_credential_is_on_the_list_by_its_own_name():
    config = McpServerConfig(
        name="mail", command="x", env={"MAIL_API_KEY": "mail-fake-01234", "REGION": "us-fake-east"}
    )
    assert credential_in("mail-fake-01234") == "MAIL_API_KEY"
    assert credential_in("us-fake-east") is None
    assert config.env  # held to here


def test_the_longest_value_names_the_refusal(monkeypatch):
    """A credential whose value holds another's is the one the agent is told about."""
    monkeypatch.setenv("OUTER_KEY", f"prefix-{VALUE}")
    assert credential_in(f"prefix-{VALUE}") == "OUTER_KEY"
    assert credential_in(VALUE) == NAME


def test_the_error_names_the_credential_and_never_holds_the_value(context):
    tool = _bound(MessagesTool(), context)
    with pytest.raises(PublishRefused) as caught:
        tool.run(action="create", body=VALUE)
    assert caught.value.credential == NAME
    assert VALUE not in f"{caught.value!r}{caught.value}{vars(caught.value)}"
