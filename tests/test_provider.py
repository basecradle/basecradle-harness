"""The ``openai`` SDK adapter (`OpenAIProvider`), behind the provider-agnostic `Provider` seam.

The harness reaches a model **only through a vendor SDK** (issue #158); this is that adapter
for ``AI_SDK=openai``. Every test mocks the HTTP transport with respx — patched at the transport
level, so it intercepts the ``openai`` SDK's *own* client (HTTPX2 since openai 3.0; see
`tests/conftest._HTTPCoreBothMocker`) and these tests drive the **real SDK** against SDK-valid
response bodies without ever touching the network. Both surfaces are covered: ``chat`` (Chat
Completions) and ``responses`` (the Responses API, with the server-side ``web_search`` built-in
and vision).
"""

import json
import logging

import httpx
import httpx2
import pytest

from basecradle_harness import (
    HarnessError,
    ImageContent,
    Message,
    OpenAIProvider,
    Provider,
    ProviderAPIError,
    ProviderAuthError,
    ProviderBillingError,
    ProviderConnectionError,
    ProviderContextLengthError,
    ProviderError,
    ProviderPayloadTooLargeError,
    ProviderRateLimitError,
    ProviderRequestError,
    ProviderResponseError,
    ProviderServerError,
    ToolCall,
    ToolSpec,
)
from basecradle_harness._openai import DEFAULT_BASE_URL
from basecradle_harness._retry import connection_reason
from tests.conftest import (
    BASE_URL,
    CHAT_URL,
    FAKE_KEY,
    RESPONSES_URL,
    completion,
    out_function_call,
    out_message,
    out_web_search_call,
    responses_body,
    url_citation,
    wire_tool_call,
)

WEATHER_TOOL = ToolSpec(
    name="get_weather",
    description="Look up the weather for a city.",
    parameters={
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
)


def _chat(**kw):
    return OpenAIProvider(
        model="gpt-4o", api_key=FAKE_KEY, base_url=BASE_URL, surface="chat", max_retries=0, **kw
    )


# === Chat surface ============================================================


def test_chat_returns_assistant_text(router, provider):
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="Hello, peer."))
    )

    reply = provider.chat([Message.user("Hi")])

    assert reply.role == "assistant"
    assert reply.content == "Hello, peer."
    assert reply.tool_calls == []


def test_request_sends_model_and_messages(router, provider):
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="ok"))
    )

    provider.chat([Message.system("be terse"), Message.user("Hi")])

    body = json.loads(route.calls.last.request.content)
    assert body["model"] == "gpt-4o"
    assert body["messages"] == [
        {"role": "system", "content": "be terse"},
        {"role": "user", "content": "Hi"},
    ]
    assert "tools" not in body  # no tools offered → no tools key


def test_authorization_header_carries_the_key(router, provider):
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(content="ok")))

    provider.chat([Message.user("Hi")])

    assert router.calls.last.request.headers["Authorization"] == f"Bearer {FAKE_KEY}"


def test_tool_call_arguments_are_parsed_to_a_dict(router, provider):
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200,
            json=completion(
                tool_calls=[
                    wire_tool_call(id="call_1", name="get_weather", arguments={"city": "Dallas"})
                ],
                finish_reason="tool_calls",
            ),
        )
    )

    reply = provider.chat([Message.user("weather?")], tools=[WEATHER_TOOL])

    assert reply.content is None
    assert reply.tool_calls == [
        ToolCall(id="call_1", name="get_weather", arguments={"city": "Dallas"})
    ]
    assert isinstance(reply.tool_calls[0].arguments, dict)


def test_tools_are_serialized_to_the_function_shape(router, provider):
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="ok"))
    )

    provider.chat([Message.user("weather?")], tools=[WEATHER_TOOL])

    body = json.loads(route.calls.last.request.content)
    assert body["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Look up the weather for a city.",
                "parameters": WEATHER_TOOL.parameters,
            },
        }
    ]


def test_assistant_tool_calls_and_tool_results_serialize_back(router, provider):
    """An assistant tool-call turn and a tool result round-trip onto the wire."""
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="It's sunny."))
    )

    history = [
        Message.user("weather?"),
        Message.assistant(
            tool_calls=[ToolCall(id="call_1", name="get_weather", arguments={"city": "Dallas"})]
        ),
        Message.tool(tool_call_id="call_1", content="sunny, 88F"),
    ]
    provider.chat(history)

    body = json.loads(route.calls.last.request.content)
    assistant, tool = body["messages"][1], body["messages"][2]
    assert assistant == {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "get_weather", "arguments": json.dumps({"city": "Dallas"})},
            }
        ],
    }
    assert tool == {"role": "tool", "tool_call_id": "call_1", "content": "sunny, 88F"}


def test_full_tool_round_trip(router, provider):
    """Model asks for a tool, gets the result, then answers — two chat calls."""
    router.post(CHAT_URL).mock(
        side_effect=[
            httpx.Response(
                200,
                json=completion(
                    tool_calls=[
                        wire_tool_call(
                            id="call_1", name="get_weather", arguments={"city": "Dallas"}
                        )
                    ],
                    finish_reason="tool_calls",
                ),
            ),
            httpx.Response(200, json=completion(content="It's sunny in Dallas.")),
        ]
    )

    history = [Message.user("weather in Dallas?")]
    first = provider.chat(history, tools=[WEATHER_TOOL])
    assert first.tool_calls[0].name == "get_weather"

    history.append(first)
    history.append(Message.tool(tool_call_id="call_1", content="sunny, 88F"))
    second = provider.chat(history, tools=[WEATHER_TOOL])

    assert second.tool_calls == []
    assert second.content == "It's sunny in Dallas."


# === Responses surface =======================================================


def test_responses_returns_assistant_text(router, responses_provider):
    router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(200, json=responses_body(out_message("Hello, peer.")))
    )

    reply = responses_provider.chat([Message.user("Hi")])

    assert reply.content == "Hello, peer."
    assert reply.tool_calls == []


def test_responses_targets_responses_with_input_and_developer_role(router, responses_provider):
    route = router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(200, json=responses_body(out_message("ok")))
    )

    responses_provider.chat([Message.system("be terse"), Message.user("Hi")])

    body = json.loads(route.calls.last.request.content)
    assert body["model"] == "gpt-5.4-mini"
    # Chat's `messages` becomes Responses' `input`; `system` maps to the `developer` role.
    assert body["input"] == [
        {"role": "developer", "content": "be terse"},
        {"role": "user", "content": "Hi"},
    ]


def test_web_search_builtin_is_offered_alongside_function_tools(router):
    """A built-in (web_search) and a function tool coexist in one Responses turn."""
    provider = OpenAIProvider(
        model="gpt-5.4-mini",
        api_key=FAKE_KEY,
        base_url=BASE_URL,
        surface="responses",
        max_retries=0,
        builtin_tools=["web_search"],
    )
    route = router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(200, json=responses_body(out_message("ok")))
    )

    provider.chat([Message.user("news?")], tools=[WEATHER_TOOL])

    tools = json.loads(route.calls.last.request.content)["tools"]
    assert {"type": "web_search"} in tools
    # The function tool is the Responses *flat* shape (no nested `function` key).
    assert {
        "type": "function",
        "name": "get_weather",
        "description": "Look up the weather for a city.",
        "parameters": WEATHER_TOOL.parameters,
    } in tools
    provider.close()


def test_code_interpreter_builtin_carries_an_auto_container_by_default(router):
    """The ``code_interpreter`` built-in is offered with an auto container when no bridge wires one."""
    provider = OpenAIProvider(
        model="gpt-5.4-mini",
        api_key=FAKE_KEY,
        base_url=BASE_URL,
        surface="responses",
        max_retries=0,
        builtin_tools=["code_interpreter"],
    )
    route = router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(200, json=responses_body(out_message("ok")))
    )

    provider.chat([Message.user("compute something")])

    tools = json.loads(route.calls.last.request.content)["tools"]
    assert {"type": "code_interpreter", "container": {"type": "auto"}} in tools
    provider.close()


def test_code_interpreter_container_comes_from_the_callback_per_turn(router):
    """The Asset bridge supplies the live container per turn (a pinned id once it knows one)."""
    container_id = "cntr_pinned_42"
    provider = OpenAIProvider(
        model="gpt-5.4-mini",
        api_key=FAKE_KEY,
        base_url=BASE_URL,
        surface="responses",
        max_retries=0,
        builtin_tools=["code_interpreter"],
        code_container=lambda: container_id,
    )
    route = router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(200, json=responses_body(out_message("ok")))
    )

    provider.chat([Message.user("read my file")])

    tools = json.loads(route.calls.last.request.content)["tools"]
    assert {"type": "code_interpreter", "container": container_id} in tools
    provider.close()


def test_code_interpreter_call_surfaces_source_and_output_files(router, responses_provider):
    """A code_interpreter_call + container_file_citation become the Message's CodeExecutionTrace."""
    from tests.conftest import container_file_citation, out_code_interpreter_call

    router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(
            200,
            json=responses_body(
                out_code_interpreter_call(code="print(sum(range(10)))", container_id="cntr_x"),
                out_message(
                    "Done — see the chart.",
                    annotations=[
                        container_file_citation(
                            file_id="cfile_1", filename="chart.png", container_id="cntr_x"
                        )
                    ],
                ),
            ),
        )
    )

    reply = responses_provider.chat([Message.user("plot it")])

    assert reply.content == "Done — see the chart."
    trace = reply.code_execution
    assert trace is not None
    assert trace.container == "cntr_x"
    assert trace.code == ["print(sum(range(10)))"]
    assert [(f.file_id, f.filename) for f in trace.output_files] == [("cfile_1", "chart.png")]


def test_a_turn_without_code_execution_has_no_trace(router, responses_provider):
    """A plain reply (no code run) carries ``code_execution=None`` — nothing else changes."""
    router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(200, json=responses_body(out_message("hi")))
    )

    reply = responses_provider.chat([Message.user("hello")])

    assert reply.content == "hi"
    assert reply.code_execution is None


def test_extra_body_is_sent_on_the_responses_surface(router):
    """A vendor-specific body field (xAI's ``search_parameters``) rides the SDK's ``extra_body``.

    This is how the ``openai`` SDK pointed at ``api.x.ai`` wires Live Search — the field the
    typed SDK params don't cover lands in the request body, on the Responses surface.
    """
    provider = OpenAIProvider(
        model="grok-4.3",
        api_key=FAKE_KEY,
        base_url=BASE_URL,
        surface="responses",
        max_retries=0,
        extra_body={"search_parameters": {"mode": "on", "sources": ["web", "x"]}},
    )
    route = router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(200, json=responses_body(out_message("ok")))
    )

    provider.chat([Message.user("news?")])

    body = json.loads(route.calls.last.request.content)
    assert body["search_parameters"] == {"mode": "on", "sources": ["web", "x"]}
    provider.close()


def test_extra_body_is_sent_on_the_chat_surface(router):
    """``extra_body`` applies on **both** surfaces — xAI Live Search works over Chat too."""
    provider = OpenAIProvider(
        model="grok-4.3",
        api_key=FAKE_KEY,
        base_url=BASE_URL,
        surface="chat",
        max_retries=0,
        extra_body={"search_parameters": {"mode": "on", "sources": ["web"]}},
    )
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="ok"))
    )

    provider.chat([Message.user("news?")])

    body = json.loads(route.calls.last.request.content)
    assert body["search_parameters"] == {"mode": "on", "sources": ["web"]}
    provider.close()


def test_responses_function_call_becomes_a_tool_call(router, responses_provider):
    router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(
            200,
            json=responses_body(
                out_function_call(
                    call_id="call_9", name="get_weather", arguments={"city": "Dallas"}
                )
            ),
        )
    )

    reply = responses_provider.chat([Message.user("weather?")], tools=[WEATHER_TOOL])

    assert reply.content is None
    assert reply.tool_calls == [
        ToolCall(id="call_9", name="get_weather", arguments={"city": "Dallas"})
    ]


def test_web_search_call_item_is_ignored_but_citations_are_kept(router, responses_provider):
    """A server-side web_search_call is not a tool call; its citations footer the reply."""
    router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(
            200,
            json=responses_body(
                out_web_search_call(),
                out_message(
                    "Here is the news.",
                    annotations=[url_citation(url="https://ex.com/a", title="A")],
                ),
            ),
        )
    )

    reply = responses_provider.chat([Message.user("news?")])

    assert reply.tool_calls == []  # web_search_call is resolved server-side, never run here
    assert "Here is the news." in reply.content
    assert "Sources:" in reply.content
    assert "https://ex.com/a" in reply.content


def test_vision_image_is_sent_as_an_input_image_part(router, responses_provider):
    route = router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(200, json=responses_body(out_message("I see a cat.")))
    )

    turn = Message.user("what's this?")
    turn.images = [ImageContent(url="data:image/png;base64,AAAA", alt="cat.png")]
    responses_provider.chat([turn])

    content = json.loads(route.calls.last.request.content)["input"][0]["content"]
    assert {"type": "input_text", "text": "what's this?"} in content
    assert {"type": "input_image", "image_url": "data:image/png;base64,AAAA"} in content


def test_vision_image_is_sent_as_a_chat_image_url_part(router, provider):
    """The **Chat Completions** surface serializes an image into the nested ``image_url`` content
    part, so a vision-capable model reached over this surface actually sees the picture (issue
    #313). Before, this surface silently dropped ``message.images`` on the wire while the Responses
    surface (above) and the native xai-sdk adapter serialized them — the one surface that didn't."""
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="I see a cat."))
    )

    turn = Message.user("what's this?")
    turn.images = [ImageContent(url="data:image/png;base64,AAAA", alt="cat.png")]
    provider.chat([turn])

    content = json.loads(route.calls.last.request.content)["messages"][0]["content"]
    assert {"type": "text", "text": "what's this?"} in content
    assert {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}} in content


# === Errors (SDK exceptions → the harness provider hierarchy) ================


def test_401_raises_provider_auth_error(router, provider):
    router.post(CHAT_URL).mock(return_value=httpx.Response(401, text="bad key"))

    with pytest.raises(ProviderAuthError) as exc:
        provider.chat([Message.user("Hi")])

    assert exc.value.status_code == 401
    assert exc.value.body == "bad key"
    assert isinstance(exc.value, ProviderAPIError)
    assert isinstance(exc.value, HarnessError)


def test_429_raises_rate_limit_with_retry_after(router, provider):
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(429, headers={"Retry-After": "30"}, text="slow down")
    )

    with pytest.raises(ProviderRateLimitError) as exc:
        provider.chat([Message.user("Hi")])

    assert exc.value.status_code == 429
    assert exc.value.retry_after == 30.0


def test_500_raises_the_retryable_server_error_keeping_the_body(router, provider):
    """A 5xx maps to the transient class the engine re-requests (issue #284) — and still carries the
    body, so a media tool can relay the provider's true cause rather than an opaque status."""
    router.post(CHAT_URL).mock(return_value=httpx.Response(500, text="boom"))

    with pytest.raises(ProviderServerError) as exc:
        provider.chat([Message.user("Hi")])

    assert exc.value.status_code == 500
    assert exc.value.body == "boom"
    assert isinstance(exc.value, ProviderAPIError)  # the error relay gates on this
    assert not isinstance(exc.value, (ProviderAuthError, ProviderRateLimitError))


def test_429_with_insufficient_quota_maps_to_the_billing_class(router, provider):
    """OpenAI overloads 429: out-of-funds carries ``error.type == "insufficient_quota"`` and heals
    only when a human pays, so it is the account-blocked class — never a rate limit (issue #336)."""
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            429,
            json={
                "error": {
                    "message": "You exceeded your current quota, please check your plan and "
                    "billing details.",
                    "type": "insufficient_quota",
                    "code": "insufficient_quota",
                }
            },
        )
    )

    with pytest.raises(ProviderBillingError) as exc:
        provider.chat([Message.user("Hi")])

    assert exc.value.status_code == 429
    assert not isinstance(
        exc.value, ProviderRateLimitError
    )  # the whole point — it is not a rate limit
    assert "billing details" in exc.value.body


def test_413_maps_to_payload_too_large(router, provider):
    """A 413 that is not a context overflow: the request body was too large. Deterministic and
    file-shaped — reported once, never retried, the original never modified (issue #336)."""
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            413, json={"error": {"message": "Request payload size exceeds the limit"}}
        )
    )

    with pytest.raises(ProviderPayloadTooLargeError) as exc:
        provider.chat([Message.user("Hi")])

    assert exc.value.status_code == 413
    assert isinstance(exc.value, ProviderRequestError)  # a permanent-for-the-request member
    assert not isinstance(exc.value, ProviderContextLengthError)


def test_a_generic_400_stays_a_plain_api_error_and_propagates(router, provider):
    """A generic malformed-request 400 (not a context overflow, not out-of-funds) is a **fixable**
    config/harness defect, not a permanent property of the peer's content — so it stays a plain
    `ProviderAPIError` and propagates (marking the message handled would lose it on a config fix;
    issue #336). It is deliberately **not** any reported taxonomy class."""
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            400, json={"error": {"message": "Invalid value for 'tools': expected an array"}}
        )
    )

    with pytest.raises(ProviderAPIError) as exc:
        provider.chat([Message.user("Hi")])

    assert exc.value.status_code == 400
    assert type(exc.value) is ProviderAPIError  # not a request/billing/context/rate-limit subclass


def test_insufficient_quota_is_billing_even_under_a_non_429_status(router, provider):
    """The structured ``insufficient_quota`` code is authoritative and status-independent, so an
    endpoint that signals out-of-funds as a 403 (rather than OpenAI's documented 429) is still the
    billing class, not swallowed as an auth error (issue #336)."""
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            403, json={"error": {"message": "You are out of credits", "type": "insufficient_quota"}}
        )
    )

    with pytest.raises(ProviderBillingError) as exc:
        provider.chat([Message.user("Hi")])

    assert not isinstance(exc.value, ProviderAuthError)  # the 403 did not win — the quota code did


def test_a_bare_402_is_the_billing_class(router, provider):
    """Payment Required is the billing class by its status alone: an OpenAI-compatible vendor that
    refuses an empty balance with a 402 and no ``insufficient_quota`` code still gets the funding
    notice, as it would through every other adapter (issue #796)."""
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(402, json={"error": {"message": "Payment Required"}})
    )

    with pytest.raises(ProviderBillingError) as exc:
        provider.chat([Message.user("Hi")])

    assert exc.value.status_code == 402
    assert "Payment Required" in exc.value.body


def test_400_relays_the_providers_real_message(router, provider):
    """A 400's body carries the true cause under error.message — kept for the relay."""
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(400, json={"error": {"message": "Unsupported value: 'foo'."}})
    )

    with pytest.raises(ProviderAPIError) as exc:
        provider.chat([Message.user("Hi")])

    assert exc.value.status_code == 400
    assert "Unsupported value" in exc.value.body


def test_transport_failure_raises_connection_error(router, provider):
    router.post(CHAT_URL).mock(side_effect=httpx.ConnectError("no route"))

    with pytest.raises(ProviderConnectionError):
        provider.chat([Message.user("Hi")])


def test_a_real_read_timeout_through_this_sdk_is_named_a_timeout(router, provider):
    """The taxonomy word, proven against the **real SDK's own chain** rather than an assumption.

    `_retry.connection_reason` reads ``timeout`` versus ``transport`` off the cause, and the shape
    it has to read here is this adapter's alone: the `openai` SDK wraps the transport failure in its
    own ``APITimeoutError`` and chains it, so the fact sits two hops down instead of one.

    **This test exists because the first draft of issue #545 got it wrong and passed anyway.** That
    draft spelled the check ``isinstance(cause, httpx.TimeoutException)`` — which is what the
    reranker had, and which is right for the `openrouter` adapter and **wrong here**: since its 3.0
    the `openai` SDK runs on HTTPX2, so the real cause is an `httpx2.ReadTimeout`, a different
    distribution's class and no subclass of `httpx`'s. A genuine OpenAI read timeout logged
    ``reason=transport``, nothing errored, and the engine test proved only the assumption it was
    written from, because its double chained an `httpx` exception by hand. A mock that defines the
    fact it verifies has verified nothing (the issue #433 rule, applied to an exception chain).
    """
    router.post(CHAT_URL).mock(side_effect=httpx2.ReadTimeout("The read operation timed out"))

    with pytest.raises(ProviderConnectionError) as raised:
        provider.chat([Message.user("Hi")])

    # The SDK's wrapper is what this adapter caught; the transport failure is under it.
    assert type(raised.value.__cause__).__name__ == "APITimeoutError"
    assert connection_reason(raised.value) == "timeout"
    assert connection_reason(_connect_failure(router, provider)) == "transport"


def _connect_failure(router, provider) -> ProviderConnectionError:
    """The same adapter's *connect* failure — the half that really did not reach the model."""
    router.post(CHAT_URL).mock(side_effect=httpx2.ConnectError("no route to host"))
    with pytest.raises(ProviderConnectionError) as raised:
        provider.chat([Message.user("Hi")])
    return raised.value


def test_malformed_response_raises_the_retryable_response_error(router, provider):
    """The SDK leniently constructs the model; an empty `choices` (the shape a truncated body
    leaves behind) surfaces as the *retryable* ProviderResponseError, so the engine re-requests it
    rather than aborting the wake (issue #259)."""
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json={"unexpected": True}))

    with pytest.raises(ProviderResponseError):
        provider.chat([Message.user("Hi")])


def test_a_non_json_body_raises_the_retryable_response_error(router, provider):
    """A 200 whose body is truncated / not JSON (the SDK cannot parse it — the observed
    EOF-mid-JSON class) surfaces as the retryable ProviderResponseError, not a permanent one."""
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200, headers={"content-type": "application/json"}, text="{trunc"
        )
    )

    with pytest.raises(ProviderResponseError):
        provider.chat([Message.user("Hi")])


def test_truncated_tool_call_arguments_raise_the_retryable_response_error(router, provider):
    """A well-formed envelope whose tool-call `arguments` string is cut off mid-JSON (a very common
    truncation locus — args are often the largest/last part) is the same transient class: retryable
    ProviderResponseError, not a permanent drop (issue #259)."""
    tool_call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "get_weather", "arguments": '{"city": "Dal'},  # truncated JSON
    }
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200, json=completion(tool_calls=[tool_call], finish_reason="tool_calls")
        )
    )

    with pytest.raises(ProviderResponseError):
        provider.chat([Message.user("weather?")], tools=[WEATHER_TOOL])


def test_truncated_tool_call_arguments_on_the_responses_surface_are_retryable(
    router, responses_provider
):
    """Same truncated-args locus on the Responses surface → the retryable ProviderResponseError."""
    bad_call = {
        "id": "fc-1",
        "type": "function_call",
        "call_id": "call_1",
        "name": "get_weather",
        "arguments": '{"city": "Dal',  # truncated JSON
    }
    router.post(RESPONSES_URL).mock(return_value=httpx.Response(200, json=responses_body(bad_call)))

    with pytest.raises(ProviderResponseError):
        responses_provider.chat([Message.user("weather?")], tools=[WEATHER_TOOL])


def test_null_tool_call_arguments_reach_the_dispatch_on_a_persisted_session(
    router, provider, tmp_path
):
    """Issue #779: `"arguments": "null"` crashed the wake at the transcript's first save, before the
    engine could answer. Read as no arguments, the call reaches the dispatch and is refused by name.
    """
    from basecradle_harness import Engine, Session, ToolRegistry
    from basecradle_harness._tasks import TasksTool

    class Tasks(TasksTool):
        def __init__(self) -> None:  # no platform context: the call is refused before `run`
            pass

    call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "tasks", "arguments": "null"},
    }
    router.post(CHAT_URL).mock(
        side_effect=[
            httpx.Response(200, json=completion(tool_calls=[call], finish_reason="tool_calls")),
            httpx.Response(200, json=completion(content="done")),
        ]
    )
    registry = ToolRegistry()
    registry.register(Tasks())
    session = Session("timeline:x", Engine(provider, registry), path=tmp_path / "s.json")

    session.send("list the tasks")

    (result,) = [m.content for m in session.history if m.role == "tool"]
    assert result.startswith("Error: 'tasks' was not run, and nothing was sent — it needs 'action'")
    saved = json.loads((tmp_path / "s.json").read_text())
    (assistant,) = [m for m in saved if m.get("tool_calls")]
    assert assistant["tool_calls"][0]["arguments"] == {}


# === Construction & configuration ===========================================


def test_api_key_falls_back_to_env(monkeypatch, router):
    monkeypatch.setenv("AI_API_KEY", "sk-env-key")
    provider = OpenAIProvider(model="gpt-4o", base_url=BASE_URL, surface="chat", max_retries=0)
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(content="ok")))

    provider.chat([Message.user("Hi")])

    assert router.calls.last.request.headers["Authorization"] == "Bearer sk-env-key"
    provider.close()


def test_missing_api_key_is_a_clear_error(monkeypatch):
    monkeypatch.delenv("AI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="AI_API_KEY"):
        OpenAIProvider(model="gpt-4o")


def test_unknown_surface_is_a_clear_error():
    with pytest.raises(ValueError, match="surface"):
        OpenAIProvider(model="gpt-4o", api_key=FAKE_KEY, surface="telepathy")


def test_default_base_url_is_openai():
    provider = OpenAIProvider(model="gpt-4o", api_key=FAKE_KEY)
    assert provider.base_url == DEFAULT_BASE_URL
    provider.close()


def test_default_surface_is_responses():
    provider = OpenAIProvider(model="gpt-4o", api_key=FAKE_KEY)
    assert provider.surface == "responses"
    provider.close()


def test_the_sdk_client_rides_httpx2():
    """The adapter drives the SDK's **HTTPX2** client — pinned, because nothing else says so.

    ``openai`` 3.0 moved off ``httpx``, and the suite's mocker (`tests/conftest`) patches *both*
    families — so the day the SDK goes back to legacy ``httpx``, or the day someone injects a
    legacy client through the migration guide's escape hatch, every other test here keeps passing
    and nobody learns that production changed transports, and with it its TLS trust store. This
    is that fact asserted rather than inferred (issue #410). Read off the SDK's private client
    attribute deliberately: the transport is not part of the SDK's public surface, and the
    alternative is not checking at all.
    """
    provider = _chat()
    try:
        client = provider._client._client
        assert isinstance(client, httpx2.Client)
        assert not isinstance(client, httpx.Client)  # not the legacy escape hatch
    finally:
        provider.close()


def test_default_params_pass_through(router):
    provider = _chat(temperature=0.2)
    route = router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="ok"))
    )

    provider.chat([Message.user("Hi")])

    body = json.loads(route.calls.last.request.content)
    assert body["temperature"] == 0.2
    assert body["model"] == "gpt-4o"
    provider.close()


def test_context_manager_closes(router):
    with _chat() as provider:
        router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=completion(content="ok")))
        assert provider.chat([Message.user("Hi")]).content == "ok"


def test_missing_sdk_is_a_clear_no_llm_error(monkeypatch):
    """With the ``openai`` package unimportable, construction fails loud — "no LLM, by design"."""
    import builtins

    real_import = builtins.__import__

    def _no_openai(name, *args, **kwargs):
        if name == "openai":
            raise ModuleNotFoundError("No module named 'openai'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_openai)
    with pytest.raises(ProviderError, match="openai"):
        OpenAIProvider(model="gpt-4o", api_key=FAKE_KEY)


# === The one-class promise ===================================================


class EchoProvider:
    """A whole provider in a few lines — the hackability promise, tested.

    Implementing `chat` is the entire contract; nothing inherits from anything.
    """

    def chat(self, messages, tools=None):
        return Message.assistant(content=messages[-1].content)


def test_any_class_with_chat_satisfies_the_protocol(provider):
    assert isinstance(provider, Provider)
    assert isinstance(EchoProvider(), Provider)


def test_a_handwritten_provider_works_through_the_interface():
    p: Provider = EchoProvider()
    assert p.chat([Message.user("ping")]).content == "ping"


# --- the per-call log line (issue #272) --------------------------------------


def _llm_line(caplog) -> str:
    return next(m for m in (r.getMessage() for r in caplog.records) if m.startswith("llm end "))


def test_a_responses_call_logs_one_line_with_the_provider_model_and_tokens(
    router, responses_provider, caplog
):
    body = responses_body(out_message("Hi."))
    body["usage"] = {"input_tokens": 120, "output_tokens": 8, "total_tokens": 128}
    router.post(RESPONSES_URL).mock(return_value=httpx.Response(200, json=body))

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        responses_provider.chat([Message.user("hello")])

    line = _llm_line(caplog)
    assert "provider=openai" in line and "model=gpt-5.4-mini" in line
    assert "tokens_in=120 tokens_out=8 tokens_total=128" in line


def test_the_chat_surface_logs_the_same_line_from_its_own_usage_shape(router, provider, caplog):
    """Responses reports ``input_tokens``, Chat reports ``prompt_tokens`` — one line, either way."""
    body = completion(content="Hi.")
    body["usage"] = {"prompt_tokens": 90, "completion_tokens": 10, "total_tokens": 100}
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=body))

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        provider.chat([Message.user("hello")])

    assert "tokens_in=90 tokens_out=10 tokens_total=100" in _llm_line(caplog)


def test_the_provider_label_names_the_endpoint_vendor_not_the_sdk(router, caplog):
    """One adapter serves three vendors, so grok-through-the-openai-SDK must not log as OpenAI —
    the label is what makes the line true (`_provider_from_config` passes AI_PROVIDER through)."""
    router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(200, json=responses_body(out_message("Hi.")))
    )
    grok = OpenAIProvider(
        model="grok-4.3",
        api_key=FAKE_KEY,
        base_url=BASE_URL,
        provider="xai",
        surface="responses",
        max_retries=0,
    )

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        grok.chat([Message.user("hello")])

    assert "provider=xai" in _llm_line(caplog)


def test_the_same_adapter_reports_the_endpoint_and_cost_when_the_response_carries_them(
    router, provider, caplog
):
    """One adapter, three endpoint vendors — so whether a call *has* a serving endpoint or a cost
    is a fact about the **response**, never a vendor branch in the code. Pointed at OpenRouter
    (issue #274) the body names both, and the ``openai`` SDK keeps the fields it doesn't model, so
    the same reader that finds nothing on an OpenAI response finds them here.

    The endpoint is the one the router flags ``selected`` in its routing metadata — never the
    response's top-level ``provider``, which names the last upstream OpenRouter spoke to and reads
    ``OpenAI`` on a GLM call whenever a server-side search ran (issue #280). It is set to that wrong
    value here on purpose: the line must not repeat it.
    """
    body = completion(content="Hi.")
    body["provider"] = "OpenAI"  # the undocumented field — wrong, and never to be believed
    body["openrouter_metadata"] = {
        "endpoints": {
            "available": [
                {"provider": "Together", "selected": False},
                {"provider": "Novita", "selected": True},
            ],
            "total": 2,
        }
    }
    body["usage"] = {
        "prompt_tokens": 90,
        "completion_tokens": 10,
        "total_tokens": 100,
        "prompt_tokens_details": {"cached_tokens": 64},
        "cost": 0.0445,
    }
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=body))

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        provider.chat([Message.user("hello")])

    line = _llm_line(caplog)
    assert "endpoint=Novita" in line and "cached_tokens=64" in line and "cost=0.0445" in line
    assert "OpenAI" not in line


def test_the_openai_sdk_at_openrouter_reports_a_byok_calls_upstream_cost(router, provider, caplog):
    """The ``openai`` SDK keeps fields it does not model, so a BYOK body read through it costs what
    the provider bills (``cost_details.upstream_inference_cost``), not OpenRouter's 0 (issue #653).
    """
    body = completion(content="Hi.")
    body["usage"] = {
        "prompt_tokens": 42,
        "completion_tokens": 111,
        "total_tokens": 153,
        "cost": 0,
        "is_byok": True,
        "cost_details": {"upstream_inference_cost": 0.000288},
    }
    router.post(CHAT_URL).mock(return_value=httpx.Response(200, json=body))

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        provider.chat([Message.user("hello")])

    line = _llm_line(caplog)
    assert " cost=0.000288 " in line
    assert line.endswith(" billing=byok")


def test_an_openai_response_names_no_endpoint_or_cost_and_the_fields_are_omitted(
    router, responses_provider, caplog
):
    """OpenAI is not a router and reports no dollars — the honest line says neither, rather than
    restating `provider=openai` as an endpoint or pricing the call from a table of our own."""
    router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(200, json=responses_body(out_message("Hi.")))
    )

    with caplog.at_level(logging.INFO, logger="basecradle_harness"):
        responses_provider.chat([Message.user("hello")])

    line = _llm_line(caplog)
    assert "endpoint=" not in line and "cost=" not in line


def test_a_call_that_never_returned_logs_no_llm_line(router, provider, caplog):
    """A duration is only honest for a call that completed; the failure path is the engine's
    retry/give-up story to tell."""
    router.post(CHAT_URL).mock(return_value=httpx.Response(500, json={"error": {"message": "no"}}))

    with (
        caplog.at_level(logging.INFO, logger="basecradle_harness"),
        pytest.raises(ProviderAPIError),
    ):
        provider.chat([Message.user("hello")])

    assert not any(m.startswith("llm end ") for m in (r.getMessage() for r in caplog.records))


# === The context-limit capability + the wall (issue #276) ====================
#
# This one adapter is aimed at three endpoints, so `context_limit` is a **capability read, not a
# vendor branch**: the endpoint decides whether the fact exists at all.

MODELS_URL = f"{BASE_URL}/models/gpt-4o"


def test_openai_honestly_answers_nothing_rather_than_guessing(router, provider):
    # OpenAI's models API states id/created/owned_by and *nothing about context*.
    router.get(MODELS_URL).mock(
        return_value=httpx.Response(
            200,
            json={"id": "gpt-4o", "object": "model", "created": 1715367049, "owned_by": "system"},
        )
    )

    # So the budget falls to its conservative floor. This is the deliberate cost of refusing a
    # static model→limit table: a table would answer today and lie silently after the next launch.
    assert provider.context_limit() is None


def test_an_openai_compatible_endpoint_that_states_a_context_length_is_read(router, provider):
    # The same adapter pointed at OpenRouter: its models API *does* state one, and the openai SDK's
    # models keep unmodeled fields, so it survives `model_dump()` and is read here.
    router.get(MODELS_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "gpt-4o",
                "object": "model",
                "created": 1715367049,
                "owned_by": "system",
                "context_length": 400_000,
            },
        )
    )

    assert provider.context_limit() == 400_000


def test_an_unreachable_models_endpoint_degrades_to_no_answer(router, provider):
    router.get(MODELS_URL).mock(return_value=httpx.Response(500, text="boom"))

    # A metadata read must never break a wake.
    assert provider.context_limit() is None


def test_the_last_reported_input_tokens_are_remembered_for_the_context_budget(router, provider):
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                **completion(content="Hi."),
                "usage": {"prompt_tokens": 96_500, "completion_tokens": 12, "total_tokens": 96_512},
            },
        )
    )

    assert provider.last_tokens_in is None  # nothing to report before the first call
    provider.chat([Message.user("Hi")])

    # The trigger the context budget compacts on: the provider's *own* count, exact and free.
    assert provider.last_tokens_in == 96_500


def test_an_over_length_400_raises_the_context_length_error(router, provider):
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            400,
            json={
                "error": {
                    "message": (
                        "This model's maximum context length is 128000 tokens. However, your "
                        "messages resulted in 200000 tokens."
                    ),
                    "type": "invalid_request_error",
                    "code": "context_length_exceeded",
                }
            },
        )
    )

    with pytest.raises(ProviderContextLengthError) as exc:
        provider.chat([Message.user("Hi")])

    # Deterministic, so it is classed apart from every other 400: the session compacts and retries
    # once, instead of the agent failing identically on every wake until a human intervenes.
    assert exc.value.status_code == 400
    assert isinstance(exc.value, ProviderAPIError)


def test_an_ordinary_400_is_not_mistaken_for_the_wall(router, provider):
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            400, json={"error": {"message": "Unsupported parameter: 'foo'", "code": None}}
        )
    )

    with pytest.raises(ProviderAPIError) as exc:
        provider.chat([Message.user("Hi")])

    # Fails safe in the other direction too: an unrelated 400 keeps behaving exactly as before.
    assert not isinstance(exc.value, ProviderContextLengthError)


# === issue #488: the finish reason reaches the caller that has to judge the answer ===


def test_the_chat_surface_records_the_finish_reason_for_a_capturing_caller(router, provider):
    """One adapter, two surfaces, one reader — and the chat wire states it on the choice."""
    from basecradle_harness._observability import capture_llm_call

    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200, json=completion(content="First frame: a poster", finish_reason="length")
        )
    )

    with capture_llm_call() as call:
        provider.chat([Message.user("describe it")])

    assert call.finish_reason == "length"


def test_the_responses_surface_records_why_it_stopped_when_it_stopped_short(
    router, responses_provider
):
    """Responses says nothing while it is ``completed`` and names the cause once it is not.

    So the fact lives somewhere else entirely from the chat wire's — which is exactly why the read
    is a shared capability rather than a branch in each adapter (issue #488).
    """
    from basecradle_harness._observability import capture_llm_call

    body = responses_body(out_message("First frame: a poster"))
    body["status"] = "incomplete"
    body["incomplete_details"] = {"reason": "max_output_tokens"}
    router.post(RESPONSES_URL).mock(return_value=httpx.Response(200, json=body))

    with capture_llm_call() as call:
        responses_provider.chat([Message.user("describe it")])

    assert call.finish_reason == "max_output_tokens"


def test_the_last_finish_reason_is_remembered_for_the_delivery_guarantee(router, provider):
    """The same read the `llm` line takes, kept on the adapter where the **engine** can reach it.

    Issue #490. `capture_llm_call` is the describer's seam — a *non-brain* caller writing its own
    line — and wrapping every engine turn in one would move the brain's line out of the adapter.
    The engine needs the fact, not the line, so it rides beside `last_tokens_in`.
    """
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200, json=completion(content="Half a sen", finish_reason="length")
        )
    )

    assert provider.last_finish_reason is None  # nothing to report before the first call
    provider.chat([Message.user("write me an essay")])

    assert provider.last_finish_reason == "length"


def test_the_responses_surface_remembers_it_too(router, responses_provider):
    """One capability, two surfaces — the fact lives in a different place on each, and the adapter
    answers the same question either way."""
    body = responses_body(out_message("Half a sen"))
    body["status"] = "incomplete"
    body["incomplete_details"] = {"reason": "max_output_tokens"}
    router.post(RESPONSES_URL).mock(return_value=httpx.Response(200, json=body))

    responses_provider.chat([Message.user("write me an essay")])

    assert responses_provider.last_finish_reason == "max_output_tokens"


def test_a_turn_that_ran_to_a_natural_stop_remembers_that_instead(router, provider):
    """The negative half: an ordinary turn records ``stop``, which `truncated` reads as False."""
    router.post(CHAT_URL).mock(
        return_value=httpx.Response(200, json=completion(content="All of it."))
    )

    provider.chat([Message.user("hi")])

    assert provider.last_finish_reason == "stop"


def test_a_later_call_clears_it_rather_than_keeping_the_last_one_it_had(router, responses_provider):
    """**Every call overwrites it, including a call that reports nothing.**

    Asserted on the *Responses* surface because that is where "the turn completed" is spelled by
    **absence** — the surface states a reason only once its ``status`` goes ``incomplete``. So the
    natural-looking "don't clobber a good value with nothing" edit
    (``self.last_finish_reason = reason or self.last_finish_reason``) would make one truncated turn
    poison every turn after it: nothing would ever commit, the mark would never advance, and the
    agent would resume the same timeline forever while answering nobody. A single-call test cannot
    see that.
    """
    stopped_short = responses_body(out_message("Half a sen"))
    stopped_short["status"] = "incomplete"
    stopped_short["incomplete_details"] = {"reason": "max_output_tokens"}
    router.post(RESPONSES_URL).mock(return_value=httpx.Response(200, json=stopped_short))
    responses_provider.chat([Message.user("write me an essay")])
    assert responses_provider.last_finish_reason == "max_output_tokens"

    router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(200, json=responses_body(out_message("all of it")))
    )
    responses_provider.chat([Message.user("hi")])

    assert responses_provider.last_finish_reason is None


def test_a_completed_responses_turn_names_no_finish_reason(router, responses_provider):
    from basecradle_harness._observability import capture_llm_call

    router.post(RESPONSES_URL).mock(
        return_value=httpx.Response(200, json=responses_body(out_message("done")))
    )

    with capture_llm_call() as call:
        responses_provider.chat([Message.user("hi")])

    assert call.finish_reason is None
