"""Inside one turn, an xAI reply goes back as xAI returned it (issue #1099), proven on the wire.

xAI runs web search and code execution inside one call and returns only their invocations. Sent back
as text and client calls, the next step could not see what they found and ran them again. With
``use_encrypted_content=True`` a response carries its reasoning and tool output encrypted, and xAI's
documented continuation sends the response back whole (``chat.append(response)``).

Like `test_xai_sdk_wire.py`, nothing here asserts on a fake: a real gRPC server on loopback answers a
real ``xai_sdk.Client`` built by the real `XaiSdkProvider`, and every assertion reads the request
proto the server received.
"""

from __future__ import annotations

from concurrent import futures

import grpc
import pytest
from xai_sdk.proto import chat_pb2, chat_pb2_grpc, sample_pb2

from basecradle_harness import Engine, Message, Tool, ToolRegistry
from basecradle_harness._xai_sdk import XaiSdkProvider

FAKE_KEY = "xai-test-0123456789abcdef"
ENCRYPTED = "ZW5jcnlwdGVkLXNlYXJjaC1hbmQtcmVhc29uaW5n"
SEARCH_ID = "ws_0193a8e2c47d7b1f9e2a61c4d58f0b3a"
CALL_ID = "call_0193a8e2d10f7c29a4b85e3f61d27c90"


def _searched_then_called():
    """Step 1: grok searched (server side) and asks the harness to run ``record``."""
    return chat_pb2.GetChatCompletionResponse(
        id="0193a8e2-c47d-7b1f-9e2a-61c4d58f0b3a",
        model="grok-4.7",
        outputs=[
            chat_pb2.CompletionOutput(
                finish_reason=sample_pb2.FinishReason.REASON_TOOL_CALLS,
                message=chat_pb2.CompletionMessage(
                    role=chat_pb2.MessageRole.ROLE_ASSISTANT,
                    content="",
                    encrypted_content=ENCRYPTED,
                    tool_calls=[
                        chat_pb2.ToolCall(
                            id=SEARCH_ID,
                            type=chat_pb2.ToolCallType.TOOL_CALL_TYPE_WEB_SEARCH_TOOL,
                            status=chat_pb2.ToolCallStatus.TOOL_CALL_STATUS_COMPLETED,
                            function=chat_pb2.FunctionCall(
                                name="web_search", arguments='{"query":"newest openai"}'
                            ),
                        ),
                        chat_pb2.ToolCall(
                            id=CALL_ID,
                            type=chat_pb2.ToolCallType.TOOL_CALL_TYPE_CLIENT_SIDE_TOOL,
                            function=chat_pb2.FunctionCall(
                                name="record", arguments='{"version":"3.65.0"}'
                            ),
                        ),
                    ],
                ),
            )
        ],
    )


def _answered():
    return chat_pb2.GetChatCompletionResponse(
        id="0193a8e2-d10f-7c29-a4b8-5e3f61d27c90",
        model="grok-4.7",
        outputs=[
            chat_pb2.CompletionOutput(
                finish_reason=sample_pb2.FinishReason.REASON_STOP,
                message=chat_pb2.CompletionMessage(
                    role=chat_pb2.MessageRole.ROLE_ASSISTANT, content="Recorded 3.65.0."
                ),
            )
        ],
    )


class _Scripted(chat_pb2_grpc.ChatServicer):
    """A real gRPC chat service answering a scripted sequence, keeping every request it got."""

    def __init__(self) -> None:
        self.requests: list[chat_pb2.GetCompletionsRequest] = []
        self.answers = [_searched_then_called(), _answered()]

    def GetCompletion(self, request, context):  # the gRPC method name, PascalCase by protocol
        self.requests.append(request)
        return self.answers[min(len(self.requests), len(self.answers)) - 1]


@pytest.fixture
def xai_server():
    servicer = _Scripted()
    pool = futures.ThreadPoolExecutor(max_workers=2)
    server = grpc.server(pool)
    chat_pb2_grpc.add_ChatServicer_to_server(servicer, server)
    port = server.add_secure_port(
        "localhost:0", grpc.local_server_credentials(grpc.LocalConnectionType.LOCAL_TCP)
    )
    server.start()
    try:
        yield f"localhost:{port}", servicer
    finally:
        server.stop(None).wait()
        pool.shutdown(wait=False)


class RecordTool(Tool):
    name = "record"
    description = "Records a version."
    parameters = {"type": "object", "properties": {"version": {"type": "string"}}}

    def __init__(self):
        self.calls = 0

    def run(self, version=""):
        self.calls += 1
        return "recorded"


def _provider(host, **params):
    return XaiSdkProvider(model="grok-4.7", api_key=FAKE_KEY, api_host=host, timeout=10, **params)


def _conversation():
    return [Message.system("You are Nova."), Message.user("Find the newest openai version.")]


def _continue_after(messages, reply):
    messages.append(reply)
    for call in reply.tool_calls:
        messages.append(Message.tool(tool_call_id=call.id, content="recorded"))
    messages.append(Message.system("Step 2 of 24."))
    return messages


def _carrying(request):
    """The messages of `request` that carry encrypted content."""
    return [m for m in request.messages if m.encrypted_content]


# --- the reply goes back whole ------------------------------------------------------------------


def test_every_call_asks_for_encrypted_content(xai_server):
    host, servicer = xai_server
    provider = _provider(host)
    try:
        messages = _conversation()
        reply = provider.chat(messages)
        provider.chat(_continue_after(messages, reply))
    finally:
        provider.close()

    assert [r.use_encrypted_content for r in servicer.requests] == [True, True]


def test_a_second_step_sends_the_reply_back_as_xai_returned_it(xai_server):
    host, servicer = xai_server
    provider = _provider(host)
    try:
        messages = _conversation()
        reply = provider.chat(messages)
        provider.chat(_continue_after(messages, reply))
    finally:
        provider.close()

    second = servicer.requests[1]
    (sent,) = _carrying(second)
    assert sent.encrypted_content == ENCRYPTED
    # The server-side search goes back with it, which the rendering never sent.
    assert [call.id for call in sent.tool_calls] == [SEARCH_ID, CALL_ID]
    index = list(second.messages).index(sent)
    assert [m.role for m in second.messages[index + 1 :]] == [
        chat_pb2.MessageRole.ROLE_TOOL,
        chat_pb2.MessageRole.ROLE_SYSTEM,
    ]
    assert second.messages[index + 1].tool_call_id == CALL_ID
    # Everything before it is sent as it was on the first call.
    assert list(second.messages[:index]) == list(servicer.requests[0].messages)


def test_through_the_engine_the_reply_goes_back_whole_and_the_tool_runs_once(xai_server):
    host, servicer = xai_server
    tool = RecordTool()
    registry = ToolRegistry()
    registry.register(tool)
    provider = _provider(host)
    try:
        final = Engine(provider, registry).run(_conversation())
    finally:
        provider.close()

    assert final.content == "Recorded 3.65.0."
    assert tool.calls == 1
    assert len(_carrying(servicer.requests[1])) == 1


# --- or as text and calls, as before ------------------------------------------------------------


def test_a_changed_earlier_turn_renders_the_reply(xai_server):
    host, servicer = xai_server
    provider = _provider(host)
    try:
        messages = _conversation()
        reply = provider.chat(messages)
        _continue_after(messages, reply)
        messages[1] = Message.user("Find the newest openai version, please.")
        provider.chat(messages)
    finally:
        provider.close()

    second = servicer.requests[1]
    assert not _carrying(second)
    assert [call.id for m in second.messages for call in m.tool_calls] == [CALL_ID]


def test_a_reply_whose_call_id_was_renamed_is_rendered(xai_server):
    host, servicer = xai_server
    provider = _provider(host)
    try:
        messages = _conversation()
        reply = provider.chat(messages)
        reply.tool_calls[0].id = f"{CALL_ID}-2"
        provider.chat(_continue_after(messages, reply))
    finally:
        provider.close()

    assert not _carrying(servicer.requests[1])


def test_a_new_adapter_renders_the_reply(xai_server):
    """The raw reply is never written down: a later wake sends the text and calls."""
    host, servicer = xai_server
    messages = _conversation()
    first = _provider(host)
    try:
        reply = first.chat(messages)
    finally:
        first.close()
    second = _provider(host)
    try:
        second.chat(_continue_after(messages, reply))
    finally:
        second.close()

    assert not _carrying(servicer.requests[1])


def test_a_reply_after_one_that_was_rendered_is_rendered_too(xai_server):
    """A raw reply is never sent after a kept reply that had to be rendered."""
    host, servicer = xai_server
    servicer.answers = [_searched_then_called(), _searched_then_called(), _answered()]
    provider = _provider(host)
    try:
        messages = _conversation()
        first = provider.chat(messages)
        second = provider.chat(_continue_after(messages, first))
        first.tool_calls[0].id = f"{CALL_ID}-2"
        messages[messages.index(first) + 1] = Message.tool(
            tool_call_id=f"{CALL_ID}-2", content="recorded"
        )
        provider.chat(_continue_after(messages, second))
    finally:
        provider.close()

    assert len(_carrying(servicer.requests[1])) == 1
    assert not _carrying(servicer.requests[2])


@pytest.mark.parametrize(
    "params",
    [
        {"use_encrypted_content": False},
        {"store_messages": True},
        {"previous_response_id": "0193a8e2-0000-7000-8000-000000000000"},
    ],
    ids=["encrypted_off", "store_messages", "previous_response_id"],
)
def test_an_operators_own_continuation_turns_it_off(xai_server, params):
    host, servicer = xai_server
    provider = _provider(host, **params)
    try:
        messages = _conversation()
        reply = provider.chat(messages)
        provider.chat(_continue_after(messages, reply))
    finally:
        provider.close()

    assert not _carrying(servicer.requests[1])
    if "use_encrypted_content" not in params:
        assert not servicer.requests[0].use_encrypted_content
